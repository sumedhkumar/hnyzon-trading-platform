"""Compliance gates (FR-M11-08, PRD sections 10 and 11).

Going live needs four things this module checks, and nothing here is advice or a legal conclusion - it is the mechanism that keeps
real-money trading off until a person has accepted the current terms and risk disclosure, declared where they trade from, and
(for the managed edition) an operator has cleared that region for that venue:

1. every required legal document accepted at its *current* version (a new version invalidates old acceptances);
2. a declared jurisdiction (an ISO country code); the detected country is only a hint and a mismatch is surfaced, not trusted;
3. the region policy for (jurisdiction, venue): shipped defaults keep India switched off until counsel clears it, and the managed
   edition blocks every region until an operator override is recorded; the self-host edition allows regions not listed as blocked;
4. nothing else - the strategy lifecycle and the executor both ask ``live_blockers`` and refuse when it returns reasons.

The text of the documents lives in ``docs/legal/`` as drafts for counsel; versions are bumped there and here together.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.db.models import ComplianceProfileRow, LegalAcceptanceRow
from app.platform.db.session import Database

DOCUMENTS: dict[str, str] = {
    "terms": "2026-10-01",
    "risk_disclosure": "2026-10-01",
    "privacy": "2026-10-01",
}
REQUIRED_FOR_LIVE: tuple[str, ...] = ("terms", "risk_disclosure")
DISCLAIMER = (
    "Hnyzon is software that runs your own configured strategies. It is not investment advice, not a recommendation to buy or "
    "sell anything, and past or simulated results do not predict future results. You can lose more than you expect."
)
_COUNTRY = re.compile(r"^[A-Z]{2}$")

_IN_REASON = (
    "India: live execution stays off until counsel clears the SEBI retail algorithmic-trading position and the broker's "
    "whitelisting requirements for this venue (PRD section 10)"
)
# (jurisdiction, venue) -> (allowed, reason). "*" matches any venue. Explicit entries beat the edition default.
DEFAULT_REGIONS: dict[tuple[str, str], tuple[bool, str]] = {("IN", "*"): (False, _IN_REASON)}


class ComplianceError(HnyzonError):
    code = "compliance_refused"
    status = 409


@dataclass(frozen=True)
class RegionPolicy:
    rules: Mapping[tuple[str, str], tuple[bool, str]] = field(
        default_factory=lambda: dict(DEFAULT_REGIONS)
    )
    default_allowed: bool = (
        False  # the managed edition: nothing is cleared until an operator says so
    )

    def decide(
        self, jurisdiction: str | None, venue: str, overrides: Mapping[str, Any]
    ) -> tuple[bool, str]:
        if jurisdiction is None:
            return False, "declare the country you trade from"
        override = overrides.get(f"live:{venue}")
        if isinstance(override, dict) and override.get("allowed") is True:
            return True, f"cleared by an operator ({override.get('reference', 'no reference')})"
        for key in ((jurisdiction, venue), (jurisdiction, "*")):
            if key in self.rules:
                allowed, reason = self.rules[key]
                return allowed, reason
        if self.default_allowed:
            return True, "this region is not restricted in the self-host edition"
        return (
            False,
            f"live trading for {venue} in {jurisdiction} has not been cleared by the operator",
        )


# A hint only: never used to grant or deny anything.
_TZ_COUNTRY = {
    "Asia/Kolkata": "IN", "Asia/Calcutta": "IN", "Europe/London": "GB", "America/New_York": "US", "America/Chicago": "US",
    "America/Los_Angeles": "US", "Europe/Berlin": "DE", "Europe/Paris": "FR", "Asia/Singapore": "SG", "Asia/Dubai": "AE",
    "Australia/Sydney": "AU",
}  # fmt: skip


def suggest_jurisdiction(headers: Mapping[str, str], timezone: str | None = None) -> str | None:
    """Best-effort country hint from a CDN country header or the browser time zone."""
    for name in ("cf-ipcountry", "x-country-code", "x-vercel-ip-country"):
        value = headers.get(name, "").strip().upper()
        if _COUNTRY.match(value):
            return value
    return _TZ_COUNTRY.get(timezone or "")


class ComplianceService:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        ids: IdGenerator,
        policy: RegionPolicy,
        *,
        required_for_live: tuple[str, ...] = REQUIRED_FOR_LIVE,
    ) -> None:
        self._db, self._clock, self._ids, self._policy = db, clock, ids, policy
        self._required = required_for_live

    # ---- reads -----------------------------------------------------------------------------------------------------
    async def _state(
        self, tenant_id: uuid.UUID
    ) -> tuple[ComplianceProfileRow | None, dict[str, LegalAcceptanceRow]]:
        async with self._db.session(tenant_id) as s:
            profile = (await s.execute(select(ComplianceProfileRow))).scalar_one_or_none()
            rows = (await s.execute(select(LegalAcceptanceRow))).scalars().all()
        latest: dict[str, LegalAcceptanceRow] = {}
        for row in rows:
            if row.version == DOCUMENTS.get(row.document):
                latest[row.document] = row
        return profile, latest

    async def live_blockers(self, tenant_id: uuid.UUID, venue: str) -> list[str]:
        profile, accepted = await self._state(tenant_id)
        reasons = [
            f"accept the current {document.replace('_', ' ')} (version {DOCUMENTS[document]})"
            for document in self._required
            if document not in accepted
        ]
        allowed, why = self._policy.decide(
            profile.jurisdiction if profile else None, venue, profile.overrides if profile else {}
        )
        if not allowed:
            reasons.append(why)
        return reasons

    async def status(
        self,
        tenant_id: uuid.UUID,
        *,
        detected: str | None = None,
        venues: tuple[str, ...] = ("mt5", "dhan", "bybit"),
    ) -> dict[str, Any]:
        profile, accepted = await self._state(tenant_id)
        jurisdiction = profile.jurisdiction if profile else None
        documents = [
            {"document": name, "version": version, "accepted": name in accepted, "accepted_at": accepted[name].accepted_at.isoformat() if name in accepted else None,
             "required_for_live": name in self._required}
            for name, version in DOCUMENTS.items()
        ]  # fmt: skip
        live = []
        for venue in venues:
            reasons = await self.live_blockers(tenant_id, venue)
            live.append({"venue": venue, "allowed": not reasons, "reasons": reasons})
        return {
            "jurisdiction": jurisdiction,
            "detected_jurisdiction": detected,
            "jurisdiction_mismatch": bool(jurisdiction and detected and jurisdiction != detected),
            "documents": documents,
            "live": live,
            "disclaimer": DISCLAIMER,
        }

    # ---- writes ----------------------------------------------------------------------------------------------------
    async def accept(
        self, tenant_id: uuid.UUID, user_id: uuid.UUID, document: str, version: str, *, actor: str
    ) -> None:
        if document not in DOCUMENTS:
            raise ComplianceError(f"unknown document '{document}'")
        if version != DOCUMENTS[document]:
            raise ComplianceError(
                f"{document} is at version {DOCUMENTS[document]}; read the current version before accepting"
            )
        now: datetime = self._clock.now()
        async with self._db.session(tenant_id) as s:
            have = (
                await s.execute(
                    select(LegalAcceptanceRow.id).where(
                        LegalAcceptanceRow.user_id == user_id,
                        LegalAcceptanceRow.document == document,
                        LegalAcceptanceRow.version == version,
                    )
                )
            ).scalar_one_or_none()
            if have is not None:
                return
            profile = (await s.execute(select(ComplianceProfileRow))).scalar_one_or_none()
            s.add(LegalAcceptanceRow(id=self._ids.new_id(), tenant_id=tenant_id, user_id=user_id, document=document, version=version, accepted_at=now,
                                     jurisdiction=profile.jurisdiction if profile else None))  # fmt: skip
        await audit.append(
            self._db,
            tenant_id,
            self._clock,
            self._ids,
            actor=actor,
            action="compliance.accepted",
            target=document,
            after={"version": version},
        )

    async def declare_jurisdiction(self, tenant_id: uuid.UUID, code: str, *, actor: str) -> None:
        code = code.strip().upper()
        if not _COUNTRY.match(code):
            raise ComplianceError(
                "the jurisdiction must be a two-letter country code such as IN, GB or US"
            )
        before: str | None = None
        async with self._db.session(tenant_id) as s:
            row = (await s.execute(select(ComplianceProfileRow))).scalar_one_or_none()
            if row is None:
                s.add(
                    ComplianceProfileRow(
                        id=self._ids.new_id(),
                        tenant_id=tenant_id,
                        jurisdiction=code,
                        declared_by=actor,
                        declared_at=self._clock.now(),
                        overrides={},
                    )
                )
            else:
                before, row.jurisdiction, row.declared_by, row.declared_at = (
                    row.jurisdiction,
                    code,
                    actor,
                    self._clock.now(),
                )
        await audit.append(
            self._db,
            tenant_id,
            self._clock,
            self._ids,
            actor=actor,
            action="compliance.jurisdiction",
            target=code,
            before={"jurisdiction": before},
            after={"jurisdiction": code},
        )

    async def set_override(
        self, tenant_id: uuid.UUID, venue: str, allowed: bool, reference: str, *, actor: str
    ) -> None:
        """An operator's clearance (or its withdrawal) for one venue. Needs a written reference such as a counsel memo."""
        if allowed and len(reference.strip()) < 5:
            raise ComplianceError(
                "record where the clearance comes from (a counsel memo, a broker confirmation)"
            )
        async with self._db.session(tenant_id) as s:
            row = (await s.execute(select(ComplianceProfileRow))).scalar_one_or_none()
            if row is None:
                raise ComplianceError("the tenant has not declared a jurisdiction yet")
            overrides = dict(row.overrides or {})
            if allowed:
                overrides[f"live:{venue}"] = {
                    "allowed": True,
                    "reference": reference.strip(),
                    "by": actor,
                    "at": self._clock.now().isoformat(),
                }
            else:
                overrides.pop(f"live:{venue}", None)
            row.overrides = overrides
        await audit.append(
            self._db,
            tenant_id,
            self._clock,
            self._ids,
            actor=actor,
            action="compliance.override",
            target=f"live:{venue}",
            after={"allowed": allowed, "reference": reference.strip()},
        )


