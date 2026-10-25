# Risk disclosure

**Version 2026-10-01 - DRAFT FOR COUNSEL.** This is the text the application asks a person to accept before real-money trading can be switched on. It is a working draft written by engineers to fix the *structure* of the acceptance (what is shown, which version was accepted, by whom, when). It is **not legal advice and has not been reviewed by a lawyer**; PRD section 11 lists counsel review per launch jurisdiction as a gate before any live launch. Change the text only together with `DOCUMENTS["risk_disclosure"]` in `backend/app/platform/compliance.py`, so everyone must accept the new version.

## What Hnyzon is

Hnyzon is software that runs strategies **you** configure, on accounts **you** own, with keys **you** provide. It is not investment advice, not a recommendation to buy or sell any instrument, and not a managed account. Hnyzon does not hold your money; it uses trade-only API keys and refuses keys that can withdraw funds.

## What you are accepting

1. **You can lose money, including more than you deposited** where leverage or short positions are used. Trading derivatives, foreign exchange and crypto-assets is high risk.
2. **Results are not promised.** Simulated, back-tested and paper results do not predict real results. Back-tests that use an AI model may be flattered by what the model already knows about past events; the application says so wherever it shows them.
3. **AI output can be wrong.** The AI proposes; fixed code decides whether a trade may be placed and how large it is. Confidence figures are only meaningful once calibration against your own closed trades says so.
4. **Software and connections fail.** Brokers, data feeds, networks and the application itself can be late, wrong or unavailable. Orders may be rejected, delayed or filled at other prices.
5. **You are responsible** for the strategies you run, the limits you set, the taxes you owe and for complying with the laws and the broker or exchange rules that apply to you. Some places restrict or prohibit automated trading or particular instruments; the application keeps live trading off where it has not been cleared, but it cannot know every rule that applies to you.
6. **Real-money trading is off by default.** You turn it on per strategy, after paper trading, with a written acknowledgement, and you can stop everything at any moment with the kill switch.

## Acceptance record

When you accept, the application stores your account id, the document name, its version and the time. A new version requires a new acceptance before live trading can be used again.
