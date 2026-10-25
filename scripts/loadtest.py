"""Performance check against the PRD section 6 budgets, on the real composition root (in-process, offline).

    uv run python scripts/loadtest.py [--webhooks 200] [--rules-only 40] [--ai 40] [--rate-per-minute 50 --seconds 30] [--scale 1.0] [--json out.json]

What it measures (all with wall-clock time):

* **webhook ack** - POST /api/v1/webhooks/{id} (token mode): budget p95 < 500 ms.
* **rules_only verdict** - from the trigger to a stored decision with no model call: budget p95 < 2 s.
* **ai_filter verdict** - the full pipeline (4 analysts in parallel, then the judge, then the risk engine) against a *latency-modelled* fake model
  (fast tier ~1.5 s, deep tier ~4 s, +/-30 % jitter, scaled by ``--scale``): budget p95 < 45 s.
* **sustained intake** - triggers arrive open-loop at ``--rate-per-minute`` (budget: 50/min); every one must be judged, none dropped, and the
  p95 arrival-to-verdict time must stay inside the same 45 s.

Honest limits: this is the application in one process over ASGI. It excludes the network, TLS, a real model's latency distribution, the
queue broker and multi-process scale-out, so it bounds the application's own overhead and queueing - it is not a capacity plan.
The latency model's numbers are assumptions, printed with the report.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from app.llm.fake import FakeLLM  # noqa: E402
from app.platform.db.session import Database  # noqa: E402
from app.triggers.queue import TriggerJob  # noqa: E402
from tests.dbutil import migrate_up  # noqa: E402
from tests.pipe_rig import script  # noqa: E402
from tests.stack_rig import TENANT, Rig, make_rig  # noqa: E402

BUDGETS = {
    "webhook_ack_p95_ms": 500.0,
    "rules_only_p95_s": 2.0,
    "ai_filter_p95_s": 45.0,
    "sustained_p95_s": 45.0,
}


class LatencyLLM:
    """A fake model that takes time like a real one: fast tier ~1.5 s, deep tier ~4 s, jittered, optionally scaled."""

    def __init__(
        self,
        inner: FakeLLM,
        *,
        fast: float = 1.5,
        deep: float = 4.0,
        jitter: float = 0.3,
        scale: float = 1.0,
        seed: int = 7,
    ) -> None:
        self.inner, self._base, self._jitter, self._scale = (
            inner,
            {"fast": fast, "deep": deep},
            jitter,
            scale,
        )
        self._rng = random.Random(seed)
        self.name = "latency-modelled-fake"

    async def complete(self, request: Any) -> Any:
        base = self._base[request.tier] * self._scale
        await asyncio.sleep(max(0.0, base * (1 + self._rng.uniform(-self._jitter, self._jitter))))
        return await self.inner.complete(request)

    @property
    def requests(self) -> list[Any]:
        return self.inner.requests  # type: ignore[no-any-return]


@dataclass
class Stat:
    name: str
    n: int
    p50: float
    p95: float
    p99: float
    max: float
    unit: str


@dataclass
class Report:
    stats: list[Stat] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    assumptions: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks)


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


def stat(name: str, values: list[float], unit: str) -> Stat:
    return Stat(
        name,
        len(values),
        statistics.median(values) if values else 0.0,
        percentile(values, 0.95),
        percentile(values, 0.99),
        max(values, default=0.0),
        unit,
    )


INSTRUMENTS = [
    "XAUUSD",
    "EURUSD",
    "GBPUSD",
    "USDJPY",
    "AUDUSD",
    "USDCAD",
    "NZDUSD",
    "USDCHF",
]  # one signal runs at a time per instrument


INSTRUMENT_OF: dict[str, str] = {}


async def make_strategy(rig: Rig, name: str, mode: str, instrument: str = "XAUUSD") -> str:
    created = await rig.client.post(
        "/api/v1/strategies",
        json={
            "name": name,
            "instrument": instrument,
            "timeframe": "M15",
            "trigger_mode": mode,
            "config": {
                "budget": {"max_triggers_per_hour": 100000, "max_llm_usd_per_day": "100000"}
            },
        },
    )
    assert created.status_code == 201, created.text
    sid = str(created.json()["id"])
    INSTRUMENT_OF[sid] = instrument
    await rig.client.post(f"/api/v1/strategies/{sid}/skills", json={"slug": "smc-intraday"})
    state = await rig.client.post(f"/api/v1/strategies/{sid}/state", json={"to": "paper"})
    assert state.status_code == 200, state.text
    return sid


async def prepare(rig: Rig) -> None:
    await rig.client.put(
        "/api/v1/settings/limits",
        json={
            "changes": {
                "allowed_instruments": INSTRUMENTS,
                "allowed_sessions": [],
                "max_open_positions": 50,
            }
        },
    )
    await rig.client.post("/api/v1/skills/seed-library", json={})


_BAR_LOCK = asyncio.Lock()


async def post_trigger(rig: Rig, sid: str) -> tuple[uuid.UUID | None, float]:
    """Manual trigger on the next bar; returns the trigger id and the ack latency."""
    body = {
        "strategy": sid,
        "instrument": INSTRUMENT_OF[sid],
        "timeframe": "M15",
        "direction": "buy",
    }
    async with _BAR_LOCK:  # one new bar per signal: two concurrent callers must not share a bar (they would be deduplicated)
        rig.clock.advance(minutes=15)
        started = time.perf_counter()
        response = await rig.client.post("/api/v1/triggers", json=body)
        elapsed = time.perf_counter() - started
    data = response.json()
    return (uuid.UUID(data["trigger_id"]) if data.get("trigger_id") else None), elapsed


async def run(
    webhooks: int,
    rules_only: int,
    ai: int,
    rate_per_minute: int,
    seconds: float,
    scale: float,
    tmp: Path,
) -> Report:
    report = Report(
        assumptions={
            "llm_fast_s": 1.5 * scale,
            "llm_deep_s": 4.0 * scale,
            "jitter": 0.3,
            "transport": "in-process ASGI (no network/TLS)",
            "database": "SQLite file",
        }
    )
    url = f"sqlite+aiosqlite:///{(tmp / 'load.sqlite3').as_posix()}"
    await migrate_up(url)
    db = Database(url, pool_size=20, max_overflow=40)
    inner = FakeLLM(script(), model_fast="claude-sonnet-5-5", model_deep="claude-opus-5-5")
    llm = LatencyLLM(inner, scale=scale)
    try:
        async with make_rig(
            db,
            tmp,
            llm=llm,
            db_pool_size=20,
            webhook_rate_limit_per_minute=1_000_000,
            webhook_ip_rate_limit_per_minute=1_000_000,
        ) as rig:  # type: ignore[arg-type]
            await prepare(rig)

            # 1. webhook acknowledgement
            shadow = await make_strategy(rig, "load-webhook", "shadow")
            cred = (
                await rig.client.post(
                    "/api/v1/webhook-credentials", json={"label": "load", "mode": "token"}
                )
            ).json()
            acks: list[float] = []
            for k in range(webhooks):
                payload = {
                    "strategy": shadow,
                    "instrument": "XAUUSD",
                    "timeframe": "M15",
                    "direction": "buy",
                    "bar_time": f"2026-01-05T{(k // 4) % 12:02d}:{(k % 4) * 15:02d}:00Z",
                }
                started = time.perf_counter()
                response = await rig.client.post(
                    f"/api/v1/webhooks/{cred['credential_id']}",
                    json=payload,
                    headers={"X-Hnyzon-Token": cred["secret"]},
                )
                acks.append((time.perf_counter() - started) * 1000)
                assert response.status_code in (200, 202), response.text
            report.stats.append(stat("webhook ack", acks, "ms"))
            report.checks.append(
                {
                    "name": "webhook ack p95 < 500 ms",
                    "ok": percentile(acks, 0.95) < BUDGETS["webhook_ack_p95_ms"],
                    "value": percentile(acks, 0.95),
                }
            )

            # 2. rules_only verdict
            plain = await make_strategy(rig, "load-rules-only", "rules_only")
            took: list[float] = []
            for _ in range(rules_only):
                job_id, _ack = await post_trigger(rig, plain)
                started = time.perf_counter()
                await rig.stack.runtime.dispatcher.handle(TriggerJob(TENANT, job_id))  # type: ignore[arg-type]
                took.append(time.perf_counter() - started)
            report.stats.append(stat("rules_only verdict", took, "s"))
            report.checks.append(
                {
                    "name": "rules_only p95 < 2 s",
                    "ok": percentile(took, 0.95) < BUDGETS["rules_only_p95_s"],
                    "value": percentile(took, 0.95),
                }
            )

            # 3. ai_filter verdict (latency-modelled model), several strategies at once as a busy tenant would have
            lanes = [
                await make_strategy(rig, f"load-ai-{i}", "ai_filter") for i in range(15)
            ]  # a strategy runs one signal at a time (single-flight)
            ai_times: list[float] = []

            async def one(lane: str) -> None:
                job_id, _ack = await post_trigger(rig, lane)
                started = time.perf_counter()
                await rig.stack.runtime.dispatcher.handle(TriggerJob(TENANT, job_id))  # type: ignore[arg-type]
                ai_times.append(time.perf_counter() - started)

            for batch in range(0, ai, 5):
                await asyncio.gather(*(one(lane) for lane in lanes[: min(5, ai - batch)]))
            report.stats.append(stat("ai_filter trigger -> verdict", ai_times, "s"))
            report.checks.append(
                {
                    "name": "ai_filter p95 < 45 s",
                    "ok": percentile(ai_times, 0.95) < BUDGETS["ai_filter_p95_s"],
                    "value": percentile(ai_times, 0.95),
                }
            )

            # 4. sustained intake at the PRD's aggregate rate, open loop
            total = max(1, int(rate_per_minute * seconds / 60))
            interval = 60.0 / rate_per_minute
            latencies: list[float] = []
            tasks: list[asyncio.Task[None]] = []
            sustained_ids: list[uuid.UUID] = []

            async def arrival(lane: str) -> None:
                started = time.perf_counter()
                job_id, _ack = await post_trigger(rig, lane)
                assert job_id is not None
                sustained_ids.append(job_id)
                await rig.stack.runtime.dispatcher.handle(TriggerJob(TENANT, job_id))
                latencies.append(time.perf_counter() - started)

            begin = time.perf_counter()
            for i in range(total):
                tasks.append(asyncio.create_task(arrival(lanes[i % len(lanes)])))
                await asyncio.sleep(
                    max(
                        0.0,
                        begin
                        + (i + 1) * interval * min(1.0, max(scale, 0.05))
                        - time.perf_counter(),
                    )
                )
            await asyncio.gather(*tasks)
            statuses = [
                (await rig.client.get(f"/api/v1/triggers/{trigger_id}")).json()["status"]
                for trigger_id in sustained_ids
            ]
            coalesced = sum(
                1 for x in statuses if x == "queued"
            )  # waiting behind a run on the same instrument, by design
            stuck = [x for x in statuses if x in ("received", "processing")]
            report.stats.append(
                stat(f"sustained {rate_per_minute}/min arrival -> verdict", latencies, "s")
            )
            report.checks.append(
                {
                    "name": "sustained: no trigger stuck or dropped (coalesced ones wait behind a run on the same instrument)",
                    "ok": len(latencies) == total and not stuck,
                    "value": len(latencies),
                    "coalesced": coalesced,
                }
            )
            report.checks.append(
                {
                    "name": "sustained p95 < 45 s",
                    "ok": percentile(latencies, 0.95) < BUDGETS["sustained_p95_s"],
                    "value": percentile(latencies, 0.95),
                }
            )
    finally:
        await db.dispose()
    return report


def render(report: Report) -> str:
    lines = [f"{'measurement':48} {'n':>5} {'p50':>9} {'p95':>9} {'p99':>9} {'max':>9}"]
    for s in report.stats:
        lines.append(
            f"{s.name:48} {s.n:>5} {s.p50:>7.1f}{s.unit} {s.p95:>7.1f}{s.unit} {s.p99:>7.1f}{s.unit} {s.max:>7.1f}{s.unit}"
        )
    lines.append("")
    lines.extend(
        f"{'PASS' if c['ok'] else 'FAIL'}  {c['name']}  (measured {c['value']:.3f}"
        + (f", {c['coalesced']} coalesced" if c.get("coalesced") else "")
        + ")"
        for c in report.checks
    )
    lines.append("")
    lines.append("assumptions: " + json.dumps(report.assumptions))
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--webhooks", type=int, default=200)
    parser.add_argument("--rules-only", type=int, default=40)
    parser.add_argument("--ai", type=int, default=40)
    parser.add_argument("--rate-per-minute", type=int, default=50)
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="multiplies the modelled model latency (1.0 = realistic)",
    )
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        report = asyncio.run(
            run(
                args.webhooks,
                args.rules_only,
                args.ai,
                args.rate_per_minute,
                args.seconds,
                args.scale,
                Path(tmp),
            )
        )
    print(render(report))
    if args.json:
        args.json.write_text(
            json.dumps(
                {
                    "stats": [asdict(s) for s in report.stats],
                    "checks": report.checks,
                    "assumptions": report.assumptions,
                },
                indent=2,
            )
        )
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
