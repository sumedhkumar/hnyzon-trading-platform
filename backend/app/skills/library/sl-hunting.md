---
id: sl-hunting
name: Stop-loss hunting analysis
version: 1.0.0
applies_to: {}
agents: [review]
owner: library
---
## Concepts
- **Stop hunt (as measured here)**: a trade is stopped out and, within a defined window afterwards, price reaches the original take-profit level. This uses the journal's price history, not a guess about anyone's intent.
- **SL-hunting rate** = stopped trades whose original target was later reached within the window, divided by all stopped trades.
- **Window**: use the strategy's typical holding time (for example 3 times the average hold) and state it.
- **Distance diagnostics**: compare the stop distance with ATR at entry. Stops tighter than about 1 ATR on intraday trades are noise-sensitive; wider stops reduce hunting but cost more per trade.
- **Placement diagnostics**: stops just beyond obvious levels (equal highs or lows, round numbers, previous session extremes) are the most exposed.

## Entry checklist
- [ ] Stopped trades are listed with entry, stop, target, stop time and the later maximum and minimum price within the window.
- [ ] The rate is computed and its sample size stated.
- [ ] Each hunted trade is classed by stop distance in ATR and by nearby obvious level.
- [ ] A comparison is made with a wider stop (for example +0.5 ATR) on the same trades, showing the net R change.

## Do not trade when
- Fewer than about 20 stopped trades exist: report the figure, make no recommendation.
- The later price path is missing or low quality for some trades: exclude them and say so.
- A wider stop would have turned many small losses into larger ones with a worse net result.

## Output expectations
- The rate, the sample, the distance and placement findings, and the net effect of the wider-stop what-if.
- A proposal to change stop logic is a PROPOSED skill diff with trade ids as evidence, for a human to approve.
