# ADR 0009: Identity, roles and route authorisation

Status: accepted (Module 8)

## Context
Until Module 8 every action was `user:owner` and the multi-tenant mode simply refused to run. The platform now needs sign-in, roles, MFA before real money, and a way to guarantee that
adding an endpoint cannot silently skip the check.

## Decisions
1. **One interface, three providers.** `AuthProvider.authenticate(headers, cookies) -> Principal | None`. `NoAuth` (development and the demo), `LocalAuth` (self-host: scrypt passwords, TOTP,
   server-side revocable sessions, lock-out) and `JwtAuth` (RS256 tokens from a managed identity provider, verified against its JWKS). The managed provider owns passwords, OAuth and its own MFA;
   we only verify tokens (no `alg=none`, no HMAC with a public key, issuer / audience / expiry / key id checked, unknown key or unreachable JWKS fails closed).
2. **Authorisation is declared per route and enforced globally.** `app/api/security.POLICY` maps every `(method, path template)` to a permission or `PUBLIC`; one application-wide FastAPI dependency
   applies it. A route that is not in the table is refused (403 "no declared permission"). A test generates the full endpoint x role x MFA matrix from the OpenAPI document, so a new route fails CI until
   it is classified and the classification is exercised.
3. **Roles are least-privilege sets of permissions.** viewer = read; trader = read + trade + strategy/skill/rule/notification writes + engage the kill switch; owner = everything except the operator console;
   admin (platform operator) = read + console + audit, no trading or key powers. Releasing the kill switch, changing limits, writing secrets, linking brokers and promoting to live are owner powers.
4. **MFA gates only what is irreversible or privileged:** going live, managing users, erasing data. Engaging *and releasing* the kill switch, paper work and limit changes never depend on having a phone to hand.
5. **Sessions are cookies for browsers, bearer for tools.** `HttpOnly; SameSite=Strict` cookie, token stored only as a hash, 12 h expiry. There is still no CORS and every mutating route takes JSON; in addition a
   mutating request that carries a session and an `Origin` for another host is refused.
6. **The audit actor is an opaque user id.** So the append-only log holds no personal data that an erasure request could not remove. Support sessions add `(via admin:<id>)`.
7. **First owner needs a one-time setup code** (printed to the process output, or `HNYZON_SETUP_TOKEN`); an empty setting never means "no code".
8. **Tenant comes from the verified principal** when auth is on; with `auth_mode=none` it is the default tenant. `LIVE` and multi-tenant refuse `none` at start-up.

## Consequences
* Adding a route means adding one line to `POLICY`; forgetting is caught by tests and fails closed at run time.
* Impersonation is a consent grant plus a read-only session capped at viewer, not a role switch.
* Managed-identity deployments must map the token's tenant and role claims; the resolver hook (`resolve_tenant`) is the seam.
