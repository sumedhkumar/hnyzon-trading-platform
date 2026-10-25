# Metrics, calibration, A/B and the reason chain (FR-M8-01..10)

All figures are computed by code from closed trades (`outcome` joined to `decision` and `position_record`), never by a model.
`R` is the trade result in units of the risk taken: `R = (gross P&L - fees) / risk_amount`; breakeven is `|R| < 0.05`.

## Catalog (`app/memory/metrics.py`, `GET /api/v1/analytics/metrics?group=...`)
| Metric | Definition |
|---|---|
| trades / wins / losses / breakeven | counts by R sign (±0.05 breakeven band) |
| win rate | wins / trades |
| expectancy (R) | mean R per trade |
| avg win / avg loss (R) | mean R of winners / of losers |
| profit factor | sum of winning R / sum of losing R (undefined, never infinity, when there are no losers) |
| Sharpe-like | mean R / standard deviation of R (undefined with fewer than 2 trades or zero variance); not annualised |
| max drawdown (R) | largest peak-to-trough fall of the cumulative-R curve in close order |
| total R / total P&L / total fees | sums |
| avg hold | mean seconds from open to close |
| warnings | `no trades`, or `small sample (n < 30): treat every figure as anecdotal` |

Groupings: `hour` (UTC, of the open), `session`, `instrument`, `strategy`, `direction`, `skill_version` (a trade counts under
**each** skill version it used, `none` if it used none), `ai_reviewed`.

## Calibration (`app/memory/calibration.py`, FR-M8-04, FR-M6-09)
Stated confidence is bucketed (10-point buckets), each bucket's mean stated confidence is compared with its realised win rate.
`ece` is the sample-weighted mean absolute gap; `brier` is the mean squared error of confidence-as-probability.
A strategy is **CALIBRATED** only when it has at least 30 decided trades (breakevens are excluded - they say nothing about
confidence), at least 2 distinct buckets (a model that always says 65 is not calibrated, it is constant) and `ece <= 0.10`.
The latest snapshot's status is what the risk engine reads (`CalibrationService.status` is a `CalibrationSource`); **no snapshot
means not calibrated**, and `auto` strategies cannot execute unattended until calibrated. A status change is audited.
`GET /api/v1/analytics/calibration?strategy_id=...&recompute=true` returns the curve (buckets), `ece`, `brier`, samples and reason.

## Rules vs AI (A/B, FR-M5-04, FR-M8-05)
Every directional trigger gets a **baseline**: the trade the rules alone would have taken, sized and stopped by the *same* risk
engine, simulated forward bar by bar (stop first when a bar touches both levels; gaps fill at the open; a time exit at the
profile's maximum hold). `GET /api/v1/analytics/ab` compares AI-filtered vs rules-only expectancy/profit factor/drawdown and
adds **the trades the AI skipped**: how many resolved baselines were losers it avoided, how many winners it missed, and the net R
it saved or cost. Both sides carry the small-sample warning; a difference with fewer than 30 trades a side is called "not significant".

## Memory and recall (FR-M8-03, FR-M8-10)
Each decision stores a **summary built only from enumerated tokens** (instrument, timeframe, direction, session, volatility bucket,
trend, RSI zone, profile, confidence decile, skill slugs) - never raw news, alert text or model prose - plus a 128-d hashed-token
embedding. When an outcome resolves it is copied onto the summary. Recall returns the most similar *resolved* summaries
(cosine, boosted for same instrument/strategy) as quoted data with the decision id prefix. The hashing embedder is dependency-free
and deterministic; the similarity search is done in Python over the latest 500 resolved summaries. A pgvector column + index is the
scale-up path (the interface, `MemoryRecall`, does not change); an LLM embedder can replace `HashingEmbedder` the same way.

## Reason-chain completeness (FR-M8-01, `app/memory/journal_check.py`, `GET .../journal-health`)
A decision is complete when it has a non-empty trace and a verdict or block reason; if AI-reviewed, also context hash, prompt
version, model id, at least one successful analyst report and the skill list; if taken and not blocked, a risk decision; if an
order intent exists, an approving risk decision; if the position closed, an outcome. Target: >= 95% complete.
An AI-unavailable fallback is explained by its trace plus the `fallback` flag.

## Outcome sync (FR-M8-02, `app/memory/outcome_sync.py`)
The reconciler records outcomes for positions that left the venue by themselves (stop/target). Positions the platform closed
(kill switch, manual, square-off, partial exits) carry no price in the database; `OutcomeSync.run_once` asks the venue's history
(`HistorySource.close_info`: price, gross P&L, **fees including the opening fee**, MAE/MFE) and records the outcome, then copies it
onto the trade summary. Idempotent; reports `recorded / no_history / no_risk_amount / memory_updated`.

## Weekly review (FR-M8-06, `app/memory/review.py`)
Computed by code: metrics + A/B for the week, **target-achievement** (take-profit exits / (take-profit + stop-loss exits)),
**SL-hunting rate** (stopped-out trades whose original target was reached within 3x the average hold, at least 4 bars, on the real
price path), and behaviour findings with trade ids: overtrading days, revenge entries (re-entry within 15 minutes of a loss on
the same instrument), off-session trades. With >= 20 trades, findings and a model, it may *draft* a replacement skill text; that
becomes a `SkillDiffProposal` with the evidence ids and waits for a person. Nothing is ever applied automatically.

## Cost analytics (FR-M8-08) and export (FR-M8-09)
`GET .../costs`: LLM spend per signal, per executed trade and per R earned (unpriced calls are counted separately, never as free).
`GET .../export.csv` (and `to_parquet` when `pyarrow` is installed) exports the journal; text cells starting with `= + - @` are
neutralised against spreadsheet formula injection. A user-deletable journal is part of Module 8's privacy export/erase (the journal
is append-only, so erasure needs a dedicated privileged path).
