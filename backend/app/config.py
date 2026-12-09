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

    # LLM provider: "gemini" (default), "groq" or "cerebras" (free, fast, OpenAI-compatible), or "anthropic"
    llm_provider: str = "gemini"

    # Groq / Cerebras (free API keys, no card). With LLM_PROVIDER=groq, Groq is tried first, then Cerebras
    # (if its key is set), then Gemini (if LLM_FALLBACK_TO_GEMINI and its key is set).
    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-120b"  # research + drafting
    groq_model_fast: str = "openai/gpt-oss-20b"  # extraction / filter / reply classification
    groq_extra_models: list[str] = ["llama-3.3-70b-versatile"]  # tried when both above are busy
    cerebras_api_key: str | None = None
    cerebras_model: str = "gpt-oss-120b"
    cerebras_model_fast: str = "gpt-oss-120b"
    cerebras_extra_models: list[str] = []
    openai_compat_min_interval_seconds: float = 2.0  # per provider; free tiers allow ~30 requests/minute
    llm_fallback_to_gemini: bool = True

    gemini_api_key: str | None = None
    # More keys (from other Google accounts), comma-separated. Requests are spread across all keys; each key
    # has its own pacing and free quota, and a key that hits 429 rests while the others carry on.
    gemini_api_keys: str = ""
    gemini_model: str = "gemini-3.8-flash"  # research + drafting
    gemini_model_fast: str = "gemini-3.5-flash-lite"  # extraction / filter / reply classification
    # Tried in order when a model is overloaded (503) or out of free quota (429)
    gemini_fallback_models: list[str] = [
        "gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.7-flash", "gemini-3.8-flash",
    ]
    gemini_min_interval_seconds: float = 7.0  # pacing per key, for free-tier requests-per-minute limits
    gemini_key_rest_seconds: float = 60.0  # a key that got 429 on a model skips that model for this long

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
    email_link_buttons: bool = True  # also send an HTML version where a line of links shows as buttons
    attach_resume: bool = True  # attach the uploaded resume file to every email (sending refuses without it)

    # Discovery
    funding_lookback_days: int = 90
    allowed_stages: list[str] = ["pre-seed", "seed", "pre-series a", "series a"]
    yc_recent_batches: int = 4
    yc_max_companies_per_run: int = 40
    yc_older_max_team_size: int = 60
    max_companies_to_process_per_run: int = 40
    max_contacts_per_company: int = 2
    # Keep only emails Hunter confirmed (valid), or that are near-certain: listed on the company's own site,
    # Hunter confidence >= 80, or a catch-all domain. No unverified guesses.
    require_verified_emails: bool = True
    # Where target companies must be based. Empty list = anywhere. Matched case-insensitively against the
    # company's location (Inc42/Entrackr article, YC locations/regions). Preferred ones are processed first.
    target_region: str = "India"
    target_location_terms: list[str] = [
        "india", "bengaluru", "bangalore", "mumbai", "delhi", "new delhi", "gurugram", "gurgaon", "noida",
        "hyderabad", "pune", "chennai", "kolkata", "ahmedabad", "jaipur", "kochi", "indore", "chandigarh",
        "coimbatore", "thiruvananthapuram", "bhubaneswar", "lucknow", "goa", "mysuru", "vadodara", "surat",
    ]
    preferred_location_terms: list[str] = ["bengaluru", "bangalore"]

    # What the email asks for, e.g. "a backend internship for summer 2027 (May-July), in Bengaluru or remote".
    # Empty = inferred from the resume's target_roles.
    outreach_ask: str = ""

    scheduler_enabled: bool = True
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    )

    @property
    def gemini_keys(self) -> list[str]:
        """GEMINI_API_KEY plus GEMINI_API_KEYS, deduplicated, in order."""
        raw = [self.gemini_api_key or "", *self.gemini_api_keys.replace("\n", ",").split(",")]
        return list(dict.fromkeys(k.strip() for k in raw if k.strip()))

    @property
    def gmail_client_secret_path(self) -> Path:
        return self.secrets_dir / "gmail_client_secret.json"

    @property
    def gmail_token_path(self) -> Path:
        return self.secrets_dir / "gmail_token.json"


@lru_cache
def get_settings() -> Settings:
    return Settings()
