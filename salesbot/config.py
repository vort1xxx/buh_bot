from datetime import date, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_telegram_api_url(value: str) -> str:
    """Only a trusted HTTPS origin; tokens must never appear in the base URL."""
    raw = value.strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlsplit(raw)
        port = parsed.port
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or port == 0
            or any(c.isspace() or ord(c) < 32 or c in "\\{}" for c in raw)
        ):
            raise ValueError
    except ValueError:
        raise ValueError("Telegram API URL: нужен HTTPS-адрес собственного Worker без токена и пути.") from None
    return raw.rstrip("/")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    telegram_bot_token: SecretStr
    telegram_proxy: SecretStr = SecretStr("")
    telegram_api_url: SecretStr = SecretStr("")
    bot_vless_url: SecretStr = SecretStr("")
    bot_vpn_proxy: SecretStr = SecretStr("")
    bot_vpn_port: int = Field(default=18089, ge=1024, le=65535)
    admin_id: int = Field(gt=0)
    report_chat_id: int | None = None
    playerok_token: SecretStr = SecretStr("")
    playerok_cookies: SecretStr = SecretStr("")
    playerok_user_agent: str = ""
    playerok_proxy: SecretStr = SecretStr("")
    holdboost_api_key: SecretStr = SecretStr("")
    holdboost_base_url: str = "https://api.holdboost.store"
    holdboost_services: str = "boosts"
    timezone: str = "Etc/GMT-2"
    report_time: str = "12:00"
    duplicate_mode: Literal["update", "skip"] = "update"
    database_path: Path = Path("data/analytics.sqlite3")
    log_directory: Path = Path("logs")
    request_timeout: int = Field(default=30, ge=1, le=300)
    retry_attempts: int = Field(default=5, ge=1, le=5)
    retry_delay: float = Field(default=5, ge=0, le=300)
    max_pages: int = Field(default=10000, ge=1)
    initial_date: date | None = None
    catchup_batch: int = Field(default=7, ge=1, le=31)
    api_concurrency: int = Field(default=2, ge=1, le=4)

    @field_validator("telegram_api_url")
    @classmethod
    def valid_telegram_api_url(cls, value):
        return SecretStr(normalize_telegram_api_url(value.get_secret_value()))

    @field_validator("telegram_proxy")
    @classmethod
    def valid_telegram_proxy(cls, value):
        raw = value.get_secret_value().strip()
        if not raw:
            return SecretStr("")
        if "://" not in raw:
            raw = "http://" + raw
        try:
            parsed = urlsplit(raw)
            valid = (
                parsed.scheme == "http"
                and parsed.hostname
                and parsed.port
                and parsed.path in {"", "/"}
                and not parsed.query
                and not parsed.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("TELEGRAM_PROXY: нужен http://login:password@IP:PORT или http://IP:PORT")
        return SecretStr(raw)

    @field_validator("report_chat_id", "initial_date", mode="before")
    @classmethod
    def empty_as_none(cls, value):
        return None if value == "" else value

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        ZoneInfo(value)
        return value

    @field_validator("report_time")
    @classmethod
    def valid_time(cls, value):
        if len(value) != 5:
            raise ValueError("Ожидается HH:MM")
        datetime.strptime(value, "%H:%M")
        return value

    @field_validator("holdboost_services")
    @classmethod
    def valid_services(cls, value):
        services = [s.strip() for s in value.split(",")]
        if not services or any(s not in {"boosts", "members"} for s in services):
            raise ValueError("Поддерживаются boosts,members")
        return ",".join(dict.fromkeys(services))

    @field_validator("holdboost_base_url")
    @classmethod
    def secure_url(cls, value):
        if not value.startswith("https://"):
            raise ValueError("HoldBoost URL должен использовать HTTPS")
        return value.rstrip("/")

    @property
    def chat_id(self):
        return self.report_chat_id or self.admin_id

    @property
    def holdboost_keys(self):
        return tuple(
            dict.fromkeys(
                key.strip() for key in self.holdboost_api_key.get_secret_value().split(",") if key.strip()
            )
        )

    def proxy_for(self, source):
        if self.bot_vless_url.get_secret_value():
            proxy = self.bot_vpn_proxy.get_secret_value()
            if not proxy:
                raise ValueError("VLESS задан, но локальный прокси не настроен. Повторите установку.")
            try:
                address = urlsplit(proxy)
                valid = (
                    address.scheme == "http"
                    and address.hostname == "127.0.0.1"
                    and address.port == self.bot_vpn_port
                    and address.username == "buh"
                    and address.password
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(
                    "BOT_VPN_PROXY должен указывать на закрытый локальный прокси бота. Повторите установку."
                )
            return proxy
        if source == "Telegram":
            return self.telegram_proxy.get_secret_value() or None
        if source == "Playerok":
            return self.playerok_proxy.get_secret_value() or None
        return None
