# Replay, backtest, paper trading and promotion (FR-M9-01..08)

> **Read this first (FR-M9-08).** LLM backtests are simulations, not evidence. The model may have seen the period in its training
> data, its answers can differ run to run unless they are cached, and fills, spreads and costs are modelled. A good replay is a
> reason to paper-trade, never a forecast. The same text is served by `GET /api/v1/analytics/caveats` and is part of every
> `ReplayReport` (`LLM_BACKTEST_CAVEAT`).

## One code path
`app/backtest/replay.py::ReplayEngine` owns nothing but time. For every completed bar of the window it

1. sets a `FakeClock` to the bar's close time;
2. moves the paper broker's quote through the bar - open, the extreme **against** the open positions first, the other extreme,
   close - and calls `PaperBroker.process()` at each step, so stops and targets that were hit inside the bar fire (a bar that
   touches both counts as a stop);
3. lets the reconciler record outcomes for positions the market closed;
4. fires the trigger source - recorded alerts (`recorded_signals`) or the strategy's sandboxed rule (`rule_signals`) - and hands each
   trigger to the **unchanged** dispatcher -> `DecisionPipeline` -> risk engine -> `Executor` -> `PaperBroker`;
5. resolves rules-only baselines that the new bars settled.

The engine only accepts a `PaperBroker` (it raises `TypeError` otherwise) and a `FakeClock`. Run it in a **scratch database**; share
only the LLM cache database between runs (see below). `tests/replay_rig.py` is a complete worked example.

## Look-ahead guard (FR-M9-03)
Every data read in a replay goes through `ClockGuardedProvider`, which pins the read to the replay clock and wraps
`PitGuardedProvider`: a provider that returns a bar closing after `as_of`, or a tick stamped after it, raises `LookAheadError`
(code `look_ahead_violation`). The pipeline treats that like any unusable market data: the trigger is blocked with
`point_in_time`, no model money is spent and nothing is opened. `tests/test_backtest_replay.py` ships a deliberately leaking
provider that must trip the guard (and does). News and calendar providers already refuse historical `as_of` they cannot serve.

## LLM response cache (FR-M9-02)
`CachedLLM` wraps a provider and answers from `llm_cache` keyed by `(sha256 of tier + system + prompt + schema + images +
max_tokens, model id)`; a changed prompt, skill or model is a different key. Hits are returned with `cached=True` and `$0` cost;
the pipeline then writes `cached_judgment` into the decision and a `CACHED JUDGMENT` line into its trace, so a replayed answer
can never pass as a fresh opinion. `strict=True` refuses to call the model on a miss (`CacheMissError`) - use it to prove a replay is
reproducible. Module-6 DoD: a week replayed twice produces identical decisions, sizes, stops, targets and outcomes
(`ReplayReport.fingerprint`), the second time with zero model calls.

## Costs (FR-M9-04, `app/backtest/costs.py`)
`fee_model_for(venue)`: MT5 commission per lot per side; Bybit taker/maker bps + funding every 8 hours; Dhan/NSE brokerage (lower of a
flat amount and a percentage), STT (sell), exchange charge, SEBI fee, stamp duty (buy) and GST. Pass `model.fee` as
`PaperBroker(fee_fn=...)` and `baseline_fee_fn(model)` to `BaselineResolver`. The paper broker's closed-trade fees now include the
**opening** fee (previously only the closing fee), so R-multiples are net of the full round trip. The defaults are typical retail
rates, not your broker's contract - `RATES_NOTE` says so wherever they are shown; verify them before trusting net results.

## Walk-forward and overfit warnings (FR-M9-05, `app/backtest/walkforward.py`)
`walk_forward_windows(start, end, folds, test_fraction)` cuts rolling train/test windows whose test slices tile without overlap;
`split_trades` assigns trades by open time; `assess_overfit(train, test)` warns (in words) when the out-of-sample sample is small,
expectancy flips sign or falls below half of in-sample, or drawdown more than doubles. It is a basic guard, not a substitute for
judgement; a warning means "do not trust the in-sample number".

## Paper trading (FR-M9-06)
Live data -> `PaperBroker` through the same pipeline, risk engine and executor. Each strategy's equity curve is
`GET /api/v1/analytics/equity?strategy_id=...` (cumulative R and P&L by close time).

## Promotion (FR-M9-07, `app/backtest/promotion.py`)
`StrategyLifecycle.transition` is the only code path that writes `strategy.state`. Going **live** needs all of: a person (never
`system:`/`agent:`/`llm:`/`bot:`... actors), an explicit "real money is at risk" acknowledgement, >= 30 closed **paper/demo** trades,
>= 14 days since the first one, max drawdown < 8 R, positive expectancy, and a *calibrated* AI confidence. Anything unmet raises
`PromotionRefused` listing every unmet criterion; the audit log records the qualification used. Moving toward safety
(live -> paused/paper, paper -> paused) never waits for a person and may be automatic; resuming live is re-qualified.
The pipeline then passes `live_authorized = (strategy.state == live)` to the executor, which refuses a LIVE broker account unless that
is true **and** `live_execution_enabled` is set in settings **and** in the risk limits - three independent locks.
The thresholds are `PromotionPolicy` fields; change them deliberately.
