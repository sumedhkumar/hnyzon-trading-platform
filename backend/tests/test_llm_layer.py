"""FR-M3-01/08/10: providers, timeouts and retries, redaction, cost accounting (unpriced != zero)."""

from __future__ import annotations

import asyncio
import json
import random
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import anthropic
import httpx
import httpx2
import pytest

from app.core.clock import FakeClock
from app.core.config import load_settings
from app.core.errors import ConfigError
from app.core.models.ops import LLMRequest
from app.llm.accounting import AccountingLLM, RunScope, UsageStore
from app.llm.anthropic_provider import AnthropicProvider, supports_effort
from app.llm.errors import (
    LLMAuthError,
    LLMBadRequest,
    LLMBudgetExceeded,
    LLMError,
    LLMOutputInvalid,
    LLMRateLimited,
    LLMRefused,
    LLMTimeout,
    LLMUnavailable,
)
from app.llm.factory import build_llm, build_provider
from app.llm.fake import FakeLLM, request_key
from app.llm.openai_compat import OpenAICompatProvider
from app.llm.pricing import Price, PriceTable
from app.llm.redact import redact
from app.llm.resilient import ResilientLLM
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.fakes import FakeKeyVault

D = Decimal
TENANT = __import__("uuid").UUID(int=5)


def req(tier: str = "fast", agent: str | None = None, **kw: Any) -> LLMRequest:
    return LLMRequest(tier=tier, system="sys", prompt="hello", agent=agent, **kw)  # type: ignore[arg-type]


# ---- pricing ----------------------------------------------------------------------------------------
def test_known_models_are_priced_from_published_rates() -> None:
    table = PriceTable()
    assert table.cost("claude-sonnet-5-5", 1_000_000, 1_000_000) == D(12)  # $2 in + $10 out
    assert table.cost("claude-opus-5-5", 1000, 500) == D("0.014")  # 4*0.001 + 20*0.0005
    assert table.cost("claude-opus-5-5", 0, 0, cache_read_tokens=1_000_000) == D("0.4")
    assert table.cost("claude-opus-5-5", 0, 0, cache_write_tokens=1_000_000) == D(
        "5"
    )  # 1.25x input


def test_unknown_models_are_unpriced_never_zero() -> None:
    table = PriceTable()
    assert table.cost("some-new-model", 10, 10) is None and not table.known("some-new-model")
    table.set("local-llama", Price(D(0), D(0)))  # a conscious $0 decision is explicit
    assert table.cost("local-llama", 10, 10) == D(0)
    assert table.cost("local-llama", 0, 0, cache_read_tokens=5) == D(
        0
    )  # no cache rate => input rate


# ---- redaction --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "secret",
    [
        # secret-scan: allow-next
        "sk-ant-api03-ABCDEFGHIJKLMNOP1234",
        # secret-scan: allow-next
        "AKIAABCDEFGHIJKLMNOP",
        "Authorization: Bearer abcdefghijklmnop12345678",
        "api_key=hunter2hunter2",
        # secret-scan: allow-next
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnopqrstuv",
        "a" * 40 + "0123456789",
        "1000000042",
    ],
)
def test_secrets_and_account_numbers_never_reach_the_provider(secret: str) -> None:
    out = redact(f"before {secret} after")
    assert secret not in out and out.startswith("before ") and out.endswith(" after")


def test_ordinary_market_text_survives_redaction() -> None:
    text = "XAUUSD M15 close 2000.30 ATR 5.5 spread 0.3 RSI 61.2 session london"
    assert redact(text) == text


# ---- fake LLM ---------------------------------------------------------------------------------------
async def test_fake_scripts_by_agent_and_cycles_lists() -> None:
    fake = FakeLLM(
        {"technical": ["one", "two"], "judge": lambda r: f"echo:{r.prompt}", "default": "dflt"}
    )
    assert (await fake.complete(req(agent="technical"))).text == "one"
    assert (await fake.complete(req(agent="technical"))).text == "two"
    assert (await fake.complete(req(agent="technical"))).text == "two"  # last entry repeats
    assert (await fake.complete(req("deep", agent="judge"))).text == "echo:hello"
    assert (await fake.complete(req(agent="other"))).text == "dflt"
    assert (await fake.complete(req())).model_id == "fake-fast" and (
        await fake.complete(req("deep"))
    ).model_id == "fake-deep"


