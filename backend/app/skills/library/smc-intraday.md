---
id: smc-intraday
name: Smart Money Concepts, intraday
version: 1.0.0
applies_to: { markets: [forex, crypto], timeframes: [M5, M15, M30, H1] }
agents: [technical, chart, judge]
owner: library
---
## Concepts
- **Liquidity**: resting stops above equal highs and below equal lows, and beyond the previous day/session high and low. Price is drawn to liquidity, then often reverses after taking it.
- **Liquidity sweep**: a wick that trades through a prior swing high or low and closes back inside the range. A sweep is a reason to look for a reversal, not an entry by itself.
- **BOS (break of structure)**: a close beyond the last swing in the direction of the prevailing trend (continuation). **CHoCH (change of character)**: the first close beyond the last swing AGAINST the prevailing trend (possible reversal).
- **Order block**: the last opposite-coloured candle before an impulsive move that broke structure. The zone is its body to its wick; it is valid only while price has not closed through it.
- **Fair value gap (FVG)**: a three-candle pattern where candle 1 and candle 3 do not overlap, leaving an imbalance. Price tends to return to fill part of it.
- **Premium / discount**: take longs from the discount half of the current dealing range and shorts from the premium half.

## Entry checklist
- [ ] Higher-timeframe bias is stated (bullish, bearish or range) with the swing that defines it.
- [ ] A liquidity sweep or a clear CHoCH/BOS occurred on the trading timeframe in the last few bars.
- [ ] There is an unmitigated order block or FVG in the correct half of the range (discount for longs, premium for shorts).
- [ ] The setup direction matches the trigger direction.
- [ ] A logical invalidation exists (beyond the order block or the swept liquidity) and it is described in the report.
- [ ] No high-impact event is inside the holding window.

## Do not trade when
- The market is in a tight range with no clear structure on the higher timeframe.
- The order block has already been closed through, or the FVG is fully filled.
- The move that created the zone was slow and overlapping rather than impulsive.
- Spread is wide relative to the invalidation distance, or the session is thin (late Friday, rollover).
- The trigger direction fights the higher-timeframe bias and no CHoCH confirms the change.

## Output expectations
- State the bias, the structure event (sweep, BOS or CHoCH), the zone (order block or FVG) and the invalidation level in plain words.
- Mark each claim as live (read from the data) or model reasoning (your inference).
- Levels you mention are advisory only: the deterministic risk engine decides entry, stop and size.
