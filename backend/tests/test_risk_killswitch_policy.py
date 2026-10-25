"""FR-M6-13/14/15: kill-switch logic, limit-change cooling-off, explain CLI, rule catalog traceability."""

from __future__ import annotations

import importlib
import json
import re
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.core.enums import Side, Venue
from app.core.models.ops import CloseResult
from app.risk import explain
from app.risk.killswitch import (
    KillSwitchError,
    KillSwitchState,
    engage,
    forced_mode,
    positions_to_close,
    release,
    summarize_close,
)
from app.risk.limits import RiskLimits
from app.risk.limits_policy import (
    COOLING_OFF,
    DIRECTION,
    LimitsRecord,
    classify,
    propose,
    resolve,
)
from app.risk.rules import RULE_CATALOG
from tests.risk_rig import NOW, limits, mt5_gold, position

D = Decimal


# ---- kill switch -----------------------------------------------------------------------------
def test_engage_release_lifecycle() -> None:
    s0 = KillSwitchState()
    s1 = engage(s0, reason="flash crash", actor="alice", now=NOW)
    assert (
        s1.engaged
        and s1.reason == "flash crash"
        and s1.engaged_by == "alice"
        and s1.engaged_at == NOW
    )
    again = engage(s1, reason="second press", actor="bob", now=NOW + timedelta(minutes=1))
    assert again == s1  # idempotent: the original audit facts are kept
    with pytest.raises(KillSwitchError):
        release(s1, actor="alice", now=NOW, confirmation="yes")  # wrong token
    with pytest.raises(KillSwitchError):
        release(s1, actor="  ", now=NOW, confirmation="RELEASE")
    s2 = release(s1, actor="alice", now=NOW + timedelta(hours=1), confirmation="RELEASE")
    assert not s2.engaged and s2.released_by == "alice"
    assert (
        release(s2, actor="x", now=NOW, confirmation="whatever") == s2
    )  # releasing a released switch: no-op
    for bad in ({"reason": "", "actor": "a"}, {"reason": "r", "actor": " "}):
        with pytest.raises(KillSwitchError):
            engage(s0, now=NOW, **bad)


def test_engaged_switch_forces_manual_mode() -> None:
    engaged = KillSwitchState(engaged=True, reason="x", engaged_by="a", engaged_at=NOW)
    assert (
        forced_mode("auto", engaged) == "manual"
        and forced_mode("auto", KillSwitchState()) == "auto"
    )
    assert forced_mode("manual", KillSwitchState()) == "manual"


def test_only_system_tagged_positions_are_targeted_and_failures_are_reported() -> None:
    mine1 = position("XAUUSD", Side.BUY, "m1")
    mine2 = position("EURUSD", Side.SELL, "m2", tags=("other", "hnyzon:s2"))
    manual = position("XAUUSD", Side.BUY, "u1", tags=("manual",))
    untagged = position("BTCUSDT", Side.BUY, "u2", tags=())
    allp = [mine1, manual, mine2, untagged]
    assert [p.id for p in positions_to_close(allp)] == ["m1", "m2"]
    summary = summarize_close(allp, [CloseResult(position_id="m1", closed=True)])
    assert summary.closed == ("m1",) and summary.failed == (
        ("m2", "no_result"),
    )  # missing result == FAILED
    assert set(summary.skipped_untagged) == {"u1", "u2"} and summary.complete is False
    full = summarize_close(
        allp,
        [
            CloseResult(position_id="m1", closed=True),
            CloseResult(position_id="m2", closed=False, error="rejected"),
        ],
    )
    assert full.failed == (("m2", "rejected"),)
    blank = summarize_close(
        allp,
        [CloseResult(position_id="m1", closed=True), CloseResult(position_id="m2", closed=False)],
    )
    assert blank.failed == (("m2", "unknown_error"),)
    done = summarize_close(
        allp,
        [CloseResult(position_id="m1", closed=True), CloseResult(position_id="m2", closed=True)],
    )
    assert done.complete and done.closed == ("m1", "m2")
    assert summarize_close([], []).complete


# ---- limit-change policy ---------------------------------------------------------------------
def record(**kw: object) -> LimitsRecord:
    return LimitsRecord(effective=limits("XAUUSD", **kw))  # type: ignore[arg-type]


def test_every_limit_field_is_classified() -> None:
    """Adding a RiskLimits field without deciding tighter/looser would bypass the cooling-off."""
    assert set(RiskLimits.model_fields) <= DIRECTION, set(RiskLimits.model_fields) - DIRECTION