async def test_fake_defaults_are_inert_and_unpriced() -> None:
    fake = FakeLLM()
    judge = json.loads((await fake.complete(req("deep", agent="judge"))).text)
    assert judge["take"] is False
    assert json.loads((await fake.complete(req(agent="technical"))).text)["claims"] == []
    assert PriceTable().cost((await fake.complete(req())).model_id, 1, 1) is None


async def test_fake_failure_injection_and_hanging() -> None:
    fake = FakeLLM("ok")
    fake.fail_next.append(LLMUnavailable("down"))
    with pytest.raises(LLMUnavailable):
        await fake.complete(req())
    assert (await fake.complete(req())).text == "ok"
    fake.fail["sentiment"] = LLMRateLimited("slow down")
    with pytest.raises(LLMRateLimited):
        await fake.complete(req(agent="sentiment"))
    fake.hang.add("macro")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await fake.complete(req(agent="macro"))


async def test_cassette_records_then_replays_without_the_inner_provider(tmp_path: Path) -> None:
    cassette = tmp_path / "tape.json"
    recorder = FakeLLM(mode="record", cassette=cassette, inner=FakeLLM("recorded answer"))
    first = await recorder.complete(req(agent="judge"))
    replay = FakeLLM(mode="replay", cassette=cassette)
    assert (await replay.complete(req(agent="judge"))).text == first.text == "recorded answer"
    with pytest.raises(LLMError, match="cassette"):
        await replay.complete(LLMRequest(tier="fast", system="other", prompt="never recorded"))
    assert request_key(req()) == request_key(req())
    with pytest.raises(ValueError):
        FakeLLM(mode="record")


# ---- resilient wrapper ---------------------------------------------------------------------------------
async def test_transient_errors_are_retried_with_jitter_then_succeed() -> None:
    fake = FakeLLM("fine")
    fake.fail_next += [LLMUnavailable("a"), LLMRateLimited("b")]
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    llm = ResilientLLM(fake, max_retries=2, base_delay=1.0, sleep=sleep, rng=random.Random(1))
    assert (await llm.complete(req())).text == "fine"
    assert len(fake.requests) == 3 and len(slept) == 2
    assert 0.5 <= slept[0] <= 1.5 and 1.0 <= slept[1] <= 3.0  # exponential, jittered


async def test_retries_are_bounded() -> None:
    fake = FakeLLM("x")
    fake.fail_next += [LLMUnavailable("1"), LLMUnavailable("2"), LLMUnavailable("3")]

    async def sleep(s: float) -> None:
        return None

    with pytest.raises(LLMUnavailable):
        await ResilientLLM(fake, max_retries=2, sleep=sleep).complete(req())
    assert len(fake.requests) == 3  # 1 try + 2 retries


@pytest.mark.parametrize(
    "error", [LLMAuthError("no"), LLMBadRequest("no"), LLMRefused("no"), LLMOutputInvalid("no")]
)
async def test_non_transient_errors_are_never_retried(error: LLMError) -> None:
    fake = FakeLLM("x")
    fake.fail_next.append(error)
    with pytest.raises(type(error)):
        await ResilientLLM(fake, max_retries=2).complete(req())
    assert len(fake.requests) == 1


async def test_per_tier_hard_timeouts_apply_even_to_a_hanging_provider() -> None:
    fake = FakeLLM("x")
    fake.hang.update({"a", "b"})

    async def sleep(s: float) -> None:
        return None

    llm = ResilientLLM(fake, timeout_fast=0.02, timeout_deep=0.2, max_retries=1, sleep=sleep)
    with pytest.raises(LLMTimeout, match="fast"):
        await llm.complete(req("fast", agent="a"))
    assert len(fake.requests) == 2  # timeouts are transient: one retry, then give up
    started = asyncio.get_event_loop().time()
    with pytest.raises(LLMTimeout, match="deep"):
        await ResilientLLM(fake, timeout_fast=0.02, timeout_deep=0.05, max_retries=0).complete(
            req("deep", agent="b")
        )
    assert asyncio.get_event_loop().time() - started >= 0.04  # the deep tier got its longer budget


