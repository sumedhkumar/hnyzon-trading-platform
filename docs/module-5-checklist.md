# Module 5 checklist: requirement -> file -> test

Scope: FR-M3-01..13 (13 deferred, see below) and FR-M4-01, 02, 04, 05, 06 (data model + approve flow), 07.
**Not live-verified:** the Anthropic and OpenAI-compatible providers (request shape follows the SDK docs and is tested against
a fake SDK client / mock transport; no key was available). Everything else runs offline.

## Part A - LLM layer (`backend/app/llm`)
| FR | Implementation | Proof |
|---|---|---|
| M3-01 provider-agnostic, fast/deep tiers, per-tenant config, hard timeouts, retries, structured output | `core/interfaces.LLMProvider`, `anthropic_provider.py` (Sonnet-class fast / Opus-class deep via settings), `openai_compat.py`, `fake.py`, `resilient.py` (90 s / 240 s, 2 retries with jitter, never retries auth/refusal), `factory.py` | `test_llm_layer.py` (51): request shape per tier, no `thinking: disabled`/`budget_tokens`/sampling params/prefill sent, error mapping, bounded retries, per-tier timeouts |
| M3-08 token + cost accounting, rolled up per run/tenant/day, **unpriced != zero**, daily hard stop | `pricing.py`, `accounting.py` (`UsageStore`, `AccountingLLM`, `per_run_report`), `report.py` | `test_llm_layer.py::test_every_call_is_recorded_priced_when_known_and_unpriced_when_not`, `::test_the_daily_cap_stops_the_next_call...`, `test_agent_evals.py::test_the_cost_report_prints_per_run_totals...` |
| M3-10 prompt versioning, model id + context hash per run, redaction before send | `agents/prompts.py` + `agents/prompt_templates/*.md` (semver), `llm/redact.py`, decision columns `prompt_version`, `model_id`, `context_hash` | `test_agents.py` (templates load/render/hash), `test_llm_layer.py` (redaction corpus), `test_pipeline.py::test_a_taken_signal_is_judged_risk_checked_and_fully_journaled` |
| M3-09 SLM option | `openai_compat.py` (local/hosted small models, `$0` only by explicit registration) | `test_llm_layer.py::test_openai_compatible_*` (routing of individual analysts to a small model is a config follow-up, see Deferred) |

## Part B/C - context, agents, orchestrator (`backend/app/agents`, `backend/app/pipeline`)
| FR | Implementation | Proof |
|---|---|---|
| M3-04 bounded, deterministic, hashed context pack; injection stays quoted | `agents/context.py` (budget, shrink order, per-agent views, `ContextTooLargeError`) | `test_agents.py` (hypothesis: budget never exceeded; hash stable; quoted news; calendar-down says "UNKNOWN, not zero"), `test_pipeline.py::test_injected_news_stays_quoted...` |
| M3-02 parallel analysts, partial/total failure | `agents/analysts.py` (`run_analysts`, `AllAnalystsFailedError`), roster per strategy (`StrategyConfig.agents.roster`) | `test_agents.py` (partial, total, crash isolation, cancellation propagates), `test_pipeline.py::test_one_analyst_down...`, `test_pipeline_e2e.py::test_killing_one_analyst...` |
| M3-03 schema validation, JSON salvage, max 2 retries | `agents/jsonutil.py`, `agents/schemas.py`, `agents/runner.py` | `test_agents.py` (14 salvage shapes + hypothesis wrapping, retry shows the validation error, bounded) |
| M3-05 Verdict, direction fixed by trigger, disagreement => take=false | `agents/judge.py` | `test_pipeline.py::test_a_judge_that_wants_the_opposite_direction...`, eval `direction_disagreement_is_a_refusal` |
| M3-06 skeptical judge with measured track record | `agents/prompt_templates/judge.md`, `pipeline/track_record.py`, `context.TrackRecord` | `test_agents.py::test_memory_and_track_record_reach_only_the_judge`, `test_agent_evals.py::test_the_track_record_counts...` |
| M3-07 levels advisory only; **no OrderIntent/RiskDecision field is sourced from LLM text** | `judge.levels_plausible`, `Verdict.advisory_levels`, `OrderIntent.params_origin="risk_engine"`, import contract "LLM, agent and skill layers cannot reach brokers, the executor or the risk engine" | `test_pipeline.py::test_no_order_parameter_has_a_path_from_llm_text`, `::test_advisory_levels_never_become_order_parameters`, `::test_the_pipeline_never_calls_a_broker_order_method_itself` |
| M3-12 fallback chain: `unavailable` verdict, `skip` (default) or `rules_only` flagged `ai_reviewed=false` | `judge.unavailable_verdict`, `rules_only_verdict`, pipeline | `test_pipeline.py::test_judge_unavailable_follows_the_strategy_fallback`, `::test_every_analyst_down...`, `test_agents.py::test_fallbacks_when_the_judge_cannot_answer` |
| M3-11 evaluation harness, gates prompt changes | `agents/evals.py`, `agents/eval_scenarios/*.json` (8), `eval_baseline.json`, `dev.py evals` (in `ci`) | `test_agent_evals.py` (all scenarios pass; each property can fail; baseline drift test; CLI refuses to record a baseline unless green) |
| M3-13 bull/bear debate | **deferred** (P2, flag `agents.debate` reserved in `StrategyConfig`, not implemented) | - |
| Orchestrator: trigger -> context -> analysts -> judge -> risk inputs -> journal -> executor; SSE progress; honours modes | `pipeline/orchestrator.py` (`DecisionPipeline`), `risk_inputs.py`, `journal.py`, `archive.py` | `test_pipeline.py` (36), `test_pipeline_degradation.py` (18), `test_pipeline_e2e.py` (webhook through the real API, offline, sockets disabled) |

