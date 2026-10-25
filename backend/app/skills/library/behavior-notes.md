---
id: behavior-notes
name: Trading behaviour notes
version: 1.0.0
applies_to: {}
agents: [review]
owner: library
---
## Concepts
- Behaviour patterns are visible in timing and sequence, not in opinions. Look for them in the journal.
- **Overtrading**: trade count in a day or week far above the strategy's normal, especially after losses.
- **Revenge trading**: a new entry shortly after a loss (for example within 15 minutes), larger than usual, or outside the strategy's normal setup.
- **Off-session trades**: entries outside the sessions the strategy was designed for.
- **Manual overrides**: confirmations of risk-reduced or flagged trades, and how those trades performed versus the rest.
- **Cycle notes**: some instruments show recurring phases (for example multi-week crypto cycles). Record them as observations with dates, not as rules.

## Entry checklist
- [ ] Trade counts per day are listed against the normal range.
- [ ] Trades opened within a short time after a loss are listed with their size and outcome.
- [ ] Off-session entries are listed with their outcome.
- [ ] Manual confirmations are compared with automatic ones.
- [ ] Each pattern has a count and example trade ids.

## Do not trade when
- A pattern appears only once: note it, do not generalise.
- The data does not distinguish a person's trades from the strategy's: say so and stop.

## Output expectations
- A neutral, factual list of patterns with counts and trade ids. No blame, no advice beyond the data.
- Suggest process changes (for example a daily trade cap) as proposals for the person to decide.