async def test_outbound_text_is_redacted_before_the_provider_sees_it() -> None:
    fake = FakeLLM("x")
    await ResilientLLM(fake).complete(
        LLMRequest(tier="fast", system="key sk-abcdefghijklmnopqrst", prompt="acct 1000000042")
    )
    seen = fake.requests[0]
    assert "sk-abcdefghijklmnopqrst" not in seen.system and "1000000042" not in seen.prompt
    raw = FakeLLM("x")
    await ResilientLLM(raw, redact_outbound=False).complete(
        LLMRequest(tier="fast", system="s", prompt="acct 1000000042")
    )
    assert (
        "1000000042" in raw.requests[0].prompt and ResilientLLM(raw).name == "resilient(fake-llm)"
    )


# ---- accounting -------------------------------------------------------------------------------------
@pytest.fixture
async def usage(sqlite_db: Database, clock: FakeClock) -> UsageStore:
    from app.core.clock import SequentialIdGenerator

    async with sqlite_db.session(TENANT) as s:
        s.add(m.Tenant(id=TENANT, name="t", created_at=clock.now()))
    return UsageStore(sqlite_db, clock, SequentialIdGenerator(9000))


async def test_every_call_is_recorded_priced_when_known_and_unpriced_when_not(
    usage: UsageStore,
) -> None:
    scope = RunScope(TENANT, "run-1")
    priced = AccountingLLM(
        FakeLLM("a", model_fast="claude-sonnet-5-5"), usage, PriceTable(), scope, "technical"
    )
    unpriced = AccountingLLM(FakeLLM("b"), usage, PriceTable(), scope, "sentiment")
    r1 = await priced.complete(req())
    r2 = await unpriced.complete(req())
    assert r1.cost_usd is not None and r1.cost_usd > 0 and r2.cost_usd is None
    summary = await usage.run_cost(TENANT, "run-1")
    assert summary.calls == 2 and summary.unpriced_calls == 1 and not summary.complete
    assert summary.priced_cost_usd == r1.cost_usd and set(summary.by_agent) == {"technical"}
    assert "1 unpriced call(s)" in summary.render()
    other = await usage.run_cost(TENANT, "run-2")
    assert other.calls == 0 and other.complete and other.render().startswith("0 calls")


async def test_the_daily_cap_stops_the_next_call_and_unpriced_calls_do_not_count_as_free(
    usage: UsageStore,
) -> None:
    scope = RunScope(TENANT, "run-3")
    llm = AccountingLLM(
        FakeLLM("a", model_fast="claude-sonnet-5-5"),
        usage,
        PriceTable(),
        scope,
        "technical",
        limit_usd=D("0.000001"),
    )
    await llm.complete(
        req(prompt="x" * 4000) if False else LLMRequest(tier="fast", system="s", prompt="x" * 4000)
    )
    with pytest.raises(LLMBudgetExceeded, match="daily LLM budget"):
        await llm.complete(req())
    day = await usage.day_cost(TENANT)
    assert day.calls == 1 and day.priced_cost_usd > 0


async def test_accounting_tags_the_agent_on_the_request(usage: UsageStore) -> None:
    fake = FakeLLM("a")
    await AccountingLLM(fake, usage, PriceTable(), RunScope(TENANT, "r"), "macro").complete(req())
    assert fake.requests[0].agent == "macro"


