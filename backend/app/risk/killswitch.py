"""Kill-switch decision logic (FR-M6-13). The actual closing is performed by the executor (Module 4).

Rules encoded here (pure, deterministic):
* engaging is always allowed and idempotent; it blocks every NEW entry (the risk engine vetoes) and forces
  manual mode - nothing automatic can resume it;
* releasing needs an explicit confirmation token and a named actor;
* only positions tagged by this system are ever closed (never the user's manual trades);
* a close report must account for every targeted position: a position with no result counts as FAILED.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime

from app.core.errors import HnyzonError
from app.core.models import Position
from app.core.models.base import FrozenModel, UtcDatetime
from app.core.models.ops import CloseResult
from app.core.tags import SYSTEM_TAG_PREFIX

RELEASE_CONFIRMATION = "RELEASE"


class KillSwitchError(HnyzonError):
    code = "kill_switch_error"


class KillSwitchState(FrozenModel):
    engaged: bool = False
    reason: str | None = None
    engaged_by: str | None = None
    engaged_at: UtcDatetime | None = None
    released_by: str | None = None
    released_at: UtcDatetime | None = None


def engage(state: KillSwitchState, *, reason: str, actor: str, now: datetime) -> KillSwitchState:
    if not reason.strip() or not actor.strip():
        raise KillSwitchError(
            "engaging the kill switch needs a reason and an actor", missing_input="reason"
        )
    if state.engaged:
        return state  # idempotent: keep the ORIGINAL reason/actor/time (audit truth)
    return KillSwitchState(engaged=True, reason=reason, engaged_by=actor, engaged_at=now)


def release(
    state: KillSwitchState, *, actor: str, now: datetime, confirmation: str
) -> KillSwitchState:
    if not state.engaged:
        return state
    if confirmation != RELEASE_CONFIRMATION or not actor.strip():
        raise KillSwitchError(
            f"releasing needs an actor and confirmation={RELEASE_CONFIRMATION!r}",
            missing_input="confirmation",
        )
    return KillSwitchState(engaged=False, released_by=actor, released_at=now)


def forced_mode(requested: str, state: KillSwitchState) -> str:
    """Engaged => manual, whatever was requested."""
    return "manual" if state.engaged else requested


def positions_to_close(
    positions: Iterable[Position], prefix: str = SYSTEM_TAG_PREFIX
) -> tuple[Position, ...]:
    return tuple(p for p in positions if any(t.startswith(prefix) for t in p.tags))


class CloseSummary(FrozenModel):
    closed: tuple[str, ...]
    failed: tuple[tuple[str, str], ...]  # (position_id, error)
    skipped_untagged: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not self.failed


def summarize_close(
    all_positions: Sequence[Position],
    results: Iterable[CloseResult],
    prefix: str = SYSTEM_TAG_PREFIX,
) -> CloseSummary:
    targets = positions_to_close(all_positions, prefix)
    by_id = {r.position_id: r for r in results}
    closed: list[str] = []
    failed: list[tuple[str, str]] = []
    for p in targets:
        res = by_id.get(p.id)
        if res is None:
            failed.append((p.id, "no_result"))
        elif res.closed:
            closed.append(p.id)
        else:
            failed.append((p.id, res.error or "unknown_error"))
    target_ids = {p.id for p in targets}
    skipped = tuple(p.id for p in all_positions if p.id not in target_ids)
    return CloseSummary(closed=tuple(closed), failed=tuple(failed), skipped_untagged=skipped)
