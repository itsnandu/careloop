"""Settings. Secrets and hosts come from the environment; day limits come from rules.toml."""

import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
DEV_SECRET = "dev-only-secret-change-me"
DEV_PASSWORD = "careloop-dev"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    env: Literal["dev", "test", "production"] = "dev"
    database_url: str = "postgresql+psycopg://careloop:careloop@127.0.0.1:54329/careloop"
    session_secret: str = DEV_SECRET
    simulator_webhook_secret: str = DEV_SECRET

    admin_password: str = DEV_PASSWORD
    staff_password: str = DEV_PASSWORD
    demo_password: str = DEV_PASSWORD

    # "offline" is a keyword baseline, not an AI. It lets everything run without a key.
    llm_provider: Literal["offline", "anthropic", "openai"] = "offline"
    llm_model: str = ""

    telegram_bot_token: str = ""
    telegram_bot_username: str = ""
    telegram_webhook_secret: str = ""

    run_worker_in_web: bool = False
    demo_reset: bool = False  # put the sample data back every night; for a public demo

    @field_validator("database_url")
    @classmethod
    def clean_url(cls, url: str) -> str:
        url = url.strip()
        # Neon offers a "-pooler" address first. The app has its own pool and sets lock_timeout when it
        # connects, which a transaction pooler does not support, so use the direct address.
        if ".neon.tech" in url:
            url = url.replace("-pooler.", ".", 1)
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix) :]
        return url

    @model_validator(mode="after")
    def no_dev_secrets_in_production(self):
        if self.env == "production":
            secrets = ("session_secret", "simulator_webhook_secret")
            passwords = ("admin_password", "staff_password", "demo_password")
            weak = [n for n in secrets if getattr(self, n) == DEV_SECRET or len(getattr(self, n)) < 24]
            weak += [n for n in passwords if getattr(self, n) == DEV_PASSWORD or len(getattr(self, n)) < 10]
            if self.telegram_bot_token and not self.telegram_webhook_secret:
                weak.append("telegram_webhook_secret")
            if weak:
                raise ValueError(f"set strong values before running in production: {', '.join(weak)}")
        if self.llm_provider == "openai" and not self.llm_model:
            raise ValueError("LLM_MODEL is required when LLM_PROVIDER=openai")
        return self


@dataclass(frozen=True)
class Rules:
    timezone: ZoneInfo
    daily_check_time: time
    demo_reset_time: time
    checkin_no_reply_days: int
    refill_runout_within_days: int
    test_unbooked_after_days: int
    window_hours: int
    max_attempts: int
    retry_base_seconds: int
    retry_factor: int
    send_lease_seconds: int
    job_lease_seconds: int
    slot_times: tuple[time, ...]
    slot_days: int

    def local(self, moment: datetime) -> datetime:
        return moment.astimezone(self.timezone)

    def today(self, now: datetime) -> date:
        return self.local(now).date()

    def start_of(self, day: date) -> datetime:
        return datetime.combine(day, time.min, self.timezone)

    def retry_delay_seconds(self, attempts_made: int) -> int:
        return self.retry_base_seconds * self.retry_factor ** (attempts_made - 1)


def load_rules(path: Path) -> Rules:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    return Rules(
        timezone=ZoneInfo(raw["timezone"]),
        daily_check_time=time.fromisoformat(raw["daily_check_time"]),
        demo_reset_time=time.fromisoformat(raw["demo_reset_time"]),
        slot_times=tuple(time.fromisoformat(t) for t in raw["slots"]["times"]),
        slot_days=raw["slots"]["days"],
        **raw["stalls"],
        **raw["sending"],
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_rules() -> Rules:
    return load_rules(Path(__file__).with_name("rules.toml"))
