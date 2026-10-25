---
id: target-achievement
name: Target achievement ratio
version: 1.0.0
applies_to: {}
agents: [review]
owner: library
---
## Concepts
- **Target-achievement ratio** = trades that reached take-profit divided by trades that either reached take-profit or were stopped out. Time exits and manual closes are reported separately.
- **MFE/MAE**: maximum favourable and maximum adverse excursion per trade, in R. They show how often a trade was close to the target before reversing, and how deep it went against the position.
- **Target realism**: compare the target distance with the distance price typically travels in the holding time (for example the median MFE). Targets far beyond the median MFE are rarely reached.
- **Partial-exit what-if**: with a partial exit at +1R and a break-even stop, what would net R have been on the same trades?

## Entry checklist
- [ ] Outcomes are split into target hit, stop hit, time exit and manual exit.
- [ ] The ratio and its sample size are reported by strategy and by skill version.
- [ ] Median and 75th percentile MFE are reported in R next to the configured target in R.
- [ ] The partial-exit what-if is computed from the recorded excursions, not guessed.

## Do not trade when
- MFE or MAE data is missing for many trades: report only the outcome split.
- The sample is under about 30 trades.

## Output expectations
- The split, the ratio, the MFE distribution versus target and the what-if result.
- A suggested change to targets or exits is a PROPOSED diff with evidence for human approval.
