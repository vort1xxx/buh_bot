from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession


def create_bot(settings, **kwargs):
    """Use the same Telegram connection settings in setup and in the running service."""
    session = AiohttpSession(
        proxy=settings.telegram_proxy.get_secret_value() or None,
        timeout=settings.request_timeout,
    )
    return Bot(settings.telegram_bot_token.get_secret_value(), session=session, **kwargs)