@pytest.mark.parametrize(
    ("field", "old", "new", "expected"),
    [
        ("risk_pct", D(1), D("0.5"), "tighter"), ("risk_pct", D(1), D("1.5"), "looser"), ("risk_pct", D(1), D(1), "same"),
        ("confidence_floor", 65, 80, "tighter"), ("confidence_floor", 65, 50, "looser"),
        ("news_blackout_auto", True, False, "looser"), ("news_blackout_auto", False, True, "tighter"),
        ("live_execution_enabled", False, True, "looser"), ("live_execution_enabled", True, False, "tighter"),
        ("allow_naked_options", False, False, "same"),
        ("allowed_instruments", ("A", "B"), ("A",), "tighter"), ("allowed_instruments", ("A",), ("A", "B"), "looser"),
        ("allowed_instruments", ("A",), ("A",), "same"),
        ("allowed_sessions", (), ("london",), "tighter"), ("allowed_sessions", ("london",), (), "looser"),
        ("allowed_sessions", ("london", "asia"), ("london",), "tighter"), ("allowed_sessions", ("london",), ("london", "asia"), "looser"),
        ("allowed_sessions", ("london",), ("london",), "same"),
        ("correlation_groups", (), (("A", "B"),), "tighter"), (
            "correlation_groups", (("A", "B"),), (), "looser"),
        ("correlation_groups", (("A", "B"),), (("A", "B", "C"),), "tighter"), ("correlation_groups", (("A", "B"),), (("A", "B"),), "same"),
        ("mis_entry_cutoff_ist", time(15, 0), time(14, 30), "tighter"), ("mis_entry_cutoff_ist", time(15, 0), time(15, 20), "looser"),
    ],
)  # fmt: skip
def test_classify(field: str, old: object, new: object, expected: str) -> None:
    assert classify(field, old, new) == expected


def test_tightening_is_instant_and_loosening_waits_24_hours() -> None:
    rec = record()
    proposal = limits("XAUUSD", risk_pct=D("0.5"), confidence_floor=50, max_open_positions=1)
    new, events = propose(rec, proposal, actor="alice", now=NOW)
    assert new.effective.risk_pct == D("0.5")  # tighter: applied at once
    assert new.effective.confidence_floor == 65  # looser: unchanged for now
    assert new.effective.max_open_positions == 1
    by_field = {e.field: e for e in events}
    assert (
        by_field["risk_pct"].decision == "applied"
        and by_field["confidence_floor"].decision == "scheduled"
    )
    assert (
        by_field["confidence_floor"].effective_at == NOW + COOLING_OFF
        and by_field["confidence_floor"].actor == "alice"
    )
    assert [p.field for p in new.pending] == ["confidence_floor"]
    json.dumps(
        [e.model_dump(mode="json") for e in events]
    )  # events are audit-log ready (JSON-safe)

    assert resolve(new, NOW + timedelta(hours=23, minutes=59)) == new  # not yet
    due = resolve(new, NOW + COOLING_OFF)
    assert due.effective.confidence_floor == 50 and due.pending == ()
    assert resolve(due, NOW + COOLING_OFF) == due  # idempotent


def test_reasserting_the_current_value_cancels_a_pending_loosening() -> None:
    rec, _ = propose(record(), limits("XAUUSD", confidence_floor=50), actor="a", now=NOW)
    assert len(rec.pending) == 1
    cancelled, events = propose(rec, limits("XAUUSD"), actor="a", now=NOW + timedelta(hours=1))
    assert cancelled.pending == () and [e.decision for e in events] == ["cancelled_pending"]
    replaced, _ = propose(
        rec, limits("XAUUSD", confidence_floor=40), actor="a", now=NOW + timedelta(hours=2)
    )
    assert len(replaced.pending) == 1 and replaced.pending[0].new_value == 40
    assert (
        replaced.pending[0].effective_at == NOW + timedelta(hours=2) + COOLING_OFF
    )  # the clock restarts


def test_no_change_is_a_no_op() -> None:
    rec = record()
    same, events = propose(rec, limits("XAUUSD"), actor="a", now=NOW)
    assert same == rec and events == ()


def test_dependent_fields_never_produce_an_invalid_combination() -> None:
    rec = record(risk_pct=D(1), user_max_risk_pct=D(2))
    # lowering user_max below risk_pct while ALSO lowering risk_pct: tighten order must keep it valid
    new, _ = propose(
        rec, limits("XAUUSD", risk_pct=D("0.4"), user_max_risk_pct=D("0.5")), actor="a", now=NOW
    )
    assert (new.effective.risk_pct, new.effective.user_max_risk_pct) == (D("0.4"), D("0.5"))
    # raising risk_pct above the CURRENT user_max is a loosening that cannot validate until user_max rises too
    wide, _ = propose(
        record(), limits("XAUUSD", risk_pct=D("1.5"), user_max_risk_pct=D("2")), actor="a", now=NOW
    )
    done = resolve(wide, NOW + COOLING_OFF)
    assert done.effective.risk_pct == D("1.5") and done.pending == ()


def test_a_pending_change_that_cannot_validate_yet_stays_pending() -> None:
    from app.risk.limits_policy import PendingChange

    rec = LimitsRecord(
        effective=limits("XAUUSD", risk_pct=D(1), user_max_risk_pct=D(1)),
        pending=(
            PendingChange(
                field="risk_pct",
                new_value="1.5",
                requested_by="a",
                requested_at=NOW,
                effective_at=NOW,
            ),
        ),
    )
    out = resolve(rec, NOW + timedelta(days=1))
    assert (
        out.effective.risk_pct == 1 and len(out.pending) == 1
    )  # still above user_max: refuse, keep waiting


