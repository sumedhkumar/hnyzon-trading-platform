# ADR 0006: Two webhook authentication modes and uniform failures

* Status: accepted
* Context: FR-M2-02 asks for per-tenant secret + HMAC/token validation. TradingView alerts cannot compute an
  HMAC or set custom headers, so a signature-only scheme would exclude the main trigger source; MQL5 EAs can sign.
* Decision: per-credential mode. `token`: shared secret in a header, the query string or a JSON field, compared
  in constant time (both sides SHA-256 hashed first). `hmac`: `X-Hnyzon-Timestamp` + `X-Hnyzon-Signature:
  sha256=HMAC(secret, "<ts>." + body)`, +/- 300 s window, each signature accepted once (nonce in the KV store).
  Credential ids are `whk_<tenant uuid hex>_<random>` so the tenant is known *before* the first RLS-scoped lookup.
  Secrets live in the key vault (`LocalEncryptedVault`, Fernet) and are shown once; the DB stores a reference.
* Failure behaviour: every authentication failure is the same generic 401; reasons go to logs/metrics. Per-IP rate
  limiting runs *before* authentication (guessing floods), per-tenant limiting after (known tenant).
* Trade-offs: token mode is replayable if the URL/body leaks (TradingView messages and URLs end up in alert
  logs); mitigations are rotation, per-credential revocation, HTTPS only, and `hmac` mode wherever the client can
  sign. The query-string token can appear in proxy logs: prefer the header or body field when possible.
