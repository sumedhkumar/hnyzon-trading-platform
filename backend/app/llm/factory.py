"""Build the configured LLM stack: provider -> resilient (timeouts, retries, redaction)."""

from __future__ import annotations

from app.core.config import Settings
from app.core.errors import ConfigError
from app.core.interfaces import KeyVault, LLMProvider
from app.llm.anthropic_provider import AnthropicProvider
from app.llm.fake import FakeLLM
from app.llm.openai_compat import OpenAICompatProvider
from app.llm.pricing import PriceTable
from app.llm.resilient import ResilientLLM

ANTHROPIC_KEY = "anthropic:api_key"
OPENAI_COMPAT_KEY = "llm:api_key"


def build_provider(
    settings: Settings, vault: KeyVault, prices: PriceTable | None = None
) -> LLMProvider:
    prices = prices or PriceTable()
    kind = settings.llm_provider
    if kind == "fake":
        return FakeLLM()
    if kind == "anthropic":

        async def key() -> str:
            try:
                return await vault.get_secret(ANTHROPIC_KEY)
            except KeyError:
                return ""  # the provider turns an empty key into an auth error

        return AnthropicProvider(
            key,
            model_fast=settings.llm_model_fast,
            model_deep=settings.llm_model_deep,
            prices=prices,
        )
    if kind == "openai_compat":
        if not settings.llm_openai_base_url:
            raise ConfigError(
                "llm_provider=openai_compat needs llm_openai_base_url",
                missing_input="llm_openai_base_url",
            )

        async def optional_key() -> str | None:
            try:
                return await vault.get_secret(OPENAI_COMPAT_KEY)
            except KeyError:
                return None  # many local servers need no key

        return OpenAICompatProvider(
            settings.llm_openai_base_url, model_fast=settings.llm_model_fast, model_deep=settings.llm_model_deep,
            api_key=optional_key, prices=prices,
        )  # fmt: skip
    if kind == "deepseek":
        env_key = settings.deepseek_api_key.get_secret_value() if settings.deepseek_api_key else ""

        async def deepseek_key() -> str | None:
            if env_key:
                return env_key
            try:
                return await vault.get_secret(OPENAI_COMPAT_KEY)
            except KeyError:
                return None  # the server answers 401 -> LLMAuthError

        return OpenAICompatProvider(
            settings.deepseek_base_url, model_fast=settings.llm_model_fast, model_deep=settings.llm_model_deep,
            api_key=deepseek_key, prices=prices,
        )  # fmt: skip
    raise ConfigError(f"unknown llm_provider {kind!r}", missing_input="llm_provider")


def build_llm(
    settings: Settings, vault: KeyVault, prices: PriceTable | None = None
) -> ResilientLLM:
    return ResilientLLM(
        build_provider(settings, vault, prices),
        timeout_fast=settings.llm_timeout_fast_seconds,
        timeout_deep=settings.llm_timeout_deep_seconds,
        max_retries=settings.llm_max_retries,
    )
