import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from salesbot.domain import ZERO, HoldboostDay, money, timestamp


def order_timestamp(value):
    """Treat HoldBoost timestamps without an offset as Moscow local time."""
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("Europe/Moscow"))
    return timestamp(parsed)


class HoldboostResponseError(ValueError):
    """Safe diagnostics: never print profile, order or error-message values."""


def response_shape(payload):
    if isinstance(payload, dict):
        known = {
            "data",
            "result",
            "items",
            "orders",
            "total",
            "pagination",
            "meta",
            "success",
            "ok",
            "error",
            "errors",
            "message",
            "code",
            "user",
            "profile",
        }
        fields = ", ".join(sorted(set(payload) & known)) or "нет ожидаемых полей"
        return f"объект, поля: {fields}"
    if isinstance(payload, list):
        return "массив"
    return type(payload).__name__


def unwrap_response(payload):
    for _ in range(5):
        if not isinstance(payload, dict):
            return payload
        # A failed business order can have an error field; an API error has no order id.
        if (
            payload.get("success") is False
            or payload.get("ok") is False
            or ("id" not in payload and (payload.get("error") or payload.get("errors")))
        ):
            raise HoldboostResponseError(
                "HoldBoost сообщил об ошибке API. Проверьте ключ, разрешения и доступность сервиса."
            )
        if "id" in payload or "items" in payload:
            return payload
        wrapper = next(
            (key for key in ("data", "result") if isinstance(payload.get(key), (dict, list))), None
        )
        if wrapper is None:
            return payload
        inner = payload[wrapper]
        if isinstance(inner, list) and "total" in payload:
            inner = {"items": inner, "total": payload["total"]}
        elif isinstance(inner, dict) and "items" in inner and "total" not in inner and "total" in payload:
            inner = {**inner, "total": payload["total"]}
        payload = inner
    raise HoldboostResponseError("HoldBoost: слишком много вложенных оболочек ответа.")


def order_page(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list) or "total" not in payload:
        raise HoldboostResponseError(
            "HoldBoost: ожидается список заказов items и счётчик total; получен " + response_shape(payload)
        )
    total = payload["total"]
    if isinstance(total, bool) or not isinstance(total, (int, str)):
        raise HoldboostResponseError("HoldBoost: total должен быть неотрицательным целым числом.")
    if isinstance(total, str) and (not total.isascii() or not total.isdigit()):
        raise HoldboostResponseError("HoldBoost: некорректный счётчик total.")
    total = int(total)
    if total < len(payload["items"]) or any(
        not isinstance(item, dict) or not item.get("id") for item in payload["items"]
    ):
        raise HoldboostResponseError("HoldBoost: неполные или некорректные данные списка заказов.")
    return payload["items"], total


