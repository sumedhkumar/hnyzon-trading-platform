# Kronos evaluation (optional forecast feature) - decision: NOT a dependency, optional adapter later

Source read: `reference-repos/Kronos` (README, `model/`, `examples/`). Licence: **MIT** (compatible; still re-implement the
thin adapter rather than vendor the code).

## What it is
A decoder-only foundation model for candlestick (K-line) sequences. A tokenizer quantises OHLCV(+amount) into hierarchical
discrete tokens and an autoregressive Transformer generates future candles. Pre-trained weights: Kronos-mini (4.1 M, context
2048), -small (24.7 M, 512), -base (102.3 M, 512) on Hugging Face; -large is not released. `KronosPredictor.predict(df,
x_timestamp, y_timestamp, pred_len, T, top_p, sample_count)` returns forecast OHLCV for the requested horizon.

## What it would give us
A *probabilistic path forecast* the Technical analyst could cite as one more labelled input ("forecast: median close in 8 bars
1981.3, 80% band 1974-1989"), with provenance `model_forecast`. Sampling several paths gives a band instead of a point.

## Costs and risks (why it stays off by default)
| Concern | Detail |
|---|---|
| Heavy dependencies | `torch>=2`, `pandas`, `einops`, `huggingface_hub`, `safetensors`: hundreds of MB; the platform image is deliberately slim and SDK-free in `app/core` |
| Compute | Small/base run on CPU in seconds per call, but every trigger would pay it; GPU is a deployment decision |
| Weights from the Hub | Network download at runtime and a supply-chain surface: weights must be pinned by hash and mirrored |
| Validity | Published results are on historical benchmarks; the model has seen history, so backtests of anything using it are optimistic (same caveat as LLMs in FR-M9-08). No evidence yet that it adds edge on our instruments/timeframes |
| Context | 512-bar window for small/base; our snapshots keep 250 bars (fits) |
| Determinism | Sampling is stochastic: replay needs a fixed seed or cached forecasts (like the LLM cache) |

## Decision
1. Do **not** add it to `pyproject.toml` dependencies.
2. Reserve a protocol, `ForecastProvider.forecast(snapshot, horizon) -> Forecast | None`, and render it into the Technical
   analyst's context only when `agents.forecast` is enabled (not implemented in v1; the flag does not exist yet).
3. If we adopt it: run it in the Module 6 backtest engine first, with seeded/cached forecasts and the look-ahead guard,
   and accept it only if the A/B table (rules vs AI vs AI+forecast) shows a statistically meaningful improvement in
   expectancy out of sample. Until then it is a research item, not a product feature.
4. Packaging if adopted: an optional extra (`uv sync --extra forecast`) and a separate worker image so the API image stays small.
