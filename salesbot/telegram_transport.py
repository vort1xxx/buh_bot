from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer


def create_bot(settings, **kwargs):
    """Use the same Telegram connection settings in setup and in the running service."""
    base = settings.telegram_api_url.get_secret_value()
    options = {"api": TelegramAPIServer.from_base(base)} if base else {}
    session = AiohttpSession(
        proxy=settings.proxy_for("Telegram"),
        timeout=settings.request_timeout,
        **options,
    )
    return Bot(settings.telegram_bot_token.get_secret_value(), session=session, **kwargs)
