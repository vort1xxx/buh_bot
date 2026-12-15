import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar

from salesbot.domain import aggregate_playerok, aggregate_playerok_days, cents
from salesbot.playerok_assets import ensure_playerok_ca
from salesbot.playerok_audit import audit_history


class PlayerokClient:
    def __init__(self, settings, account_factory=None):
        self.settings = settings
        self.account_factory = account_factory
        self.lock = asyncio.Lock()
        self.account = None
        self._batch = ContextVar(f"playerok_batch_{id(self)}", default=None)

    @asynccontextmanager
    async def batch(self):
        snapshot = {}
        token = self._batch.set(snapshot)
        try:
            yield
        finally:
            self._batch.reset(token)
            snapshot.clear()

    def _connect(self):
        if self.account is None:
            if self.account_factory is None:
                ensure_playerok_ca()
                from playerokapi.account import Account

                self.account_factory = Account
            token = self.settings.playerok_token.get_secret_value()
            cookies = self.settings.playerok_cookies.get_secret_value()
            if not token and not cookies:
                raise ValueError("Не заполнены PLAYEROK_TOKEN / PLAYEROK_COOKIES в .env")
            self.account = self.account_factory(
                token=token or None,
                cookies=cookies or None,
                user_agent=self.settings.playerok_user_agent,
                proxy=self.settings.proxy_for("Playerok"),
                requests_timeout=self.settings.request_timeout,
            ).get()
        return self.account

    def _transactions(self):
        self._connect()
        snapshot = self._batch.get()
        if snapshot is not None and "transactions" in snapshot:
            return snapshot["transactions"]
        # Full current history is intentional: later SELL records for a frozen deal
        # must retain the original day's anchor without a persistent order ledger.
        transactions = []
        cursor = None
        cursors = set()
        for _ in range(self.settings.max_pages):
            page = self.account.get_transactions(count=24, after_cursor=cursor)
            transactions.extend(page.transactions)
            info = page.page_info
            if not info.has_next_page:
                break
            cursor = info.end_cursor
            if not cursor or cursor in cursors or not page.transactions:
                raise ValueError("Playerok: пагинация зациклилась или вернула пустую страницу")
            cursors.add(cursor)
        else:
            raise ValueError("Playerok: достигнут MAX_PAGES; неполные суммы не сохраняются")
        if snapshot is not None:
            snapshot["transactions"] = transactions
        return transactions

    def _collect(self, day, zone, with_products=False):
        transactions = self._transactions()
        snapshot = self._batch.get()
        products = snapshot.setdefault("products", {}) if snapshot is not None else {}

        def lookup(deal_id):
            if deal_id not in products:
                deal = self.account.get_deal(deal_id)
                if deal.item is None:
                    products[deal_id] = ("unknown", "Товар не указан API")
                else:
                    # A listing may be re-created with a new id; only identical ids are merged.
                    products[deal_id] = (str(deal.item.id), deal.item.name)
            return products[deal_id]

        return aggregate_playerok(transactions, day, zone, lookup if with_products else None)

    async def collect(self, day, zone):
        async with self.lock:
            return await asyncio.to_thread(lambda: aggregate_playerok_days(self._transactions(), [day], zone)[day])

    async def collect_days(self, days, zone):
        def read():
            return aggregate_playerok_days(self._transactions(), days, zone)

        async with self.lock:
            return await asyncio.to_thread(read)

    async def collect_products(self, day, zone):
        async with self.lock:
            return await asyncio.to_thread(self._collect, day, zone, True)

    async def balance(self):
        def read():
            if self.account is None:
                account = self._connect()
            else:
                # The SDK keeps the old profile if the server doesn't return a User.
                self.account.profile = None
                account = self.account.get()
            balance = getattr(getattr(account, "profile", None), "balance", None)
            frozen = getattr(balance, "frozen", None)
            pending = getattr(balance, "pending_income", None)
            if frozen is None or pending is None:
                raise ValueError("Playerok не вернул обе суммы баланса")
            return cents(frozen), cents(pending)

        async with self.lock:
            return await asyncio.to_thread(read)

    async def audit(self, start, end, zone):
        async with self.lock, self.batch():
            # Always a fresh snapshot; do not borrow a scheduled report's batch.
            def summarize():
                return audit_history(self._transactions(), start, end, zone)

            return await asyncio.to_thread(summarize)

    async def check_connection(self):
        async with self.lock:

            def probe():
                return self._connect().get_transactions(count=1)

            page = await asyncio.to_thread(probe)
            if not hasattr(page, "transactions"):
                raise ValueError("Playerok вернул неожиданный формат операций")
            return dict(self.account.cookies) if getattr(self.account, "cookies", None) else None
