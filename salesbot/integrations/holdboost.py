import json
from decimal import Decimal

import httpx

from salesbot.domain import ZERO, HoldboostDay, money, timestamp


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
        return json.loads(response.text, parse_float=Decimal)

    async def _boosts(self):
        offset = 0
        result = []
        seen_pages = set()
        for _ in range(self.settings.max_pages):
            page = await self._get("/v1/external/orders", limit=100, offset=offset)
            items, total = page["items"], int(page["total"])
            if not isinstance(items, list) or total < 0:
                raise ValueError("HoldBoost: неверный формат списка заказов")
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
        items = page["items"]
        if int(page["total"]) != len(items):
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
