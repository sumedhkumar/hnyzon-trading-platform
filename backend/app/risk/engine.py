"""The deterministic risk engine (FR-M6-01..15). No LLM, no I/O, no clock, no randomness.

``assess(inputs, limits)`` -> ``RiskDecision``. Identical inputs always give identical outputs.

Flow:
  A. presence check (FR-M6-10): any missing/unreadable input -> veto naming each one
  B. every veto rule is evaluated (the reason chain is COMPLETE, not first-failure-only)
  C. if nothing vetoed: levels (ATR + advisory), sizing (round down), clamps (margin, leverage), liquidation
     guard, reductions (non-compounding), confidence gate
The runtime-reachable ``requires_manual_confirm`` is True unless automatic mode is explicitly cleared.
"""

from __future__ import annotations

from decimal import Decimal

from app.core.enums import MarketType, RiskAction
from app.core.models import RiskDecision, RiskReason
from app.risk import rules
from app.risk.inputs import RiskInputs
from app.risk.levels import compute_levels
from app.risk.limits import RiskLimits
from app.risk.profiles import profile_spec
from app.risk.rules import Ctx, note, ok, reduce, veto
from app.risk.sizing import floor_to, loss_per_unit, quantize_size, raw_size

RULESET_VERSION = "2026.10.1"
D = Decimal
HUNDRED = D(100)


def _decision_veto(
    reasons: list[RiskReason], inputs: RiskInputs, version: str, *, pause: bool = False
) -> RiskDecision:
    return RiskDecision(
        action=RiskAction.VETO,
        size=D(0),
        reasons=tuple(reasons),
        ruleset_version=version,
        requires_manual_confirm=True,
        calibration_status=inputs.calibration,
        pause_strategy=pause,
    )


def _ctx(i: RiskInputs, lim: RiskLimits) -> Ctx:
    # presence guaranteed by rules.missing_inputs(); asserts narrow the Optional types for mypy only
    assert i.account is not None and i.positions is not None and i.spec is not None
    assert i.snapshot is not None and i.data_quality is not None and i.events is not None
    assert i.performance is not None and i.kill_switch is not None
    return Ctx(
        i,
        lim,
        i.account,
        i.positions,
        i.spec,
        i.snapshot,
        i.data_quality,
        i.events,
        i.performance,
        i.kill_switch,
    )