# ---- Anthropic provider (fake SDK client) ---------------------------------------------------------------
class FakeSdk:
    def __init__(self, reply: Any = None, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reply, self.error = reply, error
        self.messages = NS(create=self._create)

    async def _create(self, **kw: Any) -> Any:
        self.calls.append(kw)
        if self.error:
            raise self.error
        return self.reply


def message(text: str = "{}", **kw: Any) -> NS:
    usage = NS(
        input_tokens=100, output_tokens=50, cache_read_input_tokens=0, cache_creation_input_tokens=0
    )
    return NS(
        content=[NS(type="thinking", thinking=""), NS(type="text", text=text)],
        usage=usage,
        model="claude-sonnet-5-5",
        stop_reason="end_turn",
        **kw,
    )


def provider(sdk: FakeSdk, **kw: Any) -> AnthropicProvider:
    async def key() -> str:
        return "sk-test-key"

    return AnthropicProvider(key, client_factory=lambda k: sdk, **kw)


async def test_request_shape_per_tier_follows_the_current_api_rules() -> None:
    sdk = FakeSdk(message())
    p = provider(sdk)
    await p.complete(LLMRequest(tier="fast", system="S", prompt="P", max_tokens=777))
    await p.complete(LLMRequest(tier="deep", system="S", prompt="P"))
    fast, deep = sdk.calls
    assert fast["model"] == "claude-sonnet-5-5" and deep["model"] == "claude-opus-5-5"
    assert fast["output_config"] == {"effort": "low"} and deep["output_config"] == {
        "effort": "high"
    }
    assert fast["max_tokens"] == 777 and fast["system"] == "S"
    assert fast["messages"] == [{"role": "user", "content": [{"type": "text", "text": "P"}]}]
    for call in (fast, deep):  # things the current models reject must never be sent
        assert "thinking" not in call and "temperature" not in call and "top_p" not in call
        assert call["messages"][-1]["role"] == "user"  # no assistant prefill


async def test_structured_output_and_images_are_opt_in() -> None:
    sdk = FakeSdk(message())

    async def loader(ref: str) -> tuple[str, bytes]:
        return "image/png", b"\x89PNG"

    p = provider(sdk, structured_outputs=True, image_loader=loader)
    await p.complete(
        LLMRequest(
            tier="fast",
            system="S",
            prompt="P",
            json_schema={"type": "object"},
            image_refs=("chart-1",),
        )
    )
    call = sdk.calls[0]
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": {"type": "object"}}
    image, text = call["messages"][0]["content"]
    assert (
        image["type"] == "image"
        and image["source"]["media_type"] == "image/png"
        and image["source"]["data"] == "iVBORw=="
    )
    assert text["text"] == "P"
    plain = FakeSdk(message())
    await provider(plain).complete(
        LLMRequest(tier="fast", system="S", prompt="P", json_schema={"type": "object"})
    )
    assert "format" not in plain.calls[0]["output_config"]
    with pytest.raises(LLMBadRequest, match="image loader"):
        await provider(FakeSdk(message())).complete(
            LLMRequest(tier="fast", system="S", prompt="P", image_refs=("x",))
        )


async def test_response_is_parsed_priced_and_cache_tokens_are_counted() -> None:
    usage = NS(
        input_tokens=1000,
        output_tokens=500,
        cache_read_input_tokens=2000,
        cache_creation_input_tokens=100,
    )
    reply = NS(
        content=[NS(type="text", text="a"), NS(type="text", text="b")],
        usage=usage,
        model="claude-opus-5-5",
        stop_reason="end_turn",
    )
    response = await provider(FakeSdk(reply)).complete(req("deep"))
    assert (
        response.text == "ab"
        and response.model_id == "claude-opus-5-5"
        and response.input_tokens == 3100
    )
    # 1000*4 + 500*20 + 2000*0.4 + 100*4*1.25 per million
    assert response.cost_usd == D("0.0153") and response.stop_reason == "end_turn"


async def test_an_unknown_model_comes_back_unpriced() -> None:
    reply = message()
    reply.model = "claude-future-9"
    assert (await provider(FakeSdk(reply)).complete(req())).cost_usd is None


async def test_a_refusal_is_an_error_not_an_answer() -> None:
    reply = message()
    reply.stop_reason = "refusal"
    reply.stop_details = NS(category="cyber")
    with pytest.raises(LLMRefused, match="cyber"):
        await provider(FakeSdk(reply)).complete(req())


def sdk_error(cls: type[Exception], status: int = 400) -> Exception:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(status, request=request, json={"error": {"message": "x"}})
    if cls is anthropic.APITimeoutError:
        return cls(request=request)  # type: ignore[call-arg]
    if cls is anthropic.APIConnectionError:
        return cls(request=request)  # type: ignore[call-arg]
    return cls("boom", response=response, body=None)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (sdk_error(anthropic.APITimeoutError), LLMTimeout),
        (sdk_error(anthropic.RateLimitError, 429), LLMRateLimited),
        (sdk_error(anthropic.AuthenticationError, 401), LLMAuthError),
        (sdk_error(anthropic.PermissionDeniedError, 403), LLMAuthError),
        (sdk_error(anthropic.APIConnectionError), LLMUnavailable),
        (sdk_error(anthropic.InternalServerError, 500), LLMUnavailable),
        (sdk_error(anthropic.BadRequestError, 400), LLMBadRequest),
        (RuntimeError("kaboom"), LLMUnavailable),
    ],
)
async def test_sdk_errors_map_to_our_retry_classes_without_leaking_details(
    error: Exception, expected: type[LLMError]
) -> None:
    with pytest.raises(expected) as e:
        await provider(FakeSdk(error=error)).complete(req())
    assert "sk-test-key" not in str(e.value)


