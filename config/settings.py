"""
config/settings.py
------------------
Central configuration for Stoma backend.
Reads all environment variables using Pydantic BaseSettings.

- Raises a clear error at startup if any required variable is missing.
- Provides typed, validated access to every secret and config value.
- Single source of truth — import `settings` anywhere in the app.

Usage:
    from config.settings import settings
    print(settings.SUPABASE_URL)
"""

from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache
from typing import Literal


class Settings(BaseSettings):
    """
    All environment variables the app needs.
    Pydantic validates types and raises on startup if required vars are missing.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",          # ignore unknown env vars — safe for CI/CD environments
    )

    # ── App ────────────────────────────────────────────────────────────────────
    APP_NAME: str = "Sellsi API"
    APP_VERSION: str = "0.7.9"
    ENVIRONMENT: Literal["development", "staging", "production"] = "production"
    DEBUG: bool = False

    # ── Server ─────────────────────────────────────────────────────────────────
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    ALLOWED_ORIGINS: str = "http://localhost:3000"   # comma-separated in .env for prod

    # ── Supabase ───────────────────────────────────────────────────────────────
    SUPABASE_URL: str                                # e.g. https://xyz.supabase.co
    SUPABASE_ANON_KEY: str                           # public anon key
    SUPABASE_SERVICE_ROLE_KEY: str                   # secret — never expose to frontend

    # ── Auth (JWT) ─────────────────────────────────────────────────────────────
    JWT_SECRET: str                                  # long random string, min 32 chars
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60        # 1 hour
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 30

   # ── Bright Data ────────────────────────────────────────────────────────────
    BRIGHTDATA_API_KEY: str
    BRIGHTDATA_ZONE_AMAZON: str = "amazon_in"
    BRIGHTDATA_ZONE_FLIPKART: str = "stoma_flipkart_"
    BRIGHTDATA_BASE_URL: str = "https://api.brightdata.com"
    BRIGHTDATA_BESTSELLER_DATASET_ID: str = ""   # e.g. gd_l1vijixj9g2vp7563

    # ── Razorpay ───────────────────────────────────────────────────────────────
    RAZORPAY_KEY_ID: str                             # rzp_live_xxx or rzp_test_xxx
    RAZORPAY_KEY_SECRET: str
    RAZORPAY_WEBHOOK_SECRET: str                     # set in Razorpay dashboard

    # ── Paddle (global payments) ──────────────────────────────────────────────
    PADDLE_API_KEY: str = ""
    PADDLE_WEBHOOK_SECRET: str = ""
    PADDLE_ENVIRONMENT: Literal["sandbox", "production"] = "sandbox"

    # ── Rate limiting ──────────────────────────────────────────────────────────
    RATE_LIMIT_PER_MINUTE: int = 30                  # requests per user per minute
    SCRAPE_TIMEOUT_SECONDS: int = 30                 # max wait for a scrape response

    # ── Workers / Cron ────────────────────────────────────────────────────────
    BSR_REFRESH_INTERVAL_HOURS: int = 6
    ALERT_CHECK_HOUR: int = 0                        # midnight IST

    # ── Internal automation ───────────────────────────────────────────────────
    INTERNAL_CRON_SECRET: str = ""                   # shared secret for /internal/* endpoints (cron-job.org)

    # ── Redis (optional cache — empty = disabled) ──────────────────────────────
    REDIS_URL: str = ""

    # ── Claude API (Phase 2+) ─────────────────────────────────────────────────
    ANTHROPIC_API_KEY: str = ""                      # empty until Phase 2

    # ── Groq (Trending Intelligence) ──────────────────────────────────────────
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "openai/gpt-oss-120b"

    # ── Email for Scale alerts + morning digest (leave blank to disable email) ──
    RESEND_API_KEY: str = ""
    ALERT_FROM_EMAIL: str = "AppStoma <alerts@appstoma.site>"

    # ── Daily tracking billing (ALL OFF by default: nothing is charged until you switch it on) ──
    DAILY_BILLING_ENABLED: bool = False
    DAILY_BILLING_MARKETS: str = "IN"              # start with IN; add "IN,US,GB" after patch 13b
    TRACK_CREDITS_PER_PRODUCT_DAY: float = 0.6     # change later when you raise prices; no code change
    KEYWORD_GROUP_CREDITS_PER_DAY: int = 1

    # ─── Computed helpers ──────────────────────────────────────────────────────
    @property
    def allowed_origins_list(self) -> list[str]:
        """Parse comma-separated ALLOWED_ORIGINS into a list for CORS middleware."""
        return [origin.strip() for origin in self.ALLOWED_ORIGINS.split(",")]

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def is_development(self) -> bool:
        return self.ENVIRONMENT == "development"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    Returns a cached Settings instance.
    Called once at startup — subsequent calls return the same object.
    Use this function everywhere instead of instantiating Settings() directly.
    """
    return Settings()


# Module-level singleton — import this directly anywhere in the app.
# Example: from config.settings import settings
settings = get_settings()