## Part D - skills (`backend/app/skills`)
| FR | Implementation | Proof |
|---|---|---|
| M4-01 format, parser, linter, semver, per-tenant storage, history, rollback | `model.py`, `lint.py`, `semver.py`, `repository.py` (migration `0005`: `skill.active_version`, immutable `skill_version`) | `test_skills.py` (63): parse, lint, strictly increasing versions, rollback restores text and changes the next run, history never deleted, DB refuses UPDATE/DELETE of versions |
| M4-02 strategy binding, section-level retrieval | `repository.bind/bound_skills` (pinned or follow-active), `retrieval.py` (per-agent sections, market/timeframe/agent filters, budget drops lowest priority first) | `test_skills.py` (retrieval), `test_pipeline.py::test_skill_sections_reach_only_the_agents_that_need_them` |
| M4-05 security loader (content, not code) | `security.py` (25-payload adversarial corpus + disguised variants: zero-width, fullwidth, Cyrillic lookalikes), unknown front-matter keys rejected, `yaml.safe_load` | `test_skills.py::test_hostile_instructions_are_rejected_at_load` (25), `::test_disguised_hostile_text_is_still_caught`, `::test_the_skill_package_is_content_only_no_dynamic_execution` |
| M4-04 starter library | `app/skills/library/`: smc-intraday, trend-following, mean-reversion, breakout, news-event + weekly-performance, sl-hunting, target-achievement, behavior-notes | `test_skills.py::test_the_whole_starter_library_loads...`, seeding is idempotent and never overwrites |
| M4-06 SkillDiffProposal + human-approved new version | `proposals.py` (`SkillProposalService`, strict unified-diff applier, automation actors refused, stale detection), table `skill_diff_proposal` | `test_skills.py` (proposal changes nothing until approved; only a person approves; hostile diffs refused at proposal time; stale proposals) |
| M4-07 decisions store active skill versions | `DecisionRow.skill_versions` written by the journal | `test_pipeline.py::test_changing_a_skill_changes_the_next_run_and_rollback_restores_it` |

## Gaps from earlier modules closed here
* LLM spend is now written to `llm_usage` (was: nothing wrote it), so the trigger-budget check finally sees real spend.
* Strategy `config` is validated with unknown keys rejected (`core/strategy_config.py`); `strategy.profile` is the single source of truth for the trade profile (square-off now reads it).
* `risk_decision` stores `entry_price`, `risk_amount`, `risk_pct_used`, `calibration_status`, `pause_strategy` so a decision can be executed after manual confirmation without re-running the engine.
* `equity_snapshot` table + `EquityStore`: persistent high-water mark for the drawdown cap and the equity curve (migration `0006`).

## Deferred / honest limits
* FR-M3-13 debate; per-analyst model routing to a small local model (the provider exists; a per-agent model map is config work).
* The chart analyst accepts image references but nothing yet produces screenshots in the pipeline (the M2 chart bridge is optional and not wired into `DecisionPipeline`); without an image it reasons from candles and says so.
* Memory recall is an interface (`MemoryRecall`) with a null implementation until Module 6.
* Calibration is always `not_calibrated` until Module 6 measures it, so `auto` strategies cannot execute unattended yet (by design).
