import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar

from salesbot.domain import aggregate_playerok, aggregate_playerok_days, cents, pending_sales_amount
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
        transactions = self._read_transactions()
        if snapshot is not None:
            snapshot["transactions"] = transactions
        return transactions

    def _read_transactions(self, **filters):
        transactions = []
        cursor = None
        cursors = set()
        for _ in range(self.settings.max_pages):
            page = self.account.get_transactions(count=24, after_cursor=cursor, **filters)
            transactions.extend(page.transactions)
            info = page.page_info
            if not info.has_next_page:
                return transactions
            cursor = info.end_cursor
            if not cursor or cursor in cursors or not page.transactions:
                raise ValueError("Playerok: пагинация зациклилась или вернула пустую страницу")
            cursors.add(cursor)
        raise ValueError("Playerok: достигнут MAX_PAGES; неполные суммы не сохраняются")

    async def collect(self, day, zone):
        async with self.lock:
            return await asyncio.to_thread(lambda: aggregate_playerok(self._transactions(), day, zone))

    async def collect_days(self, days, zone):
        def read():
            return aggregate_playerok_days(self._transactions(), days, zone)

        async with self.lock:
            return await asyncio.to_thread(read)

    async def balance(self):
        def read():
            if self.account is None:
                account = self._connect()
            else:
                # The SDK keeps the old profile if the server doesn't return a User.
                self.account.profile = None
                account = self.account.get()
            balance = getattr(getattr(account, "profile", None), "balance", None)
            # Playerok's wallet labels pendingIncome "В заморозке".
            # Its transaction history labels a PENDING sale "В процессе".
            available = getattr(balance, "available", None)
            frozen = getattr(balance, "pending_income", None)
            if available is None or frozen is None:
                raise ValueError("Playerok не вернул доступную сумму или сумму в заморозке")
            available, frozen = cents(available), cents(frozen)
            from playerokapi.enums import TransactionOperations, TransactionStatuses

            # Filter on Playerok's side to avoid fetching the account's entire sales history.
            transactions = self._read_transactions(
                operation=TransactionOperations.SELL, status=TransactionStatuses.PENDING
            )
            return available, frozen, cents(pending_sales_amount(transactions))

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
