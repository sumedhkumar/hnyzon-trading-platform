"""The single answer to "may this tenant trade real money on this venue?" (FR-M11-06/08): compliance gates plus the plan."""

from __future__ import annotations

import uuid

from app.platform.compliance import ComplianceService
from app.platform.quotas import QuotaService


class PlatformLiveGate:
    def __init__(self, compliance: ComplianceService, quotas: QuotaService) -> None:
        self._compliance, self._quotas = compliance, quotas

    async def live_blockers(self, tenant_id: uuid.UUID, venue: str) -> list[str]:
        reasons = await self._compliance.live_blockers(tenant_id, venue)
        if not await self._quotas.allows_live(tenant_id):
            plan = await self._quotas.plan_of(tenant_id)
            reasons.append(f"the {plan.name} plan is paper-only")
        return reasons
