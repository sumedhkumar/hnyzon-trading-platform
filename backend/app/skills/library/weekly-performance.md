---
id: weekly-performance
name: Weekly performance review
version: 1.0.0
applies_to: {}
agents: [review]
owner: library
---
## Concepts
- Review the journal for ONE week per strategy: every decision (taken and skipped), its risk decision, its outcome and the skill versions that were active.
- **Core metrics**: number of trades, win rate, average R, expectancy (average R per trade), profit factor, maximum drawdown in R, average hold time.
- **Cuts that matter**: by session, by hour, by instrument, by direction, by confidence band, by skill version and by AI-reviewed versus rules-only baseline.
- **Small samples lie**: under about 30 trades in a cut, report the numbers but label the conclusion as weak.
- **Baseline comparison**: did the AI filter beat the rules-only baseline on the same signals? Report skipped winners and avoided losers separately.

## Entry checklist
- [ ] The week's decisions, outcomes and skill versions were all provided; missing data is listed.
- [ ] Metrics are computed from the provided numbers, never estimated.
- [ ] Each cut states its sample size.
- [ ] AI-reviewed trades are compared with the baseline on the same signals.
- [ ] At most three concrete findings are reported, each tied to specific trade ids.

## Do not trade when
- The sample is too small to support a change: recommend collecting more data, not editing the skill.
- A single outlier trade explains most of the result.
- The week contained an unusual regime (holiday, extreme event) that makes comparison unfair.

## Output expectations
- A short report: headline numbers, the baseline comparison, up to three findings with trade ids and sample sizes.
- Any suggested change to a skill is a PROPOSED diff with its evidence; it is never applied automatically.
- State uncertainty plainly.
