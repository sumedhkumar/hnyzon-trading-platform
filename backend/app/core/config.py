"""Layered configuration: defaults < config file (YAML/TOML) < environment (FR-M11-12).

Env vars use the ``HNYZON_`` prefix. A config file path may be given via
``HNYZON_CONFIG_FILE``. LIVE execution is refused unless explicitly enabled
(principle 4: paper before live).
"""

from __future__ import annotations

import os
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from app.core.enums import Environment
from app.core.errors import ConfigError


class _FileSource(PydanticBaseSettingsSource):
    """Loads HNYZON_CONFIG_FILE (.yaml/.yml/.toml) if set."""

    def _load(self) -> dict[str, Any]:
        path = os.environ.get("HNYZON_CONFIG_FILE")
        if not path:
            return {}
        p = Path(path)
        if not p.is_file():
            raise ConfigError(f"HNYZON_CONFIG_FILE not found: {p}")
        raw = p.read_bytes()
        if p.suffix == ".toml":
            return tomllib.loads(raw.decode())
        data = yaml.safe_load(raw) or {}
        if not isinstance(data, dict):
            raise ConfigError("config file must contain a mapping")
        return data

    def get_field_value(  # pragma: no cover - abstract hook; __call__ below is what is used
        self, field: Any, field_name: str
    ) -> tuple[Any, str, bool]:
        return self._load().get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return self._load()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HNYZON_", env_file=(str(Path(__file__).resolve().parents[3] / ".env"), ".env"), extra="ignore", frozen=True)

    environment: Environment = Field(
        default=Environment.PAPER, description="Environment badge: PAPER, DEMO or LIVE."
    )
    live_execution_enabled: bool = Field(
        default=False,
        description="Master switch for real-money execution. Must stay false until Phase 3 gates pass.",
    )
    mt5_terminal_path: str | None = Field(
        default=None,
        description="Path to the local MetaTrader 5 terminal64.exe; empty lets the MetaTrader5 package find the installed terminal.",
    )
    setup_wizard_enabled: bool = Field(
        default=True,
        description="Show the first-run screen that connects MT5 and TradingView and applies default limits until that is done.",
    )
    tradingview_bridge_dir: str | None = Field(
        default=None,
        description="Folder of the local TradingView MCP bridge (contains src/server.js); empty looks for ./tradingview-bridge next to the project.",
    )
    region_flags: dict[str, bool] = Field(
        default_factory=dict,
        description="Per-region feature flags, e.g. {'IN_LIVE_DHAN': false} (FR-M11-08).",
    )
    database_url: str = Field(
        default="sqlite+aiosqlite:///./hnyzon.sqlite3",
        description="SQLAlchemy async URL. Postgres in production, SQLite for the self-host edition.",
    )
    redis_url: str | None = Field(
        default=None, description="Redis URL for cache, rate limits and SSE fan-out; optional."
    )
    log_level: str = Field(default="INFO", description="Root log level.")
    default_tenant_name: str = Field(
        default="default", description="Tenant created on first run in self-host mode."
    )
    single_tenant: bool = Field(
        default=True, description="Self-host: tenancy collapsed to the default tenant."
    )
    # --- Module 2: data layer ------------------------------------------------------------
    finnhub_api_key: SecretStr | None = Field(
        default=None, description="Finnhub API key; when absent news falls back to RSS."
    )
    news_source: str = Field(
        default="static",
        description="Headline source: static (empty, offline/tests) | live (Finnhub when a key is set, else free RSS).",
    )
    sentiment_scorer: str = Field(
        default="lexicon",
        description="Headline scorer: lexicon (built in) | finbert (local model, needs the `ml` extra; falls back to lexicon).",
    )
    news_feeds_file: str | None = Field(
        default=None, description="YAML overriding the bundled RSS feed list (verify URLs)."
    )
    nse_holidays_file: str | None = Field(
        default=None,
        description="YAML of NSE trading holidays per year; a missing year is treated as closed.",
    )
    calendar_feed_url: str | None = Field(
        default=None, description="Weekly economic calendar JSON feed URL (verify before use)."
    )
    data_cache_ttl_seconds: int = Field(
        default=30, ge=1, description="Default TTL for cached provider responses."
    )
    data_stale_after_seconds: int = Field(
        default=120, ge=1, description="A tick older than this is flagged stale in snapshots."
    )
    embedded_dispatcher: bool = Field(
        default=True,
        description="Run the trigger dispatcher inside the API process (single-node edition).",
    )
    process_when_market_closed: bool = Field(
        default=False, description="Process triggers even when the instrument's market is closed."
    )
    # --- Module 2: trigger engine -------------------------------------------------------
    secret_key: SecretStr | None = Field(
        default=None,
        description="Master key (urlsafe base64, 32 bytes) for the local encrypted vault.",
    )
    vault_file: str = Field(
        default="./hnyzon.vault.json", description="Path of the local encrypted secret store."
    )
    webhook_max_body_bytes: int = Field(
        default=65536, ge=1024, description="Maximum webhook body size; larger gets HTTP 413."
    )
    webhook_replay_window_seconds: int = Field(
        default=300, ge=5, description="Accepted clock skew / replay window for signed webhooks."
    )
    webhook_rate_limit_per_minute: int = Field(
        default=60, ge=1, description="Webhook requests per tenant per minute before HTTP 429."
    )
    webhook_ip_rate_limit_per_minute: int = Field(
        default=120, ge=1, description="Webhook requests per source IP per minute before HTTP 429."
    )
    trigger_default_max_per_hour: int = Field(
        default=30, ge=1, description="Default per-strategy trigger budget per hour."
    )
    llm_default_max_usd_per_day: Decimal = Field(
        default=Decimal("5.00"), ge=0, description="Default per-tenant LLM spend cap per day (USD)."
    )
    # --- Module 4: execution ------------------------------------------------------------
    order_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="Hard timeout for a single broker order call; expiry => outcome UNKNOWN.",
    )
    max_quote_age_seconds: int = Field(
        default=30, ge=1, description="Pre-flight: a broker quote older than this blocks the order."
    )
    max_price_drift_fraction: Decimal = Field(
        default=Decimal("0.25"), gt=0,
        description="Pre-flight: block if price moved more than this fraction of the stop distance since the signal.",
    )  # fmt: skip
    unknown_resolve_attempts: int = Field(
        default=3,
        ge=1,
        description="Lookups by client order id before an UNKNOWN order is left to the reconciler.",
    )
    unknown_resolve_delay_seconds: float = Field(
        default=1.0,
        ge=0,
        description="Delay between client-order-id lookups while resolving an UNKNOWN order.",
    )
    reconcile_interval_seconds: int = Field(
        default=30,
        ge=5,
        description="How often the reconciler compares broker state with the database.",
    )
    kill_switch_timeout_seconds: float = Field(
        default=8.0,
        gt=0,
        description="Per-broker time budget for the kill-switch close sweep (target < 10 s total).",
    )
    # --- Module 5: LLM + agents -----------------------------------------------------------
    llm_provider: str = Field(
        default="fake",
        description="LLM backend: anthropic | deepseek | openai_compat | fake (offline, deterministic).",
    )
    llm_model_fast: str = Field(
        default="claude-sonnet-5-5", description="Model id for the fast tier (analysts, summaries)."
    )
    llm_model_deep: str = Field(
        default="claude-opus-5-5",
        description="Model id for the deep tier (the judge, thinking on).",
    )
    llm_timeout_fast_seconds: float = Field(
        default=90.0, gt=0, description="Hard timeout per fast-tier call."
    )
    llm_timeout_deep_seconds: float = Field(
        default=240.0, gt=0, description="Hard timeout per deep-tier call."
    )
    llm_max_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Retries (with jitter) for transient LLM errors; never for auth/refusal.",
    )
    llm_openai_base_url: str | None = Field(
        default=None,
        description="Base URL of an OpenAI-compatible server (e.g. http://localhost:11434/v1).",
    )
    deepseek_api_key: SecretStr | None = Field(
        default=None,
        description="DeepSeek API key for llm_provider=deepseek; when absent the vault key llm:api_key is used.",
    )
    deepseek_base_url: str = Field(
        default="https://api.deepseek.com",
        description="Base URL of the DeepSeek API (chat completions are served under it).",
    )
    context_token_budget: int = Field(
        default=24000,
        ge=2000,
        description="Target size of the bounded prompt (context pack), in tokens.",
    )
    judge_fallback: str = Field(
        default="skip",
        description="When the judge is unavailable: skip | rules_only (flagged ai_reviewed=false).",
    )
    # --- Module 7: composition, notifications, operations ------------------------------------
    data_provider: str = Field(
        default="fake",
        description=(
            "Market data source: fake (deterministic demo data) | yfinance (research-grade) | "
            "mt5 (live candles from the MetaTrader 5 terminal for the MT5 venue) | "
            "tradingview (live candles from the connected TradingView Desktop chart for the MT5 venue). "
            "mt5 and tradingview keep demo data for the other venues and the paper broker."
        ),
    )
    paper_starting_balance: Decimal = Field(
        default=Decimal("10000"),
        gt=0,
        description="Starting balance of the built-in paper account.",
    )
    public_base_url: str = Field(
        default="http://localhost:8000",
        description="External URL of the API; used to build approve/reject links in notifications.",
    )
    start_kill_switch_engaged: bool = Field(
        default=False,
        description="Boot with the tenant kill switch engaged (use after a restore or an incident; see the DR runbook).",
    )
    supervisors_enabled: bool = Field(
        default=True,
        description="Run the supervised background services (execution loop, scheduled jobs) in the API process.",
    )
    telegram_chat_id: str | None = Field(
        default=None,
        description="Telegram chat for notifications. The bot token lives in the vault at 'telegram:bot_token'.",
    )
    smtp_host: str | None = Field(
        default=None, description="SMTP server for e-mail notifications (STARTTLS)."
    )
    smtp_port: int = Field(default=587, ge=1, le=65535, description="SMTP port.")
    smtp_user: str | None = Field(
        default=None, description="SMTP user; the password lives in the vault at 'smtp:password'."
    )
    smtp_from: str | None = Field(
        default=None, description="Sender address for notification e-mails."
    )
    notify_email_to: str | None = Field(
        default=None, description="Recipient of notification e-mails."
    )
    archive_dir: str = Field(
        default="./hnyzon-archive",
        description="Where the exact prompt context of every decision is kept (include it in backups).",
    )
    replay_data_dir: str | None = Field(
        default=None,
        description="Folder of <INSTRUMENT>_<TIMEFRAME>.csv history (time,open,high,low,close,volume) used by backtests.",
    )
    frontend_dir: str | None = Field(
        default=None,
        description="Folder with the built dashboard (frontend/dist). Default: auto-detected next to the backend; the API serves it at /.",
    )
    db_pool_size: int = Field(
        default=10, ge=1, description="Database connections kept open per process."
    )
    db_max_overflow: int = Field(
        default=20, ge=0, description="Extra connections allowed under burst load."
    )
    backup_dir: str = Field(default="./backups", description="Where scheduled backups are written.")
    backup_keep: int = Field(
        default=14, ge=1, description="How many backups the scheduled job keeps."
    )
    # --- Module 8: platform hardening ---------------------------------------------------
    auth_mode: Literal["none", "local", "jwt"] = Field(
        default="none",
        description="Who may use the API: 'none' (development and the demo: everyone is the owner), 'local' (e-mail + password + TOTP, "
        "server-side sessions) or 'jwt' (tokens from a managed identity provider). Live trading and multi-tenant mode refuse 'none'.",
    )
    setup_token: SecretStr | None = Field(
        default=None,
        description="One-time code needed to create the first owner account in 'local' mode. When unset a random one is printed in the server log at start.",
    )
    login_rate_limit_per_minute: int = Field(
        default=20,
        ge=1,
        description="Sign-in and first-run setup attempts per minute per client address (on top of the per-account lock-out).",
    )
    cookie_secure: bool = Field(
        default=False, description="Mark the session cookie Secure (set true behind HTTPS)."
    )
    jwt_issuer: str | None = Field(
        default=None, description="Expected 'iss' of identity-provider tokens (auth_mode=jwt)."
    )
    jwt_audience: str | None = Field(
        default=None, description="Expected 'aud' of identity-provider tokens (auth_mode=jwt)."
    )
    jwt_jwks_url: str | None = Field(
        default=None, description="The identity provider's JWKS URL (auth_mode=jwt)."
    )
    rule_isolation: Literal["process", "container"] = Field(
        default="process",
        description="Where user-supplied rule code runs: 'process' (a limited child process) or 'container' (a throw-away container per evaluation; "
        "recommended for shared deployments, needs docker/podman and the hnyzon-rule-worker image).",
    )
    rule_worker_image: str = Field(
        default="hnyzon-rule-worker:latest",
        description="Container image for rule_isolation=container.",
    )
    kms_provider: Literal["local", "aws"] = Field(
        default="local",
        description="Where the vault's key-encryption key lives: 'local' (derived from HNYZON_SECRET_KEY) or 'aws' (AWS KMS).",
    )
    aws_kms_key_arn: str | None = Field(
        default=None, description="AWS KMS key ARN for kms_provider=aws."
    )
    admin_database_url: str | None = Field(
        default=None,
        description="Table-owner database URL used ONLY for erasure of append-only evidence on request. Leave unset to disable erasure.",
    )
    erasure_receipts_file: str = Field(
        default="./erasure-receipts.jsonl",
        description="Where erasure receipts (no personal data) are appended.",
    )
    plans_file: str | None = Field(
        default=None, description="YAML with plan definitions; built-in plans are used when unset."
    )
    legal_dir: str | None = Field(
        default=None,
        description="Folder with terms.md, risk-disclosure.md and privacy.md; default: docs/legal next to the backend.",
    )
    stripe_api_key: SecretStr | None = Field(
        default=None, description="Stripe secret key (billing)."
    )
    stripe_webhook_secret: SecretStr | None = Field(
        default=None, description="Stripe webhook signing secret."
    )
    stripe_price_ids: dict[str, str] = Field(
        default_factory=dict, description="Plan name -> Stripe price id."
    )
    razorpay_key_id: str | None = Field(
        default=None, description="Razorpay key id (billing, India)."
    )
    razorpay_key_secret: SecretStr | None = Field(default=None, description="Razorpay key secret.")
    razorpay_webhook_secret: SecretStr | None = Field(
        default=None, description="Razorpay webhook secret."
    )
    razorpay_plan_ids: dict[str, str] = Field(
        default_factory=dict, description="Plan name -> Razorpay plan id."
    )
    retention_days: dict[str, int] = Field(
        default_factory=dict,
        description="Override how long operational rows are kept, e.g. {'notification_log': 30}. Evidence tables are never pruned by age.",
    )
    otel_enabled: bool = Field(default=False, description="Enable OpenTelemetry tracing.")
    otel_endpoint: str | None = Field(
        default=None,
        description="OTLP/HTTP traces endpoint, e.g. http://collector:4318/v1/traces. "
        "Tracing without an endpoint creates spans but exports nothing.",
    )

    @field_validator("log_level")
    @classmethod
    def _level(cls, v: str) -> str:
        v = v.upper()
        if v not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"invalid log level {v}")
        return v

    @model_validator(mode="after")
    def _live_requires_flag(self) -> Settings:
        if self.environment is Environment.LIVE and not self.live_execution_enabled:
            raise ValueError(
                "environment=LIVE refused: HNYZON_LIVE_EXECUTION_ENABLED is false (fail closed)"
            )
        return self

    @model_validator(mode="after")
    def _real_money_and_tenants_need_login(self) -> Settings:
        if self.auth_mode == "none" and (
            self.environment is Environment.LIVE or not self.single_tenant
        ):
            raise ValueError(
                "HNYZON_AUTH_MODE=none is refused for environment=LIVE and for multi-tenant mode: "
                "set HNYZON_AUTH_MODE to 'local' or 'jwt' (fail closed)"
            )
        if self.auth_mode == "jwt" and not (
            self.jwt_issuer and self.jwt_audience and self.jwt_jwks_url
        ):
            raise ValueError(
                "auth_mode=jwt needs HNYZON_JWT_ISSUER, HNYZON_JWT_AUDIENCE and HNYZON_JWT_JWKS_URL"
            )
        if self.kms_provider == "aws" and not self.aws_kms_key_arn:
            raise ValueError("kms_provider=aws needs HNYZON_AWS_KMS_KEY_ARN")
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # earlier = higher priority: init > env > .env > file > defaults
        return (init_settings, env_settings, dotenv_settings, _FileSource(settings_cls))


def load_settings(**overrides: Any) -> Settings:
    try:
        return Settings(**overrides)
    except ValueError as exc:  # pydantic ValidationError subclasses ValueError
        raise ConfigError(str(exc)) from exc
