---
name: trader-pa-smc
description: >-
  Chart Reader. Reads a chart two ways, classic price action and Smart Money
  Concepts (SMC), and turns it into one written trade idea: the higher-
  timeframe bias, the level or zone to trade from, the confirmation to wait
  for, the stop, the target and the reward:risk. Price action covers trend
  structure, support and resistance, candle signals (pin bar, engulfing,
  inside bar), and flag, range and double top/bottom patterns. SMC covers swing structure, break of
  structure (BOS), change of character (CHoCH), liquidity sweeps, order
  blocks, fair value gaps, premium and discount, and kill zones. Uses the
  TradingView MCP when it is connected, or Yahoo bars and pasted screenshots
  otherwise. Marks the chart, hands a long idea's prices to /trader-exit, and
  never places an order. Use when the user says "read this
  chart", "price action on TSLA", "SMC analysis", "find the order block",
  "where is the liquidity", "is this a CHoCH", "mark the fair value gaps",
  "what's the bias", "explain this setup", "build me an SMC trade plan", or
  before /trader-entry when a setup needs a second opinion.
argument-hint: "[TICKER] [--style pa|smc|both] [--htf 1D|4H|1H] [--ltf 15m|5m|1m]"
---

# trader-pa-smc

This skill reads a chart and writes down what it sees as a plain trade idea.
It holds two vocabularies for the same thing, which is where price has been,
where orders are likely resting, and what price must do to prove a trade
wrong.

- **Price action (PA)** is the older, broader style. It uses candles, swing
  highs and lows, and horizontal levels, with no lagging indicators.
- **Smart Money Concepts (SMC)** is a newer layer of terms on top of price
  action: order blocks, fair value gaps, liquidity sweeps, BOS and CHoCH. The
  claim is that large players leave footprints on the chart that a retail
  trader can follow.

Be honest with the user about both. They are **subjective**: two people mark
different zones on the same chart, and a story is easy to fit after the fact.
There is little rigorous evidence that SMC patterns beat random entries. A
clean read is an opinion, not a signal, and day trading loses most people
money. Nothing here places an order. Do not give personalized investment
advice; describe what the chart shows and what the rules say.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

## Where the data comes from

1. **TradingView MCP**, when connected (its tools are deferred, so load them
   with ToolSearch first, in one call). Call `chart_get_state` once. Pull bars
   with `data_get_ohlcv` and **always `summary=true`** unless individual bars
   are needed. Use `capture_screenshot` (region `chart`) to look at it, and
   `draw_shape` (horizontal_line, rectangle, text) to mark levels and zones.
   Switch symbol and timeframe with `chart_set_symbol` and
   `chart_set_timeframe`.
2. **Yahoo chart JSON**, the same free source the other trader skills use:
   `range=60d&interval=5m` for intraday, `range=2y&interval=1d` for daily.
   Free, unofficial, can lag.
3. **A screenshot the user pastes.** Read it, and say that levels read off an
   image are approximate.

If none of these is available, say so and ask for one. Never invent prices.

## Step 1. Set the frame

- **Higher timeframe (HTF)** sets the bias. Default 1D for day trades, with
  1H as a middle check.
- **Lower timeframe (LTF)** gives the entry. Default 5m, or 15m for slower
  reads.
- All times are **New York time**. The US cash session is 9:30 to 16:00.
  Weekends, NYSE holidays and 1:00 p.m. early closes follow the same calendar
  as `/trader-alerts`.

## Step 2. Price action read

Work top down and write one line for each item.

1. **Trend.** Uptrend is higher highs and higher lows. Downtrend is lower
   highs and lower lows. Anything else is a range.
2. **Swing points.** A swing high is a bar whose high is above the highs of
   the 2 bars on each side of it (use 3 or 5 on noisy charts). A swing low is
   the mirror. State which N was used.
3. **Key levels.** The last 2 to 3 swing highs and lows, yesterday's high,
   low and close, premarket high and low, and the opening range high and low
   (first 15 minutes). A level touched 2 or more times is a stronger one.
   Broken resistance often becomes support, and the reverse.
4. **Candle signals at a level**, not in the middle of nowhere:
   - **Pin bar**: wick at least twice the body, rejecting the level (hammer
     at support, shooting star at resistance).
   - **Engulfing**: the body fully covers the previous body, in the opposite
     direction.
   - **Inside bar**: the range sits inside the previous bar's range. It
     marks a pause, and the break of the mother bar's high or low is the
     trigger.
   - **Doji**: tiny body, indecision. It only matters at a level.
5. **Patterns**: bull or bear flag, range break, double top or bottom,
   triangle. A pattern is only a pattern once the break **closes** beyond its
   edge. A wick beyond it does not count.
6. **Volume**, if available: a break on volume well above the recent average
   is better than one on thin volume. It supports a read; it never makes
   one.

## Step 3. SMC read

Use these definitions exactly, so two runs of the skill give the same marks.

