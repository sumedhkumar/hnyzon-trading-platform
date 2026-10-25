---
id: mean-reversion
name: Mean reversion in ranges
version: 1.0.0
applies_to: { markets: [forex, crypto, equity], timeframes: [M5, M15, M30, H1] }
agents: [technical, judge]
owner: library
---
## Concepts
- Prices that stretch far from their short-term average tend to snap back WHEN the market is ranging. The edge disappears in a strong trend, where "oversold" can stay oversold.
- **Range test**: at least two clear touches of both the upper and lower boundary, flat averages, low ADX (below ~20).
- **Stretch measures**: price outside the Bollinger bands (20, 2), RSI below 30 or above 70, distance from the 20-period average in ATR multiples (beyond ~2 ATR).
- **Confirmation**: a rejection candle (long wick back inside the band) or momentum divergence at the boundary.
- **Target**: the middle of the range or the 20-period average; the stop sits just beyond the stretch extreme.

## Entry checklist
- [ ] The higher timeframe shows a range, not a trend; ADX is low.
- [ ] Price is at or beyond a range boundary and a stretch measure agrees (bands, RSI or ATR distance).
- [ ] A rejection or divergence confirms that the stretch is exhausting.
- [ ] The trade direction points back toward the middle of the range and matches the trigger direction.
- [ ] Reward to the middle of the range is at least about 1.5 times the distance to the invalidation.

## Do not trade when
- ADX is rising above ~25 or the averages are fanning out: a trend is starting.
- Price is breaking the boundary on rising volume or after a news release.
- The range is narrower than the spread plus a normal stop.
- It is the second or third attempt to fade the same boundary within a short time.

## Output expectations
- Describe the range (boundaries and number of touches), the stretch evidence and the rejection or divergence.
- State clearly that a close beyond the boundary invalidates the idea.
- Levels are advisory only.
