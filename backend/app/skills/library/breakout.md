---
id: breakout
name: Range and level breakouts
version: 1.0.0
applies_to: { markets: [forex, crypto, equity, futures], timeframes: [M15, M30, H1, H4] }
agents: [technical, chart, judge]
owner: library
---
## Concepts
- A breakout is a CLOSE beyond a well-defined level (range boundary, previous session high/low, multi-touch resistance or support), ideally after a volatility squeeze.
- **Squeeze**: narrowing ranges, falling ATR and tightening bands before the move. Compression precedes expansion.
- **Quality signs**: strong body close beyond the level, expanding volume or range, a break in the direction of the higher-timeframe trend.
- **False breakout**: a wick beyond the level that closes back inside. Treat a failed breakout as information, often the start of a move the other way.
- **Retest**: after the break, price often returns to the level; a hold of the level from the new side is a lower-risk entry than the first impulse.

## Entry checklist
- [ ] The level is clear and has been tested at least twice.
- [ ] The breakout bar CLOSED beyond the level with a strong body, not only a wick.
- [ ] Volatility or volume expanded on the break.
- [ ] The direction matches the trigger and does not fight the higher-timeframe trend.
- [ ] There is room to the next obstacle (at least about twice the distance to the invalidation).

## Do not trade when
- The break happens into a nearby opposing level or into a scheduled high-impact event.
- The market has already moved more than about 1.5 ATR from the level (late).
- Spread is wide, or liquidity is thin (session open gaps, holidays).
- Several earlier breakouts of the same level failed recently.

## Output expectations
- Name the level, its touches, the closing evidence and the expansion evidence.
- State the invalidation (a close back inside the range) and whether a retest is expected.
- Advisory levels only.
