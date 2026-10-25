"""FR-M1-09: cache, stale-on-error, backoff, breaker. Acceptance: network cut -> cached + stale."""

from __future__ import annotations

import httpx
import pytest

from app.core.clock import FakeClock
from app.data.errors import CircuitOpenError, ProviderHTTPError, ProviderUnavailableError
from app.data.http import get_json, make_client, raise_for_status
from app.data.resilience import (
    BreakerState,
    CircuitBreaker,
    ResilientCall,
    TtlCache,
    backoff_delay,
    is_retryable,
)


class Flaky:
    """Async callable failing ``fail_times`` then succeeding with ``value``."""

    def __init__(self, value: object, fail_times: int = 0, exc: Exception | None = None) -> None:
        self.value, self.fail_times, self.calls = value, fail_times, 0
        self.exc = exc or httpx.ConnectError("network cut")

    async def __call__(self) -> object:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.exc
        return self.value


async def _nosleep(_: float) -> None:
    return None


def _rc(clock: FakeClock, **kw: object) -> ResilientCall:
    kw.setdefault("sleep", _nosleep)
    return ResilientCall("test", clock, **kw)  # type: ignore[arg-type]


async def test_fresh_hit_does_not_refetch(clock: FakeClock) -> None:
    rc, fetch = _rc(clock), Flaky("v1")
    first = await rc.call("k", fetch)
    clock.advance(seconds=5)
    second = await rc.call("k", fetch)
    assert (first.stale, second.stale, fetch.calls) == (False, False, 1)
    assert second.age_seconds == pytest.approx(5)


async def test_network_cut_second_call_returns_cached_flagged_stale(clock: FakeClock) -> None:
    """PRD M1 acceptance: with the network cut, the second request returns cached data, stale."""
    rc = _rc(clock, retries=1)
    ok = await rc.call("k", Flaky("price=2005"), ttl=10)
    assert ok.stale is False
    clock.advance(seconds=60)  # entry expired
    down = Flaky("never", fail_times=99)
    got = await rc.call("k", down, ttl=10)
    assert got.value == "price=2005" and got.stale is True
    assert got.error == "ConnectError" and got.age_seconds == pytest.approx(60)
    assert down.calls == 2  # initial + one retry


async def test_no_cache_and_failure_raises_typed_error_naming_the_source(clock: FakeClock) -> None:
    rc = _rc(clock, retries=0)
    with pytest.raises(ProviderUnavailableError) as e:
        await rc.call("k", Flaky("x", fail_times=5))
    assert e.value.missing_input == "test"


async def test_retries_then_succeeds_with_backoff_delays(clock: FakeClock) -> None:
    delays: list[float] = []

    async def sleep(d: float) -> None:
        delays.append(d)

    rc = _rc(clock, retries=3, sleep=sleep, base_delay=1.0, max_delay=10.0, rng=lambda: 1.0)
    fetch = Flaky("ok", fail_times=2)
    res = await rc.call("k", fetch)
    assert res.value == "ok" and fetch.calls == 3 and delays == [1.0, 2.0]


async def test_non_retryable_errors_do_not_retry(clock: FakeClock) -> None:
    rc = _rc(clock, retries=3)
    fetch = Flaky("x", fail_times=9, exc=ProviderHTTPError("bad", status=400, retryable=False))
    with pytest.raises(ProviderUnavailableError):
        await rc.call("k", fetch)
    assert fetch.calls == 1


async def test_breaker_opens_serves_stale_then_recovers_via_half_open(clock: FakeClock) -> None:
    events: list[str] = []
    rc = _rc(
        clock,
        retries=0,
        breaker=CircuitBreaker(clock, failure_threshold=2, cooldown_seconds=30),
        observer=lambda _s, e: events.append(e),
    )
    await rc.call("k", Flaky("v"), ttl=1)
    clock.advance(seconds=10)
    bad = Flaky("x", fail_times=99)
    for _ in range(2):
        assert (await rc.call("k", bad)).stale
    assert rc.breaker.state is BreakerState.OPEN
    calls_before = bad.calls
    assert (await rc.call("k", bad)).stale and bad.calls == calls_before  # short-circuited
    assert "breaker_open" in events
    clock.advance(seconds=31)
    assert rc.breaker.state is BreakerState.HALF_OPEN
    good = Flaky("fresh")
    assert (await rc.call("k", good)).value == "fresh"
    assert rc.breaker.state is BreakerState.CLOSED


async def test_open_breaker_without_cache_raises_circuit_open(clock: FakeClock) -> None:
    rc = _rc(clock, retries=0, breaker=CircuitBreaker(clock, failure_threshold=1))
    with pytest.raises(ProviderUnavailableError):
        await rc.call("a", Flaky("x", fail_times=9))
    with pytest.raises(CircuitOpenError):
        await rc.call("b", Flaky("y"))


async def test_half_open_failure_reopens(clock: FakeClock) -> None:
    br = CircuitBreaker(clock, failure_threshold=1, cooldown_seconds=10)
    br.record_failure()
    assert br.state is BreakerState.OPEN and not br.allow()
    clock.advance(seconds=11)
    assert br.allow() and not br.allow()  # only one trial call
    br.record_failure()
    assert br.state is BreakerState.OPEN


def test_cache_expiry_and_eviction(clock: FakeClock) -> None:
    c: TtlCache[int] = TtlCache(clock, default_ttl=10, max_entries=2)
    c.set("a", 1)
    c.set("b", 2)
    c.set("c", 3)  # evicts oldest
    assert c.get("a") is None and len(c) == 2
    clock.advance(seconds=11)
    value, age, fresh = c.get("c") or (0, 0.0, True)
    assert (value, fresh) == (3, False) and age == pytest.approx(11)


def test_backoff_is_exponential_capped_and_jittered() -> None:
    assert [backoff_delay(i, 1, 100, 0.0) for i in range(4)] == [1, 2, 4, 8]
    assert backoff_delay(10, 1, 5, 0.0) == 5
    assert backoff_delay(0, 1, 5, 0.5, rng=lambda: 0.0) == 0.5
    assert backoff_delay(0, 1, 5, 0.5, rng=lambda: 1.0) == 1.0


def test_retryable_classification() -> None:
    assert is_retryable(httpx.ReadTimeout("t")) and is_retryable(ConnectionError())
    assert is_retryable(ProviderHTTPError("x", status=503, retryable=True))
    assert not is_retryable(ProviderHTTPError("x", status=404, retryable=False))
    assert not is_retryable(ValueError("x"))


async def test_http_helpers_map_status_and_json_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/ok":
            return httpx.Response(200, json={"a": 1})
        if path == "/limited":
            return httpx.Response(429)
        if path == "/missing":
            return httpx.Response(404)
        return httpx.Response(200, text="<html>not json</html>")

    async with make_client(transport=httpx.MockTransport(handler), base_url="http://x") as c:
        assert await get_json(c, "/ok", what="t") == {"a": 1}
        with pytest.raises(ProviderHTTPError) as limited:
            await get_json(c, "/limited", what="t")
        assert limited.value.retryable and limited.value.status == 429
        with pytest.raises(ProviderHTTPError) as missing:
            await get_json(c, "/missing", what="t")
        assert not missing.value.retryable
        with pytest.raises(ProviderHTTPError, match="invalid JSON"):
            await get_json(c, "/html", what="t")
    raise_for_status(httpx.Response(204), what="t")  # no error below 400