_FLAG = re.compile(r"^([A-Z]{2})_LIVE_([A-Z0-9_]+)$")


def region_policy(region_flags: Mapping[str, bool], *, self_host: bool) -> RegionPolicy:
    """Shipped defaults plus the operator's ``HNYZON_REGION_FLAGS`` (e.g. ``{"IN_LIVE_DHAN": true}`` once counsel has cleared it)."""
    rules = dict(DEFAULT_REGIONS)
    for name, allowed in region_flags.items():
        match = _FLAG.match(name.upper())
        if match is None:
            raise ComplianceError(f"region flag '{name}' must look like IN_LIVE_DHAN")
        region, venue = match.group(1), match.group(2).lower()
        rules[(region, venue)] = (
            bool(allowed),
            "allowed by the operator's region flag"
            if allowed
            else "switched off by the operator's region flag",
        )
    return RegionPolicy(rules, default_allowed=self_host)


def legal_text(legal_dir: Path | None, document: str) -> str:
    """The text of a legal document as shown to the person accepting it."""
    if document not in DOCUMENTS:
        raise ComplianceError(f"unknown document '{document}'")
    folder = legal_dir or Path(__file__).resolve().parents[3] / "docs" / "legal"
    path = folder / f"{document.replace('_', '-')}.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        raise ComplianceError(
            f"the text of '{document}' is not installed (looked in {folder})"
        ) from None
