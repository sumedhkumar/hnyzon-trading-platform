# Teaching notes: the build prompts as lessons

For instructors and students rebuilding Hnyzon module by module from `../prompts/`. Each lesson says what the student should be able to explain afterwards, what to build,
which design idea it teaches, the common mistake, and how to check the work. The checks are real commands in this repository.

Order matters: every module assumes the earlier ones. Principles to repeat in every lesson: **the LLM proposes, code disposes; fail closed; every decision has a reason chain; paper before live; brokers and data are plug-ins; measure the AI against a baseline; the last gate has no LLM; no custody.**

| # | Prompt | Lesson title | Students can explain | Key idea | Common mistake | Check |
|---|---|---|---|---|---|---|
| 0 | `00-preamble.md` | Working agreements | What "done" means here (automated proof, green CI, updated docs) and why | Definition of done as code | Declaring victory without a test that fails first | `uv run python scripts/dev.py ci` |
| 1 | `01-foundation.md` | Contracts before code | Why money is `Decimal`, why every table has a tenant, why logs are redacted | Typed boundaries; tenancy from day one; append-only evidence | Float prices; a nullable `tenant_id`; logging a request body | `backend/tests/test_core_models.py`, `test_db_sqlite.py`, `test_db_postgres.py` |
| 2 | `02-data-and-triggers.md` | Data you can trust, signals you can replay | What makes a snapshot "verified"; why a duplicate alert must be harmless | Provenance, staleness, dedupe, single-flight | Treating news text as instructions; caching a failed response | `test_data_snapshot.py`, `test_triggers_pipeline.py`, `test_data_sanitizer.py` |
| 3 | `03-risk-engine.md` | The last gate is boring on purpose | Why sizing rounds down; why every veto has a reason; why the engine is pure | Pure functions, golden tests, 100% branch coverage, mutation checks | Letting the model suggest a size; rounding to nearest | `uv run python scripts/dev.py risk-cov`, `mutation`; `backend/tests/test_phase0_exit.py` (hand calculations) |
| 4 | `04-execution-and-brokers.md` | One door to the market | How idempotency survives a lost reply; what the reconciler fixes | The single order path; unknown is a state, not an error | Retrying a write blindly; trusting the broker's first answer | `exec-cov`; `test_broker_conformance.py`; `scripts/phase0_demo_execution.py` |
| 5 | `05-agents-and-skills.md` | Models as analysts, not decision makers | What a verdict can and cannot contain; how injection is contained structurally | The LLM boundary (ADR 0008); schema validation; evals | Putting the stop-loss in the prompt output; trusting "confidence" as a probability | `uv run python scripts/dev.py evals`; `backend/tests/safety/test_orders_and_risk.py` S02 |
| 6 | `06-deterministic-memory-backtest.md` | Measuring whether the AI helps | What a baseline is; why calibration gates automatic mode; why LLM backtests are optimistic | A/B against rules-only; look-ahead guards; honest caveats | Backtesting with future data; reporting a small sample as a result | `test_backtest_replay.py`, `test_memory.py`; `docs/metrics.md`, `docs/backtest.md` |
| 7 | `07-dashboard-and-ops.md` | Operating it without fear | Why disabled buttons carry reasons; why the kill switch is on every page | Visible state, typed confirmations, supervised services, tested restores | A spinner that never says what it waits for; backups never restored | `uv run python scripts/dev.py e2e`; `docs/runbook-dr.md`; `docs/ui-acceptance.md` |
| 8 | `08-platform-hardening-release.md` | Proving it, and knowing what you cannot prove | What each safety claim is tested by; what only humans (counsel, testers) can finish | Evidence over assertion: safety matrix, traceability, release gate | Claiming compliance because the code has a checkbox | `uv run python scripts/dev.py release-gate`; `docs/safety-matrix.md`; `docs/TRACEABILITY.md` |

## Exercises that work well

1. **Break a safety property, watch the right test fail.** Change `app/risk/sizing.py` to round to nearest; see which tests catch it. Then change the judge schema to accept `size` and wire it to the order; see `safety S02` catch it. Revert both.
2. **Write the hand calculation first.** Before running `assess`, compute the gold position size on paper (`docs`: `test_phase0_exit.py` shows four). The test only passes if your arithmetic and the engine agree.
3. **Attack the sandbox.** Write a rule that tries to open a file, import `os`, or loop forever; read which layer stops it (`test_rules_sandbox.py`).
4. **Trace one decision.** Fire a signal from the AI Desk and follow it through Decisions > reason chain > replay drawer, then find the same data in the audit log and the stored context hash.
5. **Role play the incident.** Use `docs/security/incident-response.md`: engage the kill switch on a paper account, restore a backup to a copy, revoke a webhook credential.
6. **Read the traceability file critically.** Pick three *done* requirements and verify the named test really proves the sentence in the PRD. Pick one *partial* and decide what you would do to close it.

## Grading rubric (suggested)

| Weight | Criterion |
|---|---|
| 30% | Safety properties hold and are proven by a failing-then-passing test the student wrote |
| 20% | Reason chains: every decision the student's system makes can be explained from stored data |
| 20% | Honesty of the write-up: what was verified, what was only faked, what is left |
| 15% | Code quality: typed, small functions, errors that name the missing input |
| 15% | Operations: backup restore, kill switch drill, incident log |

## A reminder for students

The platform is automation software, not investment advice, and none of the exercises involves real money. Do not connect real broker keys while learning; the paper broker and the fixture venues exist so that everything here can be practised safely.
