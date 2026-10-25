# Data contracts and provider quirks (FR-M1-01..12)

Every provider implements `MarketDataProvider` (`ohlcv`, `tick`, `instrument_spec`) and honours these rules:

* **Completed bars only.** A bar opened at `t` with timeframe `tf` is returned only if `t + tf <= as_of`
  (`as_of` defaults to the clock's now). The forming bar contains the future of `as_of`, so returning it is look-ahead.
* **`as_of` everywhere** (FR-M9-03). `PitGuardedProvider` wraps any provider in backtests and raises
  `LookAheadError` if a bar closes after `as_of` or a tick is newer than `as_of`. A deliberately leaking provider
  is part of the test suite and must fail it. Live-only sources (Bybit/Dhan/MT5/Yahoo ticks, RSS news, the weekly
  calendar feed) refuse historical requests (`historical_tick`, `historical_news`, `historical_calendar`) instead
  of leaking the present into history; use `FakeProvider`, `CsvReplayProvider`, `StaticNewsProvider`,
  `StaticCalendar` for replay.
* **Fail closed.** Unknown symbols, malformed payloads, empty books, closed/untradable instruments all raise a
  typed error naming the missing input. Malformed payloads are validated *before* they enter the cache.
* **Provenance.** Snapshot numbers are `live` (measured by code). `degraded_reasons` records everything
  suspicious; `app.data.health.assess` decides which reasons are blocking for risk (Module 3).

## Verification status of each adapter (be honest about what was and was not checked)

| Adapter | Evidence | Status |
|---|---|---|
| Bybit (public v5) | Fixtures recorded from the **live API** on 2026-10-18; `scripts/live_smoke_bybit.py` run end to end the same day | Live-verified |
| Dhan | Fixtures derived from the **official docs** (dhanhq.co/docs/v2: historical-data, market-quote, instruments); the scrip master fixture is a hand-made subset in the documented compact column format | **Not live-verified** - run `scripts/live_smoke_dhan.py` with your token once and compare with the Dhan UI |
| MT5 | Unit-tested against a fake SDK that mimics `copy_rates_from`, `symbol_info_tick`, `symbol_info` incl. server-time semantics | **Not verified against a real terminal** (needs a running, logged-in MT5 on Windows) |
| yfinance | Unit-tested with a fake module | Research only; delayed/unofficial |
| Finnhub news | Payload shape from docs | Not live-verified (needs an API key) |
| Weekly calendar feed | Payload shape from the public FairEconomy/Forex Factory JSON | Not live-verified; URL can change |
| RSS feeds | `data/news_feeds.yaml` URLs are operator-maintained | Verify each URL before relying on it |

## Per-provider quirks

### MetaTrader 5 (`providers/mt5.py`)
* Windows-only SDK, imported lazily; the terminal must be **running and logged in**. The API is not thread-safe:
  all calls share one lock and run in a worker thread.
* **Server time.** Bar and tick timestamps are in *broker server time encoded as if UTC*. `server_offset`
  (default 0) is subtracted; `detect_server_offset()` estimates it from a fresh tick (rounded to 30 min).
  Get this wrong and every bar is hours off: verify once per broker.
* **Symbol suffixes.** Brokers add `m`, `.m`, `.pro`, `.raw`, `#`, ... The provider matches the canonical
  `venue_symbol` against the terminal's symbol list: an exact name wins, otherwise exactly one suffix variant
  must match; zero or several candidates fail closed (`mt5_symbol:<name>`).
* Contract size / tick value / lot step come from `symbol_info` (authoritative) overlaid on the static master.
  Gold is typically 100 oz per lot; indices and crypto CFDs differ per broker.
* No true contract rollover for CFDs; futures symbols are broker-specific.

### Dhan (`providers/dhan.py`)
* Auth: `access-token` **and** `client-id` headers from the key vault (`dhan:access_token`, `dhan:client_id`).
  Tokens expire; renew daily/periodically per Dhan's policy.
* Charts return **parallel arrays** with epoch-second timestamps. Intraday intervals are `1/5/15/25/60` only
  (no 30-minute bars); the window per request is capped at 90 days. Daily bars carry the exchange-midnight (IST)
  epoch, so a daily bar is treated as complete only one calendar day after it opens (conservative).
* **Security ids** come from the public scrip master CSV (cached 12 h). Equities: `NSE_EQ/EQUITY`. Index futures:
  `NSE_FNO/FUTIDX`, resolved to the **nearest unexpired** contract on the day (automatic expiry rollover; it
  fails closed when none is left). F&O **lot sizes are revised by the exchange**: `instrument_spec` overlays the
  current `LOT_SIZE`/`TICK_SIZE` from the scrip master onto the static seed; always trust the overlay.
* Quotes: one request per second, up to 1000 instruments. An all-zero order book (closed/illiquid) fails closed.
* MIS positions must be squared off before the close (Module 4 schedules it); corporate actions
  (splits/bonus) are **not** adjusted in this layer.
* NSE holidays are an operator-maintained file (`holidays_nse.yaml`); a year with no entry means *closed*.

### Bybit (`providers/bybit.py`)
* Public endpoints need no key. Kline rows arrive **newest first** and the first row is the **still-forming bar**
  (dropped). All numbers are strings (parsed to `Decimal`). `retCode != 0` is an error (`10006` = rate limit,
  retried with backoff).
* `category=linear` (USDT perpetuals) only in v1; inverse contracts differ in tick value and margin currency.
* TradingView names such as `BTCUSDT.P` / `BYBIT:BTCUSDT.P` normalise to `BTCUSDT`.
* **Funding** settles every 8 h at 00:00/08:00/16:00 UTC (`fundingInterval` minutes in the instrument info).
  `funding()` returns the rate and next time; `funding_window_active()` flags the minutes around settlement.
* Testnet host `https://api-testnet.bybit.com` (public data there can be sparse); mainnet `https://api.bybit.com`.
* `instrument_spec` is exchange-authoritative (tick, qty step, min/max qty, max leverage) and refuses a symbol whose
  status is not `Trading`.

### Yahoo Finance (`providers/yfinance.py`)
* Unofficial, delayed, rate-limited. `execution_grade = False` makes every snapshot carry `research_only_source`,
  which `health.assess` treats as blocking.
* Mappings are proxies: spot gold is `GC=F` (COMEX futures), `NSE:NIFTY-FUT` maps to the index `^NSEI`. No order
  book, so `tick` is a flat synthetic quote.

## Market hours (FR-M1-10)
`24x7` crypto; `forex_24x5` runs Sunday 17:00 -> Friday 17:00 **New York time** (so the UTC open/close shifts with
US daylight saving); `nse_cash`/`nse_fno` are 09:15-15:30 IST Monday-Friday excluding holidays. Unknown calendars
and uncovered holiday years fail closed with a named reason.

## News, sentiment, calendar, chart
* News is attacker-controlled text. Every headline passes `sanitize_untrusted` before it is stored
  (`NewsItem.sanitized=True`); sentiment is computed on the sanitised text. A feed that errors is listed in
  `NewsBundle.failed_sources`; if all fail the call raises (no silent empty bundle). XML is parsed with
  `defusedxml` (entity bombs rejected).
* Calendar: a down feed makes the **blackout filter fail OPEN** with a visible note
  (`CalendarWindow.feed_ok=False`), whereas risk-limit inputs (prices, spread, ATR) **fail CLOSED** via
  `health.assess`. These two policies are deliberate and tested separately.
* Chart bridge: optional MCP adapter; any failure degrades to `ChartContext(available=False, note=...)`. The core
  never scrapes TradingView Desktop internals or drives its debug port (TradingView terms: personal use only);
  a SaaS deployment should use webhooks/alerts instead of CDP automation.

## Instrument master (`core/data/instruments.yaml`)
Canonical symbol <-> venue symbol, aliases (`OANDA:XAUUSD`, `GOLD`, `BTCUSDT.P`), news keywords, currencies.
Values are illustrative seeds; the live `instrument_spec()` of each broker is authoritative (Module 4 must refuse
to size from a stale seed). Unknown spellings raise `UnknownInstrumentError`.
