"""OpenAI-compatible chat-completions provider (FR-M3-01) - for local/self-hosted models (Ollama, vLLM, LM Studio) and any
gateway that speaks ``POST {base_url}/chat/completions``. Also the intended route for the SLM option (FR-M3-09).

Unknown models are *unpriced* unless the operator adds them to the ``PriceTable``; local models can be registered at $0
explicitly (a conscious choice, never a default).
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.core.models.ops import LLMRequest, LLMResponse
from app.llm.errors import (
    LLMAuthError,
    LLMBadRequest,
    LLMOutputInvalid,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
)
from app.llm.pricing import PriceTable

ApiKey = Callable[[], Awaitable[str | None]]
ImageLoader = Callable[[str], Awaitable[tuple[str, bytes]]]


class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(
        self,
        base_url: str,
        *,
        model_fast: str,
        model_deep: str,
        api_key: ApiKey | None = None,
        prices: PriceTable | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        image_loader: ImageLoader | None = None,
        json_mode: bool = True,
        timeout: float = 120.0,
    ) -> None:
        self._models = {"fast": model_fast, "deep": model_deep}
        self._api_key, self._prices, self._images, self._json_mode = (
            api_key,
            prices or PriceTable(),
            image_loader,
            json_mode,
        )
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), transport=transport, timeout=timeout
        )

    def __repr__(self) -> str:
        return f"OpenAICompatProvider(fast={self._models['fast']}, deep={self._models['deep']})"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _user_content(self, request: LLMRequest) -> Any:
        if not request.image_refs:
            return request.prompt
        parts: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
        for ref in request.image_refs:
            if self._images is None:
                raise LLMBadRequest("an image was supplied but no image loader is configured")
            media_type, data = await self._images(ref)
            url = f"data:{media_type};base64,{base64.standard_b64encode(data).decode()}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
        return parts

    async def complete(self, request: LLMRequest) -> LLMResponse:
        model = self._models[request.tier]
        body: dict[str, Any] = {
            "model": model, "max_tokens": request.max_tokens,
            "messages": [{"role": "system", "content": request.system}, {"role": "user", "content": await self._user_content(request)}],
        }  # fmt: skip
        if self._json_mode and request.json_schema_name:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        key = await self._api_key() if self._api_key else None
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            response = await self._client.post("/chat/completions", json=body, headers=headers)
        except httpx.TimeoutException:
            raise LLMTimeout("the LLM server timed out") from None
        except httpx.HTTPError:
            raise LLMUnavailable("the LLM server could not be reached") from None
        code = response.status_code
        if code in (401, 403):
            raise LLMAuthError("the LLM server rejected the credentials")
        if code == 429:
            raise LLMRateLimited("the LLM server rate limit was hit")
        if code >= 500:
            raise LLMUnavailable(f"the LLM server answered HTTP {code}")
        if code >= 400:
            raise LLMBadRequest(f"the LLM server refused the request (HTTP {code})")
        try:
            data = response.json()
            choice = data["choices"][0]
            text = choice["message"]["content"] or ""
            usage = data.get("usage") or {}
            tokens_in, tokens_out = (
                int(usage.get("prompt_tokens", 0)),
                int(usage.get("completion_tokens", 0)),
            )
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMOutputInvalid("the LLM server sent an unexpected response shape") from None
        model_id = str(data.get("model") or model)
        return LLMResponse(
            text=text, model_id=model_id, input_tokens=tokens_in, output_tokens=tokens_out,
            cost_usd=self._prices.cost(model_id, tokens_in, tokens_out), stop_reason=choice.get("finish_reason"),
        )  # fmt: skip
