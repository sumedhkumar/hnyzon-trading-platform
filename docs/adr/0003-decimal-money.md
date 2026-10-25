# ADR 0003: Money and quantities are `Decimal`, never float

* Status: accepted
* Decision: all prices, sizes, P&L and ratios use `decimal.Decimal` in Pydantic models
  (`PosDecimal`, `NonNegDecimal`, `Money` reject NaN/Infinity and enforce sign). JSON serialises
  them as strings. DB: `Numeric(38,12)` on Postgres; on SQLite an exact string column via
  `DecimalType`. Instrument master values are quoted strings in YAML.
* Why: sizing rounds down to venue steps (e.g. `0.001`); binary floats would make
  `risk_pct`-based sizing and golden tests non-reproducible.
* Consequence: Postgres truncates to 12 decimal places; analytics needing more must use another type.