| term | definition |
| --- | --- |
| **BOS** (break of structure) | A bar **closes** beyond the last swing high (up) or swing low (down) **in the direction of the trend**. The trend continues. |
| **CHoCH** (change of character) | The first bar that **closes** beyond the last swing point **against** the trend (a close below the last higher low in an uptrend). A warning of reversal, not proof. |
| **Liquidity** | Resting stops above **equal highs** (2 or more highs within 0.1% of each other, or 0.25 ATR) and below equal lows, plus above the previous day's high and below its low. |
| **Liquidity sweep** | A bar whose wick goes through a liquidity pool and whose **close** comes back inside. The "stop hunt." A close beyond the pool is a break, not a sweep. |
| **Order block (OB)** | The **last opposite-color candle before an impulsive move that causes a BOS or CHoCH**. Bullish OB: the last down candle before the up move. The zone is that candle's full range (high to low), or its body for a tighter zone. Say which. |
| **Fair value gap (FVG)** | Three candles where candle 1's high is **below** candle 3's low (bullish gap), or candle 1's low is above candle 3's high (bearish gap). The gap is the zone between them. It is filled when price trades back through it. |
| **Premium / discount** | Take the current dealing range, the last swing low to the last swing high. Above 50% is premium and below 50% is discount. Prefer longs in discount and shorts in premium. |
| **Kill zones** (New York time) | London open about 02:00 to 05:00, New York open 07:00 to 10:00. For US stocks the live window is the open, 9:30 to about 11:00, and the last hour. Lunch hours are usually slow. |

An OB or FVG is **mitigated** once price has traded back into it. Count a
zone as fresh only if it has not been touched since it formed. Mark the zones
from the most recent impulsive leg, not every one on the screen. Three
well-chosen zones beat thirty.

## Step 4. Build the idea

An idea needs all of these. If any is missing, the answer is **no trade**.

1. **Bias** from the HTF (up, down or none), and why in one line.
2. **Where**: the level or zone to trade from, and whether it sits in
   discount or premium.
3. **Trigger** on the LTF: a rejection candle or an LTF CHoCH **closing**
   in the direction of the bias. Pairing a sweep with an LTF CHoCH, then an
   entry on the pullback into an OB or FVG, is the classic SMC sequence.
4. **Entry** price.
5. **Stop** beyond the sweep, the zone or the pattern's far edge, plus a small
   buffer (a couple of cents, or 0.1 ATR). It must sit on the level that
   proves the idea wrong. Never choose it to fit a size.
6. **Target**: the next opposing liquidity pool or swing point. Compute
   **R = (target − entry) / (entry − stop)** for a long.
7. **Reward:risk** of at least **2R**. Below that, skip the trade, however
   good the picture.
8. **Invalidation** in words: "idea is dead if a 5m bar closes below X."

Rank ideas as **A** (HTF bias, discount, sweep, CHoCH, fresh zone and 2R+
all line up), **B** (one element missing), or **no trade**. Most of the time
the honest answer is no trade, and the skill should say so.

## Step 5. Report

Keep it short. For each symbol give:

```text
TSLA   style: SMC + PA   HTF 1D up / LTF 5m   grade B
bias:    1D uptrend, last BOS 10/21 above 428.10
where:   bullish OB 431.20-432.05, discount (38% of the range), fresh
trigger: 5m close back above the 9:55 sweep low with an LTF CHoCH
entry 432.60   stop 430.85   target 437.90 (equal highs)   R = 3.0
dead if: a 5m close below 430.85
```

Then add one honest line on what is weak in it (stale zone, thin volume, news
due, the gap is already half filled). If the user wants a picture, mark it on
the TradingView chart with `draw_shape` and send `capture_screenshot`.

## Hand-off to the other trader skills

- **Longs only flow on.** The rest of the pipeline is long side only. For a
  long, do not write `trader/plan.json` by hand. Let `/trader-exit` write it
  from this idea's prices (`--setup level`, `--stop price:X`,
  `--target price:Y`, with the entry from `/trader-entry` or `--entry`). Then
  the user runs `/trader-timemachine`, `/trader-budget` and `/trader-risk`
  before anything reaches `/trader-broker`. Do not skip any of them.
- **Shorts stay as analysis.** Show the short idea and say plainly that the
  rest of the pipeline does not size or place shorts.
- `/trader-scanner` and `/trader-news` come first: the scanner finds the
  symbols, and the news check clears them. Check the date of the next
  earnings (`/trader-analyst`) before holding anything near it.
- `/trader-entry` can then watch the trigger level bar by bar, using
  `--setup level --level X`.

## Testing it for real

Do not trust a pattern because it looks right in hindsight. To find out if a
rule works:

1. Write the rule as code, with no judgment calls left in it (for example,
   "swing N=3, bullish FVG, long on the first close back above the FVG low,
   stop under the FVG low, target 2R").
2. Run it over the last 60 days of 5-minute bars on many symbols, not one.
3. Count trades, win rate, average R and the worst losing streak, and compare
   with a coin-flip entry using the same stop and target.
4. If it does not beat the coin flip after costs, say so.

## Rules for the model

- Use only the definitions above, and name the swing N and the timeframes
  used. Do not change definitions to make a chart fit.
- Never present a zone as certain. Say "likely to react", not "will".
- Never report a level you did not read from data or the image.
- Never place or suggest placing an order from here. All order flow goes
  through `/trader-risk` and `/trader-broker`, with the user's explicit yes.
- Prefer "no trade" to a weak idea.