async def test_a_missing_key_is_an_auth_error_and_a_rotated_key_gets_a_new_client() -> None:
    async def empty() -> str:
        return ""

    with pytest.raises(LLMAuthError):
        await AnthropicProvider(empty).complete(req())
    keys = ["k1", "k1", "k2"]
    built: list[str] = []

    async def rotating() -> str:
        return keys.pop(0)

    sdk = FakeSdk(message())

    def factory(k: str) -> FakeSdk:
        built.append(k)
        return sdk

    p = AnthropicProvider(rotating, client_factory=factory)
    for _ in range(3):
        await p.complete(req())
    assert built == ["k1", "k2"] and "sk-" not in repr(p)


def test_effort_is_only_sent_to_models_that_accept_it() -> None:
    assert (
        supports_effort("claude-opus-5-5")
        and supports_effort("claude-sonnet-4-6")
        and not supports_effort("claude-haiku-4-5")
    )


async def test_older_models_get_no_effort_parameter() -> None:
    sdk = FakeSdk(message())
    await provider(sdk, model_fast="claude-haiku-4-5").complete(req())
    assert "output_config" not in sdk.calls[0]


async def test_the_default_sdk_client_is_built_lazily_with_sdk_retries_off() -> None:
    async def key() -> str:
        return "sk-test-key"

    p = AnthropicProvider(key, base_url="http://localhost:9")
    client = p._default_factory("sk-test-key")
    assert client.max_retries == 0 and str(client.base_url).startswith("http://localhost:9")
    await client.close()


# ---- OpenAI-compatible --------------------------------------------------------------------------------
def compat(handler: Any, **kw: Any) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        "http://llm.local/v1",
        model_fast="small",
        model_deep="big",
        transport=httpx.MockTransport(handler),
        **kw,
    )


