---
id: trend-following
name: Trend following with pullback entries
version: 1.0.0
applies_to: { markets: [forex, crypto, equity, futures], timeframes: [M15, M30, H1, H4, D1] }
agents: [technical, judge]
owner: library
---
## Concepts
- A trend is a sequence of higher highs and higher lows (up) or lower highs and lower lows (down). Trade WITH the higher-timeframe trend and enter on pullbacks, not on extension.
- **Trend filter**: price above a rising 50-period average with the 20-period average above the 50 (up); the mirror for down. A flat, tangled pair of averages means no trend.
- **Strength**: ADX above ~20 and rising supports a trend; ADX below ~15 means range conditions.
- **Pullback quality**: a shallow, low-momentum pullback to the 20-period average or the prior breakout level, holding above the last swing low (up), is healthy. A pullback through the last swing is a warning.
- **Momentum confirmation**: RSI back above 50 after a dip (up) or back below 50 after a rally (down).

## Entry checklist
- [ ] Trend direction on the higher timeframe is explicit and matches the trigger direction.
- [ ] Price pulled back to a reference (20-period average, breakout level or 38-61% retracement) and has resumed.
- [ ] ADX supports a trend (above ~20) or is rising.
- [ ] The last swing point that defines the trend has not been broken.
- [ ] Volatility (ATR) is normal; the stop distance implied by structure is sensible relative to ATR.

## Do not trade when
- ADX is low and the averages are flat or intertwined (range).
- Price is extended far from the 20-period average with a vertical move: chasing.
- A major scheduled event is imminent and the pullback is not yet complete.
- The trade would be against a fresh higher-timeframe reversal signal.

## Output expectations
- Name the trend, its defining swing, the pullback reference and the momentum evidence.
- Say what would invalidate the trend view (the swing that must hold).
- Keep price levels advisory; the risk engine sets the real entry, stop and size.
