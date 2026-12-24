import json
import logging
import re
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler


class Redactor:
    def __init__(self, secrets=()):
        self.secrets = sorted((s for s in secrets if s), key=len, reverse=True)

    def __call__(self, value):
        text = str(value)
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        text = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]+", "[BOT_TOKEN]", text)
        text = re.sub(
            r"(?i)(token|access|refresh|x-api-key)([\s\"'=:\[]+)[^\s;\",}]+", r"\1\2[REDACTED]", text
        )
        return text[:12000]


class JsonFormatter(logging.Formatter):
    def __init__(self, redact):
        super().__init__()
        self.redact = redact

    def format(self, record):
        data = {
            "time": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": self.redact(record.getMessage()),
        }
        if record.exc_info:
            data["exception"] = self.redact(self.formatException(record.exc_info))
        return json.dumps(data, ensure_ascii=False)


def configure_logging(settings):
    secrets = [
        getattr(settings, name).get_secret_value()
        for name in (
            "telegram_bot_token",
            "telegram_proxy",
            "telegram_api_url",
            "bot_vless_url",
            "bot_vpn_proxy",
            "playerok_token",
            "playerok_cookies",
            "playerok_proxy",
            "holdboost_api_key",
        )
    ]
    # Redact individual cookies even if a library logs only one of them.
    secrets += [
        part.split("=", 1)[1].strip()
        for part in settings.playerok_cookies.get_secret_value().split(";")
        if "=" in part
    ]
    secrets += list(settings.holdboost_keys)
    redact = Redactor(secrets)
    settings.log_directory.mkdir(parents=True, exist_ok=True)
    formatter = JsonFormatter(redact)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    for handler in (
        logging.StreamHandler(),
        RotatingFileHandler(
            settings.log_directory / "technical-errors.jsonl",
            maxBytes=5_000_000,
            backupCount=5,
            encoding="utf-8",
        ),
    ):
        handler.setFormatter(formatter)
        if isinstance(handler, RotatingFileHandler):
            handler.setLevel(logging.ERROR)
        root.addHandler(handler)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # The upstream library may log request bodies containing credentials at INFO.
    logging.getLogger("playerokapi").setLevel(logging.WARNING)
    return redact
