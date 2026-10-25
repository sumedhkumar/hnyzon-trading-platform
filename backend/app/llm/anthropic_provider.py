"""Anthropic Claude provider via the official SDK (FR-M3-01).

* ``fast`` tier = Sonnet-class (default ``claude-sonnet-5-5``), ``deep`` = Opus-class (``claude-opus-5-5``); ids are
  configuration, never hard-coded here.
* Thinking is left at the model default (adaptive on the 5.x family); depth is steered with ``output_config.effort``
  (``low`` for the fast tier, ``high`` for the judge). ``budget_tokens`` and ``thinking: disabled`` are deliberately never
  sent - the current models reject them.
* The SDK's own retries are OFF (``max_retries=0``): ``ResilientLLM`` owns timeouts and retries so every provider behaves
  the same and a retry is always visible in our logs.
* ``stop_reason == "refusal"`` raises ``LLMRefused`` (never parsed as an answer).
* The API key is read from the vault on every call and never stored on the instance or in error messages.

NOT live-verified in this repository (needs a key); the request shape follows the SDK documentation and is covered by a
fake SDK client in tests.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.models.ops import LLMRequest, LLMResponse
from app.llm.errors import (
    LLMAuthError,
    LLMBadRequest,
    LLMError,
    LLMRateLimited,
    LLMRefused,
    LLMTimeout,
    LLMUnavailable,
)
from app.llm.pricing import PriceTable

ApiKey = Callable[[], Awaitable[str]]
ImageLoader = Callable[[str], Awaitable[tuple[str, bytes]]]  # ref -> (media_type, bytes)
EFFORT_PREFIXES = ("claude-fable", "claude-mythos", "claude-opus-5", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8",
                   "claude-sonnet-5", "claude-sonnet-4-6", "claude-haiku-5")  # fmt: skip


def supports_effort(model_id: str) -> bool:
    return model_id.startswith(EFFORT_PREFIXES)


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        api_key: ApiKey,
        *,
        model_fast: str = "claude-sonnet-5-5",
        model_deep: str = "claude-opus-5-5",
        prices: PriceTable | None = None,
        client_factory: Callable[[str], Any] | None = None,
        image_loader: ImageLoader | None = None,
        effort_fast: str = "low",
        effort_deep: str = "high",
        structured_outputs: bool = False,
        base_url: str | None = None,
    ) -> None:
        self._api_key, self._prices = api_key, prices or PriceTable()
        self._models = {"fast": model_fast, "deep": model_deep}
        self._effort = {"fast": effort_fast, "deep": effort_deep}
        self._factory = client_factory or self._default_factory
        self._images, self._structured, self._base_url = image_loader, structured_outputs, base_url
        self._clients: dict[str, Any] = {}

    def __repr__(self) -> str:
        return f"AnthropicProvider(fast={self._models['fast']}, deep={self._models['deep']})"

    def _default_factory(self, key: str) -> Any:
        import anthropic

        return anthropic.AsyncAnthropic(api_key=key, max_retries=0, base_url=self._base_url)

    async def _client(self) -> Any:
        key = await self._api_key()
        if not key:
            raise LLMAuthError("no Anthropic API key is configured")
        client = self._clients.get(key)
        if client is None:
            self._clients = {key: self._factory(key)}  # one live client; a rotated key replaces it
            client = self._clients[key]
        return client

    async def _content(self, request: LLMRequest) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for ref in request.image_refs:
            if self._images is None:
                raise LLMBadRequest("an image was supplied but no image loader is configured")
            media_type, data = await self._images(ref)
            blocks.append(
                {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": base64.standard_b64encode(data).decode()}}
            )  # fmt: skip
        blocks.append({"type": "text", "text": request.prompt})
        return blocks

    async def complete(self, request: LLMRequest) -> LLMResponse:
        model = self._models[request.tier]
        client = await self._client()
        output_config: dict[str, Any] = {}
        if supports_effort(model):
            output_config["effort"] = self._effort[request.tier]
        if self._structured and request.json_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": request.json_schema}
        kwargs: dict[str, Any] = {
            "model": model, "max_tokens": request.max_tokens, "system": request.system,
            "messages": [{"role": "user", "content": await self._content(request)}],
        }  # fmt: skip
        if output_config:
            kwargs["output_config"] = output_config
        try:
            message = await client.messages.create(**kwargs)
        except LLMError:
            raise
        except Exception as exc:
            raise self._map_error(exc) from None
        return self._to_response(message, model)

    def _to_response(self, message: Any, model: str) -> LLMResponse:
        if getattr(message, "stop_reason", None) == "refusal":
            category = getattr(getattr(message, "stop_details", None), "category", None)
            raise LLMRefused(f"the model declined this request ({category or 'safety'})")
        text = "".join(b.text for b in message.content if getattr(b, "type", None) == "text")
        usage = message.usage
        cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cache_write = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        fresh = int(usage.input_tokens)
        out = int(usage.output_tokens)
        model_id = str(getattr(message, "model", None) or model)
        return LLMResponse(
            text=text, model_id=model_id, input_tokens=fresh + cache_read + cache_write, output_tokens=out,
            cost_usd=self._prices.cost(model_id, fresh, out, cache_read_tokens=cache_read, cache_write_tokens=cache_write),
            stop_reason=getattr(message, "stop_reason", None),
        )  # fmt: skip

    @staticmethod
    def _map_error(exc: Exception) -> LLMError:
        import anthropic

        if isinstance(exc, anthropic.APITimeoutError):
            return LLMTimeout("the Anthropic API timed out")
        if isinstance(exc, anthropic.RateLimitError):
            return LLMRateLimited("the Anthropic API rate limit was hit")
        if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            return LLMAuthError("the Anthropic API rejected the credentials")
        if isinstance(exc, anthropic.APIConnectionError):
            return LLMUnavailable("the Anthropic API could not be reached")
        if isinstance(exc, anthropic.APIStatusError):
            if exc.status_code >= 500 or exc.status_code == 529:
                return LLMUnavailable(f"the Anthropic API answered HTTP {exc.status_code}")
            return LLMBadRequest(f"the Anthropic API refused the request (HTTP {exc.status_code})")
        return LLMUnavailable(f"unexpected LLM client failure ({type(exc).__name__})")
