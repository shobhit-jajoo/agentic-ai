"""Application settings, loaded from environment variables / .env (never committed)."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_secrets_dir() -> Path:
    # Outside the repo and outside OneDrive: the user's home folder.
    return Path.home() / ".outreach-agent"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"), env_file_encoding="utf-8", extra="ignore"
    )

    database_url: str = "postgresql+psycopg://outreach:outreach@localhost:5432/outreach"

    # LLM provider: "gemini" (default) or "anthropic"
    llm_provider: str = "gemini"
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.8-flash"  # research + drafting
    gemini_model_fast: str = "gemini-3.5-flash-lite"  # extraction / filter / reply classification
    # Tried in order when a model is overloaded (503) or out of free quota (429)
    gemini_fallback_models: list[str] = [
        "gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.7-flash", "gemini-3.8-flash",
    ]
    gemini_min_interval_seconds: float = 7.0  # pacing for free-tier requests-per-minute limits

    # Claude (only if LLM_PROVIDER=anthropic). The SDK reads ANTHROPIC_API_KEY itself.
    claude_model: str = "claude-opus-5-5"
    claude_model_fast: str = "claude-opus-5-5"  # extraction / filter / reply classification
    claude_fallbacks: bool = True  # server-side refusal fallbacks

    # Contact providers (both optional; everything degrades to free methods)
    hunter_api_key: str | None = None
    apollo_api_key: str | None = None
    hunter_monthly_searches: int = 25
    hunter_monthly_verifications: int = 50
    apollo_monthly_credits: int = 50

    # Gmail
    secrets_dir: Path = Field(default_factory=_default_secrets_dir)
    sender_name: str = ""
    gmail_sender: str = ""  # your @gmail.com address

    # Sending policy
    timezone: str = "Asia/Kolkata"
    daily_send_limit: int = 25
    send_window_start_hour: int = 10
    send_window_end_hour: int = 18
    send_weekdays_only: bool = True
    min_gap_minutes: int = 6
    max_gap_minutes: int = 15
    company_cooldown_days: int = 3  # don't email two people at one company within N days
    followup_after_days: int = 5

    # Discovery
    funding_lookback_days: int = 90
    allowed_stages: list[str] = ["pre-seed", "seed", "pre-series a", "series a"]
    yc_recent_batches: int = 4
    yc_max_companies_per_run: int = 40
    yc_older_max_team_size: int = 60
    max_companies_to_process_per_run: int = 40
    max_contacts_per_company: int = 2

    scheduler_enabled: bool = True
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    )

    @property
    def gmail_client_secret_path(self) -> Path:
        return self.secrets_dir / "gmail_client_secret.json"

    @property
    def gmail_token_path(self) -> Path:
        return self.secrets_dir / "gmail_token.json"


@lru_cache
def get_settings() -> Settings:
    return Settings()