class HoldboostClient:
    def __init__(self, settings, client=None):
        self.settings = settings
        self._batch = ContextVar(f"holdboost_batch_{id(self)}", default=None)
        self._requests = asyncio.Semaphore(settings.api_concurrency)
        self.client = client or httpx.AsyncClient(
            base_url=settings.holdboost_base_url,
            timeout=settings.request_timeout,
            headers={"X-API-Key": settings.holdboost_keys[0] if settings.holdboost_keys else ""},
            proxy=settings.proxy_for("HoldBoost"),
            trust_env=False,
        )

    @asynccontextmanager
    async def batch(self):
        snapshot = {}
        token = self._batch.set(snapshot)
        try:
            yield
        finally:
            self._batch.reset(token)
            snapshot.clear()

    async def close(self):
        await self.client.aclose()

    async def _get(self, path, api_key=None, **params):
        keys = self.settings.holdboost_keys
        if not keys:
            raise ValueError("Не заполнен HOLDBOOST_API_KEY в .env")
        async with self._requests:
            response = await self.client.get(path, params=params, headers={"X-API-Key": api_key or keys[0]})
        response.raise_for_status()
        # Avoid binary floats at the JSON boundary.
        try:
            payload = json.loads(response.text, parse_float=Decimal)
        except ValueError:
            raise HoldboostResponseError(
                f"HoldBoost: API вернул не JSON (HTTP {response.status_code})."
            ) from None
        return unwrap_response(payload)

    async def check_connection(self):
        # Probe the authenticated data actually used by reports; profile shape is irrelevant.
        for key in self.settings.holdboost_keys:
            for service in self.settings.holdboost_services.split(","):
                if service == "boosts":
                    payload = await self._get("/v1/external/orders", api_key=key, limit=1, offset=0)
                else:
                    payload = await self._get("/v1/external/members/orders", api_key=key)
                order_page(payload)
        if not self.settings.holdboost_keys:
            raise ValueError("Не заполнен HOLDBOOST_API_KEY в .env")

    async def _boosts(self, key=None):
        offset = 0
        result = []
        seen_pages = set()
        for _ in range(self.settings.max_pages):
            page = await self._get("/v1/external/orders", api_key=key, limit=100, offset=offset)
            items, total = order_page(page)
            signature = tuple(str(item["id"]) for item in items)
            if items and signature in seen_pages:
                raise ValueError("HoldBoost: повтор страницы")
            seen_pages.add(signature)
            result.extend(items)
            offset += len(items)
            if offset >= total:
                return result
            if not items:
                raise ValueError("HoldBoost: неполная страница до конца списка")
        raise ValueError("HoldBoost: достигнут MAX_PAGES")

    async def _members(self, key=None):
        page = await self._get("/v1/external/members/orders", api_key=key)
        items, total = order_page(page)
        if total != len(items):
            raise ValueError("HoldBoost members: список усечён, пагинация не описана в документации")
        # The documented list omits created_at and total_price; fetch details if needed.
        result = []
        for item in items:
            if "created_at" not in item or "total_price" not in item:
                item = await self._get(f"/v1/external/members/orders/{item['id']}", api_key=key)
            result.append(item)
        return result

    async def _snapshot(self):
        cached = self._batch.get()
        if cached is not None and "orders" in cached:
            return cached["orders"]
        if not self.settings.holdboost_keys:
            raise ValueError("Не заполнен HOLDBOOST_API_KEY в .env")
        sources = [
            (service, key)
            for service in self.settings.holdboost_services.split(",")
            for key in self.settings.holdboost_keys
        ]
        pages = await asyncio.gather(
            *[self._boosts(key) if service == "boosts" else self._members(key) for service, key in sources],
            return_exceptions=True,
        )
        for page in pages:
            if isinstance(page, BaseException):
                raise page
        result = {}
        ranks = {
            "PENDING": 0,
            "PROCESSING": 1,
            "ACTION_REQUIRED": 1,
            "COOLDOWN": 1,
            "COMPLETED": 2,
            "FAILED": 3,
        }
        for (service, _), items in zip(sources, pages, strict=True):
            for item in items:
                identity = (service, str(item["id"]))
                previous = result.get(identity)
                if previous is not None:
                    if order_timestamp(previous["created_at"]) != order_timestamp(
                        item["created_at"]
                    ) or money(previous["total_price"]) != money(item["total_price"]):
                        raise HoldboostResponseError(
                            "HoldBoost: один ID заказа имеет разные дату или стоимость в ответах ключей."
                        )

                    def version(order):
                        return (
                            order_timestamp(
                                order.get("updated_at") or order.get("completed_at") or order["created_at"]
                            ),
                            ranks.get(str(order["status"]).upper(), 9),
                        )

                    if version(previous) >= version(item):
                        continue
                result[identity] = item
        if cached is not None:
            cached["orders"] = result
        return result

    async def collect(self, day, zone):
        expense, completed = ZERO, 0
        for (service, _), item in (await self._snapshot()).items():
            status = str(item["status"]).upper()
            if status not in {
                "PENDING",
                "PROCESSING",
                "COMPLETED",
                "FAILED",
                "ACTION_REQUIRED",
                "COOLDOWN",
            }:
                raise ValueError(f"HoldBoost: неизвестный статус {status}")
            if order_timestamp(item["created_at"]).astimezone(zone).date() != day:
                continue
            # Failed orders have undocumented refund semantics: require manual confirmation.
            if status == "FAILED":
                raise ValueError(
                    f"HoldBoost {service}: есть FAILED за {day}; проверьте списание/возврат вручную"
                )
            price = money(item["total_price"])
            if price < 0:
                raise ValueError("HoldBoost: отрицательная стоимость заказа")
            expense += price
            completed += int(status == "COMPLETED")
        return HoldboostDay(money(expense), completed)