def assess(
    inputs: RiskInputs, limits: RiskLimits, ruleset_version: str = RULESET_VERSION
) -> RiskDecision:
    # ---- A. fail closed on missing inputs --------------------------------------------------------
    missing = rules.missing_inputs(inputs)
    if missing:
        return _decision_veto(
            [veto("inputs", f"missing input: {name}") for name in missing], inputs, ruleset_version
        )
    c = _ctx(inputs, limits)

    # ---- B. veto rules (all evaluated, in a fixed order) -----------------------------------------
    reasons: list[RiskReason] = [fn(c) for fn in rules.VETO_RULES]
    if any(r.outcome == "veto" for r in reasons):
        pause = any(r.rule == "drawdown_cap" and r.outcome == "veto" for r in reasons)
        return _decision_veto(reasons, inputs, ruleset_version, pause=pause)

    # ---- C. levels, sizing, clamps, reductions ---------------------------------------------------
    profile = profile_spec(inputs.profile)
    atr = c.snap.indicator("atr14")
    assert atr is not None
    entry, spec = c.entry, c.spec
    levels = compute_levels(
        c.side, entry, atr, spec.tick_size, profile,
        advisory_stop=inputs.signal.advisory_stop, advisory_target=inputs.signal.advisory_target,
    )  # fmt: skip
    reasons.append(
        ok("levels", f"entry {entry} sl {levels.sl} tp {levels.tp} rr {levels.reward_risk:.2f}"
           + (f" [{'; '.join(levels.notes)}]" if levels.notes else ""))
    )  # fmt: skip

    spread = c.snap.spread or D(0)
    if not rules.stop_window(levels.stop_distance, spread, limits.min_stop_spread_multiple):
        reasons.append(
            veto(
                "stop_vs_spread",
                f"stop {levels.stop_distance} < {limits.min_stop_spread_multiple} x spread {spread}",
            )
        )
        return _decision_veto(reasons, inputs, ruleset_version)
    reasons.append(ok("stop_vs_spread", f"stop {levels.stop_distance} vs spread {spread}"))

    risk_pct = limits.effective_risk_pct()
    risk_amount = c.equity * risk_pct / HUNDRED
    per_unit = loss_per_unit(levels.stop_distance, spec)
    base = quantize_size(raw_size(risk_amount, per_unit), spec)
    if base == 0:
        reasons.append(
            veto("size_below_minimum", f"risk {risk_amount:.2f} cannot fund the minimum size {spec.min_qty} "
                 f"(loss per unit {per_unit:.4f})")
        )  # fmt: skip
        return _decision_veto(reasons, inputs, ruleset_version)
    reasons.append(
        ok("sizing", f"risk {risk_pct}% = {risk_amount:.2f}; loss/unit {per_unit:.4f}; size {base}")
    )
    size = base

    # leverage cap (crypto perps) -----------------------------------------------------------------
    if spec.market_type is MarketType.CRYPTO_PERP:
        max_lev = (
            min(limits.max_leverage, spec.max_leverage)
            if spec.max_leverage
            else limits.max_leverage
        )
        notional_per_unit = entry * spec.contract_multiplier
        allowed = floor_to(c.equity * max_lev / notional_per_unit, spec.lot_step)
        if size > allowed:
            capped = quantize_size(allowed, spec)
            if capped == 0:
                reasons.append(
                    veto("leverage", f"even the minimum size exceeds {max_lev}x leverage")
                )
                return _decision_veto(reasons, inputs, ruleset_version)
            reasons.append(
                reduce("leverage", f"size {size} -> {capped} to stay within {max_lev}x leverage")
            )
            size = capped
        else:
            reasons.append(ok("leverage", f"within {max_lev}x"))
        liq_dist = entry * (D(1) / limits.account_leverage - limits.maintenance_margin_rate)
        allowed_stop = liq_dist * (HUNDRED - limits.liquidation_buffer_pct) / HUNDRED
        if liq_dist <= 0 or levels.stop_distance > allowed_stop:
            reasons.append(
                veto("liquidation_guard", f"stop distance {levels.stop_distance} exceeds the safe distance "
                     f"{max(allowed_stop, D(0)):.4f} at {limits.account_leverage}x (liquidation {max(liq_dist, D(0)):.4f} away)")
            )  # fmt: skip
            return _decision_veto(reasons, inputs, ruleset_version)
        reasons.append(
            ok(
                "liquidation_guard",
                f"stop within {allowed_stop:.4f} of entry; liquidation {liq_dist:.4f} away",
            )
        )

    # margin (venues that publish margin per unit) --------------------------------------------------
    if spec.margin_per_unit is not None:
        free = c.account.free_margin
        if free is None:
            reasons.append(veto("margin", "missing input: account.free_margin"))
            return _decision_veto(reasons, inputs, ruleset_version)
        required = size * spec.margin_per_unit
        if required > free:
            affordable = quantize_size(floor_to(free / spec.margin_per_unit, spec.lot_step), spec)
            if affordable == 0:
                reasons.append(
                    veto("margin", f"free margin {free:.2f} cannot fund the minimum size")
                )
                return _decision_veto(reasons, inputs, ruleset_version)
            reasons.append(
                reduce(
                    "margin",
                    f"size {size} -> {affordable}: free margin {free:.2f} < required {required:.2f}",
                )
            )
            size = affordable
        else:
            reasons.append(ok("margin", f"required {required:.2f} <= free {free:.2f}"))

    # reductions: ONE cut however many triggers fire (non-compounding, FR-M6-07) --------------------
    triggers = rules.reduction_triggers(c)
    if triggers:
        reasons.extend(triggers)
        cut = quantize_size(size * limits.reduce_factor, spec)
        if cut == 0:
            reasons.append(
                veto(
                    "size_below_minimum",
                    f"reduced size {size * limits.reduce_factor} is below the minimum {spec.min_qty}",
                )
            )
            return _decision_veto(reasons, inputs, ruleset_version)
        size = cut

    final_risk = size * per_unit
    # an engaged kill switch already vetoed above, so reaching here means automatic mode is genuinely allowed
    manual_confirm, gate_reason = _confidence_gate(c, inputs.mode)
    reasons.append(gate_reason)
    if levels.notes:
        reasons.append(note("levels_notes", "; ".join(levels.notes)))
    action = RiskAction.APPROVE if size == base else RiskAction.REDUCE
    return RiskDecision(
        action=action,
        size=size,
        sl=levels.sl,
        tp=levels.tp,
        size_factor=size / base,
        reasons=tuple(reasons),
        ruleset_version=ruleset_version,
        requires_manual_confirm=manual_confirm,
        calibration_status=inputs.calibration,
        entry_price=entry,
        risk_amount=final_risk,
        risk_pct_used=final_risk / c.equity * HUNDRED,
    )


def _confidence_gate(c: Ctx, mode: str) -> tuple[bool, RiskReason]:
    """FR-M6-09. Returns (requires_manual_confirm, reason)."""
    sig, lim = c.i.signal, c.lim
    if mode != "auto":
        return True, ok("confidence_gate", "manual mode: a human confirms every order")
    if sig.source == "rules":
        if lim.allow_auto_rules_only:
            return False, ok("confidence_gate", "rules-only signal, auto allowed by limits")
        return True, note(
            "confidence_gate", "rules-only auto trading not enabled: manual confirmation"
        )
    confidence = sig.confidence if sig.confidence is not None else -1
    if confidence < lim.confidence_floor:
        return True, note(
            "confidence_gate",
            f"confidence {sig.confidence} < floor {lim.confidence_floor}: manual confirmation",
        )
    if c.i.calibration.value != "calibrated":
        return True, note("confidence_gate", "strategy is not calibrated yet: manual confirmation")
    return False, ok(
        "confidence_gate",
        f"confidence {confidence} >= {lim.confidence_floor} and calibrated: auto allowed",
    )
