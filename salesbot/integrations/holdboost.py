import json
from decimal import Decimal

import httpx

from salesbot.domain import ZERO, HoldboostDay, money, timestamp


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
        self.client = client or httpx.AsyncClient(
            base_url=settings.holdboost_base_url,
            timeout=settings.request_timeout,
            headers={"X-API-Key": settings.holdboost_api_key.get_secret_value()},
            proxy=settings.proxy_for("HoldBoost"),
            trust_env=False,
        )

    async def close(self):
        await self.client.aclose()

    async def _get(self, path, **params):
        if not self.settings.holdboost_api_key.get_secret_value():
            raise ValueError("Не заполнен HOLDBOOST_API_KEY в .env")
        response = await self.client.get(path, params=params)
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
        for service in self.settings.holdboost_services.split(","):
            if service == "boosts":
                payload = await self._get("/v1/external/orders", limit=1, offset=0)
            else:
                payload = await self._get("/v1/external/members/orders")
            order_page(payload)

    async def _boosts(self):
        offset = 0
        result = []
        seen_pages = set()
        for _ in range(self.settings.max_pages):
            page = await self._get("/v1/external/orders", limit=100, offset=offset)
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

    async def _members(self):
        page = await self._get("/v1/external/members/orders")
        items, total = order_page(page)
        if total != len(items):
            raise ValueError("HoldBoost members: список усечён, пагинация не описана в документации")
        # The documented list omits created_at and total_price; fetch details if needed.
        result = []
        for item in items:
            if "created_at" not in item or "total_price" not in item:
                item = await self._get(f"/v1/external/members/orders/{item['id']}")
            result.append(item)
        return result

    async def collect(self, day, zone):
        expense, completed = ZERO, 0
        for service in self.settings.holdboost_services.split(","):
            items = await (self._boosts() if service == "boosts" else self._members())
            unique = {str(item["id"]): item for item in items}
            for item in unique.values():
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
                if timestamp(item["created_at"]).astimezone(zone).date() != day:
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