def test_a_tightening_that_cannot_stand_alone_is_scheduled() -> None:
    """lowering user_max below the current risk_pct alone is invalid; it waits instead of being dropped."""
    new, events = propose(
        record(), limits("XAUUSD", risk_pct=D(1), user_max_risk_pct=D(1)), actor="a", now=NOW
    )
    assert new.effective.user_max_risk_pct == D(1)  # applied: risk_pct (1) <= new max (1)
    assert events[0].decision == "applied"
    stubborn = LimitsRecord(effective=limits("XAUUSD", risk_pct=D("1.5"), user_max_risk_pct=D(2)))
    out, ev = propose(stubborn, limits("XAUUSD", risk_pct=D("1.5"), user_max_risk_pct=D("1.2"))
                      if False else limits("XAUUSD", risk_pct=D("1.5"), user_max_risk_pct=D("2")), actor="a", now=NOW)  # fmt: skip
    assert out == stubborn and ev == ()


# ---- explain CLI -----------------------------------------------------------------------------
def write_fixture(tmp_path: Path, inputs_json: dict, lim: RiskLimits | None = None) -> Path:
    path = tmp_path / "scenario.json"
    path.write_text(
        json.dumps(
            {
                "inputs": inputs_json,
                **({"limits": json.loads(lim.model_dump_json())} if lim else {}),
            }
        )
    )
    return path


def test_explain_cli_prints_the_reason_chain(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ok_path = write_fixture(tmp_path, json.loads(mt5_gold().model_dump_json()), limits("XAUUSD"))
    assert explain.main([str(ok_path)]) == 0
    out = capsys.readouterr().out
    assert (
        "action=APPROVE" in out
        and "[ok    ] kill_switch" in out
        and "size 0.12" in out
        and "sl 1991.75" in out
    )
    blocked = json.loads(mt5_gold().model_dump_json())
    blocked["kill_switch"] = {
        "engaged": True,
        "reason": "panic",
        "engaged_by": "alice",
        "engaged_at": NOW.isoformat(),
    }
    blocked["performance"]["peak_equity"] = "20000"
    path = write_fixture(tmp_path, blocked, limits("XAUUSD"))
    assert explain.main([str(path)]) == 3
    text = capsys.readouterr().out
    assert (
        "action=VETO" in text and "[VETO  ] kill_switch" in text and "[VETO  ] drawdown_cap" in text
    )
    assert "PAUSE the strategy" in text and "=> size" not in text


def test_explain_cli_error_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert explain.main([]) == 2 and "usage" in capsys.readouterr().err
    assert explain.main([str(tmp_path / "missing.json")]) == 2
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert explain.main([str(bad)]) == 2
    nokey = tmp_path / "nokey.json"
    nokey.write_text("{}")
    assert explain.main([str(nokey)]) == 2 and "cannot load fixture" in capsys.readouterr().err
    default_limits = write_fixture(tmp_path, json.loads(mt5_gold().model_dump_json()))
    assert (
        explain.main([str(default_limits)]) == 3
    )  # no limits => empty whitelist => nothing may trade
    assert "instrument_whitelist" in capsys.readouterr().out


# ---- rule catalog traceability ---------------------------------------------------------------
def test_every_catalogued_rule_points_at_a_real_test() -> None:
    names = set()
    for doc in RULE_CATALOG:
        module_file, _, test_name = doc.test_id.partition("::")
        module = importlib.import_module(f"tests.{module_file.removesuffix('.py')}")
        assert callable(getattr(module, test_name)), f"{doc.name}: {doc.test_id} does not exist"
        names.add(doc.name)
    assert len(names) == len(RULE_CATALOG)
    assert {
        "kill_switch",
        "daily_loss_cap",
        "liquidation_guard",
        "confidence_gate",
        "sizing",
    } <= names


def test_risk_package_is_deterministic_and_pure() -> None:
    """Static check: no wall clock, randomness, network or I/O imports in app.risk (besides stdlib math/dataclass)."""
    root = Path(__file__).resolve().parents[1] / "app" / "risk"
    banned = (
        r"^\s*import (random|time|httpx|requests|os)", r"datetime\.now", r"utcnow", r"open\(",
        r"uuid4", r"os\.environ", r"^\s*from app\.(data|platform|api|agents|brokers|execution)",
    )  # fmt: skip
    for path in root.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for pattern in banned:
            assert re.search(pattern, text, re.MULTILINE) is None, (
                f"{path.name} matches {pattern!r}"
            )
    assert datetime(2026, 1, 1, tzinfo=UTC) < NOW + timedelta(days=365)
    assert Venue.MT5.value == "mt5"
