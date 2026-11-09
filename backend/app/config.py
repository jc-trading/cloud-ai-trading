"""
Application configuration using Pydantic BaseSettings.
All settings are loaded from environment variables or .env file.
"""

from pydantic import field_validator
from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    # App
    APP_NAME: str = "Cloud AI Trading"
    APP_VERSION: str = "1.0.0"
    ENVIRONMENT: str = "local"
    DEBUG: bool = False
    SQL_ECHO: bool = False
    LOG_LEVEL: str = "INFO"
    API_V1_PREFIX: str = "/api/v1"

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@db:5432/cloud_ai_trading"
    DATABASE_URL_SYNC: str = "postgresql://postgres:postgres@db:5432/cloud_ai_trading"
    DB_NAME: str = "cloud_ai_trading"
    DB_USER: str = "postgres"
    DB_PASSWORD: str = "postgres"
    POSTGRES_DB: str = "cloud_ai_trading"
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 5

    # Redis
    REDIS_URL: str = "redis://redis:6379/0"

    # Auth / JWT
    # Self-service /auth/register is closed by default: this is a single-operator
    # system, and an open endpoint on a public host is a free account factory.
    ALLOW_REGISTER: bool = False
    SECRET_KEY: str = "change-this-to-a-secure-random-string"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Encryption (for API keys)
    ENCRYPTION_KEY: str = "change-this-to-a-fernet-key"

    # AI Provider Configuration — which backend app.modules.llm.client talks to.
    AI_PROVIDER: str = "claude"  # Options: "claude", "deepseek", "claude_cli"

    @field_validator("AI_PROVIDER")
    @classmethod
    def _validate_ai_provider(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("claude", "deepseek", "claude_cli"):
            raise ValueError("AI_PROVIDER must be 'claude', 'deepseek' or 'claude_cli'")
        return v

    # Claude API
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-haiku-4-5-20251001"  # Changed to cheaper Haiku model

    # DeepSeek API — reached through its Anthropic-compatible endpoint, so the
    # same `anthropic` SDK drives both providers.
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_MODEL: str = "deepseek-v4-flash"  # Or "deepseek-v4-pro"
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com/anthropic"

    # Claude Code CLI (`claude -p`) billed to the Max subscription via a
    # `claude setup-token` OAuth token; capped per UTC day.
    CLAUDE_CLI_PATH: str = "claude"
    CLAUDE_CLI_MODEL: str = "haiku"
    CLAUDE_CLI_TIMEOUT_SECONDS: float = 60.0
    CLAUDE_CLI_DAILY_CAP: int = 300
    CLAUDE_CODE_OAUTH_TOKEN: str = ""

    # News (P6/P7): Alpaca news ingestion, extraction budget and source scoring
    NEWS_ENABLED: bool = True
    NEWS_POLL_OVERLAP_MINUTES: int = 30
    NEWS_BACKFILL_HOURS: int = 72
    NEWS_MAX_PAGES_PER_TICK: int = 20
    NEWS_HTTP_TIMEOUT_SECONDS: float = 20.0
    NEWS_MAX_SYMBOLS: int = 5
    NEWS_MERGE_WINDOW_HOURS: int = 12
    NEWS_MERGE_MIN_RATIO: float = 0.92
    NEWS_EXTRACT_MAX_AGE_HOURS: int = 36
    NEWS_BATCH_SIZE: int = 8
    NEWS_MAX_CALLS_PER_TICK: int = 4
    NEWS_LLM_DAILY_BUDGET: int = 150
    NEWS_JUDGE_DAILY_BUDGET: int = 20
    NEWS_MAX_ATTEMPTS: int = 2
    NEWS_REVIEW_MIN_PROB: int = 60
    NEWS_ACTION_MIN_PROB: int = 70
    NEWS_NOTIFY_MIN_PROB: int = 80
    NEWS_NOTIFY_DAILY_MAX: int = 10
    NEWS_SOURCE_MIN_N: int = 20
    NEWS_ACTION_MIN_LIFT: float = 1.2
    NEWS_DISABLE_BELOW_LIFT: float = 0.75
    NEWS_DISABLE_CONSECUTIVE_DAYS: int = 3
    NEWS_PRIOR_STRENGTH: float = 10.0
    NEWS_PRIOR_MEAN_DEFAULT: float = 0.40
    NEWS_PRIOR_MIN_GLOBAL_N: int = 100
    NEWS_HIT_MIN_EXCESS_PCT: float = 1.0
    NEWS_NODATA_GRACE_SESSIONS: int = 5

    # Celery
    CELERY_BROKER_URL: str = "redis://redis:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://redis:6379/2"

    # Analysis
    ANALYSIS_INTERVAL_MINUTES: int = 3

    # CORS
    CORS_ORIGINS: list[str] = ["http://localhost:5173", "http://localhost:3000"]

    # Alpaca (system-level keys for market data — separate from user connections)
    ALPACA_API_KEY: str = ""
    ALPACA_API_SECRET: str = ""
    # Which Alpaca environment the system-level keys belong to: "paper" | "live".
    # Sets the default trading endpoint for adapters that aren't given an
    # explicit mode. NOTE: auto-execution ignores this and stays paper-forced
    # (modules/execution/service.py) until the go-live gating is decided.
    ALPACA_MODE: str = "paper"

    @field_validator("ALPACA_MODE")
    @classmethod
    def _validate_alpaca_mode(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("paper", "live"):
            raise ValueError("ALPACA_MODE must be 'paper' or 'live'")
        return v

    @property
    def ALPACA_TRADING_URL(self) -> str:
        # Only the two official endpoints — deliberately NOT free-form via env,
        # so a config edit can never redirect the paper-forced execution path
        # to the live endpoint.
        if self.ALPACA_MODE == "live":
            return "https://api.alpaca.markets"
        return "https://paper-api.alpaca.markets"
    BINANCE_API_KEY: str = ""
    BINANCE_API_SECRET: str = ""

    # Finnhub (fundamental analysis data source — earnings, estimates, news, profile)
    FINNHUB_API_KEY: str = ""

    # Chart candles read from the local Parquet store (quant.data.bars.get_bars)
    # instead of the Alpaca IEX REST endpoint. Off = the REST path only.
    MARKET_CANDLES_FROM_STORE: bool = True

    # Exchange defaults
    DEFAULT_SIMULATE_BALANCE: float = 10000.0  # USDT
    BINANCE_FEE_RATE: float = 0.001  # 0.1%
    ALPACA_FEE_RATE: float = 0.0  # commission-free

    # Telegram notifications
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""

    # SMTP notification channel (Gmail App Password)
    SMTP_USER: str = ""
    SMTP_APP_PASSWORD: str = ""

    # HALT sentinel: its EXISTENCE refuses all sim entries even when the DB is
    # down. Env-overridable so host-run dev/tests don't need /app (review #11).
    HALT_SENTINEL_PATH: str = "/app/runtime/HALT"

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True,
        "extra": "ignore",
    }


@lru_cache()
def get_settings() -> Settings:
    return Settings()


# Module-level instance for use in non-request contexts (e.g., Celery tasks, notifications)
settings = get_settings()
