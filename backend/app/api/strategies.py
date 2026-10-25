"""Strategies, skills, rules and promotion (FR-M10-04, FR-M4-03, FR-M9-07).

Strategy ``state`` is never written here: it only moves through ``StrategyLifecycle.transition`` (promotion rules in code).
``execution_mode: auto`` is never accepted through the generic config route either - it has its own endpoint with a checklist.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy import func, select

from app.api.common import Body, actor_dep, clean, money, not_found, stack_dep, stamp
from app.api.deps import tenant_id_dep
from app.api.security import require
from app.backtest.promotion import PromotionRefused
from app.composition import Stack
from app.core.enums import StrategyState, TradeProfile, TriggerMode
from app.core.errors import ConfigError, UnknownInstrumentError
from app.core.strategy_config import StrategyConfig
from app.data.providers.base import supported_timeframes
from app.platform import audit
from app.platform.auth import Permission
from app.platform.db.models import DecisionRow, Strategy
from app.rules.builder import BuilderError, RuleSpec, build_rule
from app.rules.repository import RuleError
from app.rules.sandbox import validate_source
from app.skills.lint import lint
from app.skills.proposals import ProposalError
from app.skills.repository import SkillConflictError, SkillNotFoundError
from app.skills.retrieval import select_sections
from app.skills.security import SkillRejectedError, load_skill

router = APIRouter(prefix="/api/v1", tags=["strategies"])
AUTO_CONFIRMATION = "AUTO"


async def _strategy(stack: Stack, tenant: uuid.UUID, strategy_id: uuid.UUID) -> Strategy:
    async with stack.db.session(tenant) as s:
        row = (
            await s.execute(select(Strategy).where(Strategy.id == strategy_id))
        ).scalar_one_or_none()
    if row is None:
        raise not_found("strategy")
    return row


async def strategy_json(
    stack: Stack, tenant: uuid.UUID, row: Strategy, *, detail: bool = False
) -> dict[str, Any]:
    calibration = await stack.calibration.latest(tenant, row.id)
    bound = await stack.skills.bound_skills(tenant, row.id)
    async with stack.db.session(tenant) as s:
        decisions = (
            await s.execute(
                select(func.count())
                .select_from(DecisionRow)
                .where(DecisionRow.strategy_id == row.id)
            )
        ).scalar_one()
    out: dict[str, Any] = {
        "id": str(row.id), "name": row.name, "instrument": row.instrument, "timeframe": row.timeframe, "trigger_mode": row.trigger_mode, "profile": row.profile, "state": row.state,
        "execution_mode": (row.config or {}).get("execution_mode", "manual"), "broker_key": (row.config or {}).get("broker_key"), "rule": (row.config or {}).get("rule"),
        "skills": [{"slug": b.ref.slug, "version": b.ref.version, "name": b.doc.name} for b in bound], "decisions": decisions,
        "calibration": {"status": calibration.status if calibration else "not_calibrated", "ece": money(calibration.ece) if calibration else None, "samples": calibration.samples if calibration else 0},
        "created_at": stamp(row.created_at),
    }  # fmt: skip
    if detail:
        out["config"] = clean(row.config or {})
        out["promotion"] = (await stack.lifecycle.evaluate(tenant, row.id)).as_dict()
        out["policy"] = {
            "min_paper_trades": stack.lifecycle.policy.min_paper_trades,
            "min_paper_days": stack.lifecycle.policy.min_paper_days,
            "max_drawdown_r": str(stack.lifecycle.policy.max_drawdown_r),
        }
        out["auto_checklist"] = await auto_checklist(stack, tenant, row)
    return out


async def auto_checklist(stack: Stack, tenant: uuid.UUID, row: Strategy) -> list[dict[str, Any]]:
    """What must be true before a strategy may act without asking (FR-M10-04)."""
    qualification = await stack.lifecycle.evaluate(tenant, row.id)
    items = [{"id": c.name, "label": {"paper_trades": "Enough paper trades", "paper_days": "Enough days of paper trading", "drawdown": "Drawdown within the limit", "expectancy": "Positive expectancy", "calibration": "AI confidence is calibrated"}.get(c.name, c.name), "ok": c.ok, "detail": c.detail, "required": row.state == StrategyState.LIVE.value} for c in qualification.criteria]  # fmt: skip
    ks = await stack.kill_switch.get(tenant)
    items.append(
        {
            "id": "limits_reviewed",
            "label": "You reviewed the risk limits",
            "ok": None,
            "detail": "Confirm this when you enable auto mode",
            "required": True,
        }
    )
    items.append(
        {
            "id": "kill_switch",
            "label": "Kill switch is not engaged",
            "ok": not ks.engaged,
            "detail": "engaged" if ks.engaged else "available",
            "required": True,
        }
    )
    items.append(
        {
            "id": "broker",
            "label": "A broker is linked",
            "ok": bool((row.config or {}).get("broker_key")),
            "detail": str((row.config or {}).get("broker_key") or "none"),
            "required": True,
        }
    )
    items.append(
        {
            "id": "mfa",
            "label": "Multi-factor authentication",
            "ok": None,
            "detail": "Not enabled in the self-hosted edition (required before live trading in the SaaS edition)",
            "required": False,
        }
    )
    return items


@router.get("/strategies")
async def list_strategies(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        rows = list((await s.execute(select(Strategy).order_by(Strategy.created_at))).scalars())
    return {"items": [await strategy_json(stack, tenant, r) for r in rows]}


class StrategyCreate(Body):
    name: str = Field(min_length=3, max_length=80)
    instrument: str = Field(min_length=2, max_length=64)
    timeframe: str = Field(min_length=2, max_length=4)
    trigger_mode: TriggerMode = TriggerMode.AI_FILTER
    profile: TradeProfile = TradeProfile.INTRADAY
    broker_key: str | None = "paper"
    config: dict[str, Any] = Field(default_factory=dict)


@router.post("/strategies", status_code=201)
async def create_strategy(
    body: StrategyCreate,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    await stack.quotas.check_strategy(tenant)
    try:
        canonical = stack.master.normalize(body.instrument)
    except UnknownInstrumentError as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    if body.timeframe.upper() not in supported_timeframes():
        raise HTTPException(
            status_code=422, detail=f"timeframe must be one of {list(supported_timeframes())}"
        )
    config = {**body.config}
    if body.broker_key:
        config.setdefault("broker_key", body.broker_key)
    _check_config(config)
    async with stack.db.session(tenant) as s:
        taken = (
            await s.execute(select(Strategy.id).where(Strategy.name == body.name))
        ).scalar_one_or_none()
        if taken is not None:
            raise HTTPException(status_code=409, detail="a strategy with this name already exists")
        row = Strategy(id=stack.ids.new_id(), tenant_id=tenant, name=body.name, instrument=canonical, timeframe=body.timeframe.upper(), trigger_mode=body.trigger_mode.value,
                       profile=body.profile.value, state=StrategyState.DRAFT.value, config=config, created_at=stack.clock.now())  # fmt: skip
        s.add(row)
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="strategy.create",
        target=str(row.id),
        after={"name": body.name, "instrument": canonical},
    )
    return await strategy_json(stack, tenant, row, detail=True)


def _check_config(config: dict[str, Any]) -> StrategyConfig:
    try:
        parsed = StrategyConfig.parse(config)
    except ConfigError as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    return parsed


@router.get("/strategies/{strategy_id}")
async def strategy_detail(
    strategy_id: uuid.UUID,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    return await strategy_json(
        stack, tenant, await _strategy(stack, tenant, strategy_id), detail=True
    )


class StrategyPatch(Body):
    name: str | None = Field(default=None, min_length=3, max_length=80)
    trigger_mode: TriggerMode | None = None
    profile: TradeProfile | None = None
    config: dict[str, Any] | None = None


@router.patch("/strategies/{strategy_id}")
async def patch_strategy(
    strategy_id: uuid.UUID,
    body: StrategyPatch,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    row = await _strategy(stack, tenant, strategy_id)
    changes: dict[str, Any] = {}
    async with stack.db.session(tenant) as s:
        live = (await s.execute(select(Strategy).where(Strategy.id == strategy_id))).scalar_one()
        if body.name is not None:
            live.name = body.name
            changes["name"] = body.name
        if body.trigger_mode is not None:
            live.trigger_mode = body.trigger_mode.value
            changes["trigger_mode"] = body.trigger_mode.value
        if body.profile is not None:
            live.profile = body.profile.value
            changes["profile"] = body.profile.value
        if body.config is not None:
            if (
                body.config.get("execution_mode", "manual") == "auto"
                and (row.config or {}).get("execution_mode") != "auto"
            ):
                raise HTTPException(
                    status_code=422,
                    detail="auto mode is enabled through POST /strategies/{id}/auto-mode, which checks the safety checklist",
                )
            _check_config(body.config)
            live.config = {**body.config}
            changes["config"] = "updated"
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="strategy.update",
        target=str(strategy_id),
        before={"state": row.state},
        after=clean(changes),
    )
    return await strategy_json(
        stack, tenant, await _strategy(stack, tenant, strategy_id), detail=True
    )


class StateBody(Body):
    to: StrategyState
    acknowledge_real_money: bool = False


@router.post("/strategies/{strategy_id}/state")
async def change_state(
    strategy_id: uuid.UUID,
    body: StateBody,
    request: Request,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    await _strategy(stack, tenant, strategy_id)
    if body.to is StrategyState.LIVE:
        require(
            request, Permission.PROMOTE_LIVE
        )  # real money: owner role and a session that completed MFA
    try:
        await stack.lifecycle.transition(
            tenant,
            strategy_id,
            body.to,
            actor=actor,
            acknowledge_real_money=body.acknowledge_real_money,
        )
    except PromotionRefused as exc:
        raise HTTPException(
            status_code=409, detail={"message": exc.message, "unmet": list(exc.unmet)}
        ) from None
    stack.hub.publish(tenant, "decision", {"strategy": str(strategy_id), "state": body.to.value})
    return await strategy_json(
        stack, tenant, await _strategy(stack, tenant, strategy_id), detail=True
    )


class AutoBody(Body):
    enabled: bool
    limits_reviewed: bool = False
    confirm: str = Field(default="", max_length=10)


@router.post("/strategies/{strategy_id}/auto-mode")
async def auto_mode(
    strategy_id: uuid.UUID,
    body: AutoBody,
    request: Request,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    row = await _strategy(stack, tenant, strategy_id)
    if body.enabled and row.state == StrategyState.LIVE.value:
        require(request, Permission.PROMOTE_LIVE)  # unattended orders with real money
    if body.enabled:
        problems: list[str] = []
        if body.confirm != AUTO_CONFIRMATION:
            problems.append(f"type {AUTO_CONFIRMATION} to confirm")
        if not body.limits_reviewed:
            problems.append("confirm that you reviewed the risk limits")
        for item in await auto_checklist(stack, tenant, row):
            if item["required"] and item["ok"] is False:
                problems.append(f"{item['label']}: {item['detail']}")
        if row.state not in (StrategyState.PAPER.value, StrategyState.LIVE.value):
            problems.append(f"the strategy is {row.state}; move it to paper first")
        if problems:
            raise HTTPException(
                status_code=409,
                detail={"message": "auto mode is not allowed yet", "unmet": problems},
            )
    async with stack.db.session(tenant) as s:
        live = (await s.execute(select(Strategy).where(Strategy.id == strategy_id))).scalar_one()
        live.config = {
            **(live.config or {}),
            "execution_mode": "auto" if body.enabled else "manual",
        }
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="strategy.auto_mode",
        target=str(strategy_id),
        after={"enabled": body.enabled},
    )
    stack.hub.publish(tenant, "decision", {"strategy": str(strategy_id), "auto": body.enabled})
    return await strategy_json(
        stack, tenant, await _strategy(stack, tenant, strategy_id), detail=True
    )


class BindBody(Body):
    slug: str = Field(min_length=2, max_length=64)
    version: str | None = None
    pinned: bool = False


@router.post("/strategies/{strategy_id}/skills")
async def bind_skill(
    strategy_id: uuid.UUID,
    body: BindBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    await _strategy(stack, tenant, strategy_id)
    try:
        ref = await stack.skills.bind(
            tenant, strategy_id, body.slug, version=body.version, pinned=body.pinned
        )
    except (SkillNotFoundError, SkillConflictError) as exc:
        raise HTTPException(status_code=404, detail=exc.message) from None
    return {"slug": ref.slug, "version": ref.version}


@router.delete("/strategies/{strategy_id}/skills/{slug}")
async def unbind_skill(
    strategy_id: uuid.UUID,
    slug: str,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, str]:
    await _strategy(stack, tenant, strategy_id)
    try:
        await stack.skills.unbind(tenant, strategy_id, slug)
    except SkillNotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.message) from None
    return {"status": "unbound"}


# ---- skills (FR-M4-03) ------------------------------------------------------------------------------------------------------------
def lint_json(text: str) -> dict[str, Any]:
    try:
        doc = load_skill(text)
    except SkillRejectedError as exc:
        return {
            "ok": False,
            "issues": [{"severity": "error", "code": "rejected", "message": exc.message}],
            "id": None,
            "version": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "issues": [
                {
                    "severity": "error",
                    "code": "invalid",
                    "message": str(getattr(exc, "message", exc))[:300],
                }
            ],
            "id": None,
            "version": None,
        }
    issues = lint(doc)
    return {
        "ok": not any(i.severity == "error" for i in issues),
        "issues": [{"severity": i.severity, "code": i.code, "message": i.message} for i in issues],
        "id": doc.id,
        "version": doc.version,
        "name": doc.name,
    }


@router.get("/skills")
async def list_skills(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    return {
        "items": [
            {"slug": slug, "name": name, "active_version": version}
            for slug, name, version in await stack.skills.list_skills(tenant)
        ]
    }


class LintBody(Body):
    text: str = Field(min_length=10, max_length=60_000)


@router.post("/skills/lint")
async def lint_skill(body: LintBody) -> dict[str, Any]:
    """Lint + security-scan a draft without saving it (the editor calls this as you type)."""
    return lint_json(body.text)


@router.post("/skills/seed-library")
async def seed_library(
    body: Body, stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    created = await stack.skills.seed_library(tenant)
    return {"created": [str(c) for c in created]}


@router.get("/skills/proposals")
async def pending_proposals(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    return {
        "items": [
            {
                "id": str(p.id),
                "slug": p.slug,
                "base_version": p.base_version,
                "summary": p.summary,
                "diff": p.diff,
                "evidence_trade_ids": list(p.evidence_trade_ids),
                "proposed_by": p.proposed_by,
                "status": p.status,
            }
            for p in await stack.proposals.pending(tenant)
        ]
    }


class DecideBody(Body):
    reason: str = Field(default="", max_length=300)


@router.post("/skills/proposals/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: uuid.UUID,
    body: DecideBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    try:
        created = await stack.proposals.approve(tenant, proposal_id, approver=actor)
    except (ProposalError, SkillConflictError, SkillNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=exc.message) from None
    return {"slug": created.ref.slug, "version": created.ref.version}


@router.post("/skills/proposals/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: uuid.UUID,
    body: DecideBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, str]:
    try:
        await stack.proposals.reject(tenant, proposal_id, actor=actor, reason=body.reason)
    except (ProposalError, SkillNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=exc.message) from None
    return {"status": "rejected"}


@router.get("/skills/{slug}")
async def skill_detail(
    slug: str,
    version: str | None = None,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    try:
        skill = await stack.skills.get(tenant, slug, version)
        history = await stack.skills.history(tenant, slug)
    except SkillNotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.message) from None
    return {
        "slug": slug, "version": skill.ref.version, "name": skill.doc.name, "text": skill.doc.content, "hash": skill.ref.content_hash, "agents": list(skill.doc.agents), "sections": list(skill.doc.sections),
        "lint": lint_json(skill.doc.content),
        "history": [{"version": h.version, "hash": h.content_hash[:12], "author": h.author, "created_at": stamp(h.created_at), "active": h.active} for h in history],
    }  # fmt: skip


class SkillText(Body):
    text: str = Field(min_length=10, max_length=60_000)
    activate: bool = True


@router.post("/skills", status_code=201)
async def create_skill(
    body: SkillText,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    try:
        created = await stack.skills.create(tenant, body.text, author=actor)
    except (SkillRejectedError, SkillConflictError) as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    return {"slug": created.ref.slug, "version": created.ref.version}


@router.post("/skills/{slug}/versions", status_code=201)
async def add_skill_version(
    slug: str,
    body: SkillText,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    try:
        created = await stack.skills.add_version(
            tenant, body.text, author=actor, activate=body.activate
        )
    except (SkillRejectedError, SkillConflictError, SkillNotFoundError) as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    if created.ref.slug != slug:
        raise HTTPException(
            status_code=422, detail=f"the text is for skill '{created.ref.slug}', not '{slug}'"
        )
    return {"slug": created.ref.slug, "version": created.ref.version}


class ActivateBody(Body):
    version: str | None = None  # omitted => roll back one version


@router.post("/skills/{slug}/rollback")
async def rollback_skill(
    slug: str,
    body: ActivateBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    try:
        skill = await (
            stack.skills.set_active(tenant, slug, body.version, actor=actor)
            if body.version
            else stack.skills.rollback(tenant, slug, actor=actor)
        )
    except (SkillConflictError, SkillNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=exc.message) from None
    return {"slug": slug, "active_version": skill.ref.version}


class SkillTest(Body):
    decision_id: uuid.UUID
    text: str | None = Field(
        default=None, max_length=60_000
    )  # a draft; omitted => the stored active version


@router.post("/skills/{slug}/test")
async def test_skill_on_past_signal(
    slug: str,
    body: SkillTest,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    """Show exactly which sections of this skill each agent would have received for a past signal (no model is called, nothing is saved)."""
    from app.skills.repository import ResolvedSkill, SkillRef

    async with stack.db.session(tenant) as s:
        decision = (
            await s.execute(select(DecisionRow).where(DecisionRow.id == body.decision_id))
        ).scalar_one_or_none()
        from app.platform.db.models import TriggerEventRow

        trigger = (
            (
                await s.execute(
                    select(TriggerEventRow).where(TriggerEventRow.id == decision.trigger_id)
                )
            ).scalar_one_or_none()
            if decision
            else None
        )
    if decision is None or trigger is None:
        raise not_found("decision")
    try:
        if body.text is not None:
            doc = load_skill(body.text)
            skill = ResolvedSkill(SkillRef(doc.id, doc.version, doc.content_hash), doc)
        else:
            skill = await stack.skills.get(tenant, slug)
    except SkillRejectedError as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    except SkillNotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.message) from None
    market = stack.master.meta(stack.master.normalize(trigger.instrument)).market_type.value
    per_agent = {}
    for agent in ("technical", "sentiment", "chart", "macro", "judge"):
        ctx = select_sections([skill], agent=agent, market_type=market, timeframe=trigger.timeframe)
        per_agent[agent] = {
            "applies": not ctx.empty,
            "sections": [h for _, h in ctx.sections],
            "characters": len(ctx.text),
        }
    used = [f"{v.get('slug')}@{v.get('version')}" for v in (decision.skill_versions or [])]
    return {"decision_id": str(decision.id), "instrument": trigger.instrument, "timeframe": trigger.timeframe, "market_type": market, "skill": f"{skill.ref.slug}@{skill.ref.version}", "used_in_that_decision": used, "per_agent": per_agent, "lint": lint_json(skill.doc.content)}  # fmt: skip


# ---- rules (FR-M5-03/07) ------------------------------------------------------------------------------------------------------------
@router.get("/rules")
async def list_rules(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    return {
        "items": [
            {
                "slug": r.slug,
                "version": r.version,
                "author": r.author,
                "created_at": stamp(r.created_at),
            }
            for r in await stack.rules.list_latest(tenant)
        ]
    }


class RuleSource(Body):
    slug: str = Field(min_length=2, max_length=64)
    source: str = Field(min_length=10, max_length=20_000)


@router.post("/rules/check")
async def check_rule(body: LintBody) -> dict[str, Any]:
    problems = validate_source(body.text)
    return {"ok": not problems, "problems": problems}


@router.post("/rules", status_code=201)
async def add_rule(
    body: RuleSource,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    try:
        stored = await stack.rules.add(tenant, body.slug, body.source, author=actor)
    except RuleError as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    return {"slug": stored.slug, "version": stored.version}


@router.post("/rules/build")
async def build_rule_from_spec(spec: RuleSpec) -> dict[str, str]:
    """The no-code builder: a validated spec becomes rule source (nothing is saved until you add it)."""
    try:
        return {"source": build_rule(spec)}
    except BuilderError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


class RuleTest(Body):
    strategy_id: uuid.UUID
    source: str = Field(min_length=10, max_length=20_000)


@router.post("/rules/test")
async def test_rule(
    body: RuleTest, stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    """Run a rule once against the strategy's current verified snapshot, in the sandbox. Signals nothing, trades nothing."""
    from app.data.errors import DataError
    from app.rules.isolation import build_sandbox

    strategy = await _strategy(stack, tenant, body.strategy_id)
    cfg = StrategyConfig.parse(strategy.config)
    try:
        snapshot = await stack.snapshot_builder(cfg.data_venue).build(
            strategy.instrument, strategy.timeframe
        )
    except DataError as exc:
        raise HTTPException(
            status_code=409, detail=f"no usable market data: {exc.message}"
        ) from None
    result = await build_sandbox(stack.settings).run(body.source, snapshot)
    return {
        "ok": result.ok,
        "error": result.error,
        "signal": None
        if result.signal is None
        else {"direction": result.signal.direction, "reason": result.signal.reason},
        "duration_ms": result.duration_ms,
        "timed_out": result.timed_out,
    }


_ = Literal
