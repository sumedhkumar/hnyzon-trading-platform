# ADR 0010: The live gate (compliance, plan and promotion)

Status: accepted (Module 8)

## Context
Real-money trading must be impossible to reach by accident, by a stale promotion, or in a place where the operator has not cleared it. The code cannot give legal clearance; it can refuse to proceed without a recorded one.

## Decisions
1. **One question, one object.** `LiveGate.live_blockers(tenant, venue) -> list[str]` (empty = allowed). `PlatformLiveGate` combines compliance (documents at their current version, a declared country, the region policy)
   and the plan (`live_trading`). It is asked twice: when a strategy is promoted (`StrategyLifecycle.transition`) and before **every** live order (`Executor._live_checks`), so a document version bump or a
   withdrawn clearance stops trading that was already promoted. If the gate cannot be read, the order is blocked.
2. **Paper venues are exempt**, because they move no money; everything else is gated, including a strategy with no broker chosen.
3. **Region policy is data with safe defaults.** India is switched off for every venue in both editions (SEBI position and broker whitelisting are open items in PRD section 10). The managed edition clears nothing until an
   operator records a clearance with a written reference; the self-host edition allows regions that are not listed. The operator can clear or switch off with `HNYZON_REGION_FLAGS` (`{"IN_LIVE_DHAN": true}`).
4. **Documents are versioned and acceptance is evidence.** Acceptances are append-only rows (user, document, version, time, declared country); a new version invalidates earlier acceptances; one cannot accept a stale version.
5. **The jurisdiction hint is only a hint.** A CDN country header or the browser time zone pre-fills the form and raises a mismatch warning; nothing is granted or denied from it.
6. **The text is a draft for counsel.** `docs/legal/*` fixes the structure; the traceability file lists the legal opinion, penetration test and insurance as human items.

## Consequences
* "Cleared" is a statement in the database with an author and a reference, not an absence of a block.
* Adding a venue or a region is a table entry; adding a new live-order path requires calling the gate (the executor is the only order path, so there is one place).