async def test_openai_compatible_round_trip_with_json_mode_and_auth() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(
            path=request.url.path,
            auth=request.headers.get("authorization"),
            body=json.loads(request.content),
        )
        return httpx.Response(
            200,
            json={
                "model": "small",
                "choices": [{"message": {"content": '{"a":1}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            },
        )

    async def key() -> str:
        return "tok"

    p = compat(handler, api_key=key)
    r = await p.complete(
        LLMRequest(tier="fast", system="S", prompt="P", json_schema_name="verdict")
    )
    assert (
        r.text == '{"a":1}' and (r.input_tokens, r.output_tokens) == (7, 3) and r.cost_usd is None
    )
    assert seen["path"] == "/v1/chat/completions" and seen["auth"] == "Bearer tok"
    assert seen["body"]["model"] == "small" and seen["body"]["response_format"] == {
        "type": "json_object"
    }
    assert "tok" not in repr(p)
    await p.aclose()


async def test_openai_compatible_prices_registered_local_models_and_sends_images() -> None:
    bodies: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    async def loader(ref: str) -> tuple[str, bytes]:
        return "image/png", b"x"

    table = PriceTable()
    table.set("big", Price(D(0), D(0)))  # a self-hosted model registered at $0 on purpose
    p = compat(handler, prices=table, image_loader=loader)
    r = await p.complete(LLMRequest(tier="deep", system="S", prompt="P", image_refs=("c",)))
    assert r.cost_usd == D(0) and r.model_id == "big"
    content = bodies[0]["messages"][1]["content"]
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    with pytest.raises(LLMBadRequest):
        await compat(handler).complete(
            LLMRequest(tier="fast", system="S", prompt="P", image_refs=("c",))
        )


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, LLMAuthError),
        (403, LLMAuthError),
        (429, LLMRateLimited),
        (503, LLMUnavailable),
        (400, LLMBadRequest),
    ],
)
async def test_openai_compatible_status_codes_map_to_error_classes(
    status: int, expected: type[LLMError]
) -> None:
    with pytest.raises(expected):
        await compat(lambda r: httpx.Response(status, json={})).complete(req())


async def test_openai_compatible_transport_and_shape_failures() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no", request=request)

    with pytest.raises(LLMTimeout):
        await compat(timeout).complete(req())
    with pytest.raises(LLMUnavailable):
        await compat(refused).complete(req())
    with pytest.raises(LLMOutputInvalid):
        await compat(lambda r: httpx.Response(200, json={"unexpected": True})).complete(req())


# ---- factory ------------------------------------------------------------------------------------------
async def test_factory_builds_each_backend_and_fails_closed_on_bad_config() -> None:
    vault = FakeKeyVault()
    assert isinstance(build_provider(load_settings(llm_provider="fake"), vault), FakeLLM)
    anth = build_provider(load_settings(llm_provider="anthropic"), vault)
    assert isinstance(anth, AnthropicProvider)
    with pytest.raises(LLMAuthError):  # no key in the vault yet
        await anth.complete(req())
    with pytest.raises(ConfigError, match="llm_openai_base_url"):
        build_provider(load_settings(llm_provider="openai_compat"), vault)
    local = build_provider(
        load_settings(llm_provider="openai_compat", llm_openai_base_url="http://x/v1"), vault
    )
    assert isinstance(local, OpenAICompatProvider)
    await local.aclose()
    with pytest.raises(ConfigError, match="llm_provider"):
        build_provider(load_settings(llm_provider="mystery"), vault)
    stack = build_llm(load_settings(), vault)
    assert (await stack.complete(req())).model_id == "fake-fast"
    await vault.put_secret("anthropic:api_key", "k")
    assert isinstance(
        build_provider(load_settings(llm_provider="anthropic"), vault), AnthropicProvider
    )


async def test_factory_deepseek_uses_env_key_then_vault() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(
            200,
            json={"model": "deepseek-chat", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        )

    vault = FakeKeyVault()
    for settings, expect in (
        (load_settings(llm_provider="deepseek", deepseek_api_key="sk-env"), "Bearer sk-env"),
        (load_settings(llm_provider="deepseek"), None),
    ):
        provider = build_provider(settings, vault)
        assert isinstance(provider, OpenAICompatProvider)
        assert str(provider._client.base_url).startswith("https://api.deepseek.com")
        provider._client = httpx.AsyncClient(base_url="https://api.deepseek.com", transport=httpx.MockTransport(handler))
        await provider.complete(req())
        assert seen[-1] == expect
        await provider.aclose()
    await vault.put_secret("llm:api_key", "sk-vault")
    provider = build_provider(load_settings(llm_provider="deepseek"), vault)
    provider._client = httpx.AsyncClient(base_url="https://api.deepseek.com", transport=httpx.MockTransport(handler))
    await provider.complete(req())
    assert seen[-1] == "Bearer sk-vault"
