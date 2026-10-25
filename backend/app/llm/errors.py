"""LLM errors. Retryability is a property of the class so the retry wrapper never guesses."""

from __future__ import annotations

from app.core.errors import HnyzonError


class LLMError(HnyzonError):
    code = "llm_error"
    retryable = False


class LLMTimeout(LLMError):
    code = "llm_timeout"
    retryable = True


class LLMUnavailable(LLMError):
    """Connection failure or a 5xx from the provider."""

    code = "llm_unavailable"
    retryable = True


class LLMRateLimited(LLMError):
    code = "llm_rate_limited"
    retryable = True


class LLMAuthError(LLMError):
    code = "llm_auth_error"


class LLMBadRequest(LLMError):
    code = "llm_bad_request"


class LLMRefused(LLMError):
    """The provider's safety classifiers declined the request (stop_reason == "refusal")."""

    code = "llm_refused"


class LLMOutputInvalid(LLMError):
    """The text was not valid JSON for the requested schema even after salvage and retries."""

    code = "llm_output_invalid"


class LLMBudgetExceeded(LLMError):
    """The tenant's daily LLM spend cap is reached: degrade gracefully (FR-M3-08)."""

    code = "llm_budget_exceeded"
