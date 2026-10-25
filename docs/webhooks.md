# Webhook contract (FR-M2-01/02/03)

Endpoint: `POST /api/v1/webhooks/{credential_id}` (JSON body, max 64 KiB by default).
Create a credential in the UI or with `POST /api/v1/webhook-credentials` (`{"label": "...", "mode": "token"|"hmac"}`).
The secret is shown **once**; store it in TradingView / your EA immediately. Rotate with
`POST .../{id}/rotate`, revoke with `DELETE .../{id}`.

## Authentication modes

| Mode | For | How |
|---|---|---|
| `token` | TradingView alerts (cannot sign), simple scripts | secret in header `X-Hnyzon-Token`, **or** query `?token=`, **or** JSON field `token` / `passphrase`. Compared in constant time. |
| `hmac` | MQL5 EAs, servers you control | headers `X-Hnyzon-Timestamp: <epoch seconds>` and `X-Hnyzon-Signature: sha256=<hex>` where the HMAC-SHA256 key is the secret and the message is `"<timestamp>." + <raw body bytes>`. Timestamp must be within +/- 300 s (configurable) and each signature is accepted once (replay protection). |

Every authentication failure returns the same `401 {"error": {"code": "unauthorized", "message": "authentication failed"}}`
(unknown credential, wrong secret, revoked, bad signature, replay). The reason is only in logs/metrics
(`hnyzon_webhook_auth_failures_total{reason}`) so the endpoint cannot be used to probe credentials.
Secrets inside the payload (`token`, `passphrase`, ...) are removed before the payload is stored.

> TradingView: webhooks need a paid TradingView plan. If you cannot use webhooks, the optional
> chart-polling source (FR-M2-08) can read indicator values through a chart bridge instead.

## Payload (TradingView alerts, generic clients and MQL5 share one vocabulary)

| Field | Aliases | Required | Notes |
|---|---|---|---|
| `strategy` | `strategy_id`, `strategy_name` | yes | Strategy id (UUID) or its unique name |
| `ticker` | `instrument`, `symbol` | yes | Any spelling the instrument master knows: `OANDA:XAUUSD`, `XAUUSDm`, `BTCUSDT.P`, `GOLD` |
| `interval` | `timeframe`, `tf` | yes | TradingView values (`15`, `60`, `D`) or `M15`, `H1`, `D1` |
| `action` | `direction`, `side` | no | `buy`/`long`/`enter long`, `sell`/`short`/`enter short`; omitted = setup alert with no direction |
| `time` | `bar_time`, `timestamp` | no | ISO-8601 or epoch seconds/ms. Floored to the timeframe. Missing = receipt time (flagged `bar_time_derived`) |

Exit-type actions (`close`, `exit`, `flat`, ...) are **acknowledged but not processed** (`200`,
`outcome: "ignored"`, `reason: "unsupported_action:close"`): v1 opens positions only through the risk engine.

The strategy must trade the same instrument and timeframe as the alert (`422 instrument_mismatch` /
`timeframe_mismatch` otherwise).

### TradingView alert message template
```json
{
  "strategy": "gold-sweep",
  "ticker": "{{exchange}}:{{ticker}}",
  "interval": "{{interval}}",
  "action": "{{strategy.order.action}}",
  "time": "{{timenow}}",
  "token": "PASTE_THE_SECRET_HERE"
}
```
Webhook URL: `https://<your-host>/api/v1/webhooks/<credential_id>`. For an indicator alert (not a strategy),
replace the `action` line with a literal `"action": "buy"` per alert.

### Generic client
```bash
curl -X POST "$HOST/api/v1/webhooks/$CRED" -H "X-Hnyzon-Token: $SECRET" -H "Content-Type: application/json" \
  -d '{"strategy":"gold-sweep","instrument":"XAUUSD","timeframe":"M15","direction":"buy","bar_time":"2026-01-05T09:00:00Z"}'
```

### MQL5 EA (`hmac` mode) - `WebRequest`
Allow the URL in *Tools > Options > Expert Advisors > Allow WebRequest for listed URL*.
```mql5
string Hmac(string key, string message) { /* use a SHA-256 HMAC implementation, e.g. CryptEncode(CRYPT_HASH_SHA256, ...) */ }

bool SendSignal(string host, string cred, string secret, string strategy, string dir) {
   string body = StringFormat("{\"strategy\":\"%s\",\"instrument\":\"%s\",\"timeframe\":\"M15\",\"direction\":\"%s\",\"bar_time\":%d}",
                              strategy, _Symbol, dir, (long)iTime(_Symbol, PERIOD_M15, 0));
   long ts = (long)TimeGMT();
   string sig = "sha256=" + Hmac(secret, IntegerToString(ts) + "." + body);
   string headers = "Content-Type: application/json\r\nX-Hnyzon-Timestamp: " + IntegerToString(ts) +
                    "\r\nX-Hnyzon-Signature: " + sig + "\r\n";
   char post[], result[]; StringToCharArray(body, post, 0, StringLen(body));
   string res_headers;
   int code = WebRequest("POST", host + "/api/v1/webhooks/" + cred, headers, 5000, post, result, res_headers);
   return code == 202 || code == 200;
}
```
For a quick start, `token` mode only needs the header `X-Hnyzon-Token: <secret>` and no HMAC code.
Python equivalent of the signature: `hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()`.

## Responses

| HTTP | `outcome` / code | Meaning |
|---|---|---|
| 202 | `accepted` / `queued` | Stored; processing happens asynchronously (the ack never waits for an LLM). `queued` = over budget, `reason` says which limit and when it clears |
| 200 | `deduplicated` | Same strategy+instrument+direction+bar already seen; returns the original `trigger_id` and `duplicate_count` |
| 200 | `blocked` | Stored but not processed, with a reason (`strategy_state:draft`, `market_closed:weekend`, ...) |
| 200 | `ignored` | Valid but unsupported action (exit/close) |
| 401 | `unauthorized` | Any authentication failure (uniform) |
| 413 | `payload_too_large` | Body over the limit |
| 422 | `trigger_rejected` / `validation_error` | Unusable payload; `error.reason` names the problem (`unknown_instrument`, `invalid_json`, ...) |
| 429 | `rate_limited` | `error.scope` (`ip` or `tenant`), `error.limit`, `error.retry_after` and the `Retry-After` header |

Limits (defaults): 60 requests/min per tenant, 120/min per source IP, 64 KiB body.
