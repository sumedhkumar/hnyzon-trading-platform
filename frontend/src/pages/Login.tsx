import { CheckCircle2 } from "lucide-react";
import { useState, type FormEvent } from "react";
import { errorText } from "../api/client";
import { useAuth } from "../api/auth";
import { Orb } from "../ui/Orb";

/** Sign in, or create the first owner account (needs the one-time setup code printed by the server). */
export default function Login() {
  const { status, login, setup } = useAuth();
  const first = status?.setup_required ?? false;
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [setupCode, setSetupCode] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      if (first) await setup(email, password, setupCode);
      else await login(email, password, code || undefined);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main id="main" className="login" tabIndex={-1}>
      <section className="login-art" aria-label="About Hnyzon">
        <Orb />
        <div className="brand">
          <svg className="brand-mark" viewBox="0 0 34 34" aria-hidden="true" focusable="false">
            <rect width="34" height="34" rx="10" fill="#f6c453" />
            <path d="M7 24.5h20" stroke="#1a1203" strokeOpacity="0.45" strokeWidth="1.6" strokeLinecap="round" />
            <path d="M8.5 21 14 14.5l4.2 3.6L26 9.5" fill="none" stroke="#1a1203" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
          <span>Hnyzon</span>
        </div>
        <div>
          <p className="eyebrow">AI-assisted trading desk</p>
          <p className="login-lead">Your rules propose. The risk engine decides.</p>
          <ul>
            <li>
              <CheckCircle2 size={18} aria-hidden /> Every decision keeps its reason chain, measured against a plain-rules baseline.
            </li>
            <li>
              <CheckCircle2 size={18} aria-hidden /> Paper first. Live trading stays off until the evidence and the paperwork are in place.
            </li>
            <li>
              <CheckCircle2 size={18} aria-hidden /> A kill switch on every page, and keys that can trade but never withdraw.
            </li>
          </ul>
        </div>
        <p className="muted">Hnyzon is automation software, not investment advice.</p>
      </section>
      <div className="login-panel">
      <form className="card stack" data-tilt onSubmit={(e) => void submit(e)} aria-labelledby="login-h">
        <h1 id="login-h">{first ? "Create the owner account" : "Sign in to Hnyzon"}</h1>
        {first && (
          <p className="muted">
            This is the first run. Enter the setup code printed in the server log (or set as <code>HNYZON_SETUP_TOKEN</code>) to create the owner account.
          </p>
        )}
        {status?.environment === "LIVE" && (
          <p className="badge bad" role="status">
            LIVE environment
          </p>
        )}
        <label>
          E-mail
          <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="username" required />
        </label>
        <label>
          Password
          <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete={first ? "new-password" : "current-password"} minLength={first ? 12 : undefined} required />
          {first && <span className="field-hint">At least 12 characters.</span>}
        </label>
        {first ? (
          <label>
            Setup code
            <input value={setupCode} onChange={(e) => setSetupCode(e.target.value)} autoComplete="off" required />
          </label>
        ) : (
          <label>
            Authenticator code <span className="muted">(only if you enabled two-factor)</span>
            <input value={code} onChange={(e) => setCode(e.target.value)} inputMode="numeric" autoComplete="one-time-code" maxLength={6} />
          </label>
        )}
        {error && (
          <p role="alert" className="badge bad">
            {error}
          </p>
        )}
        <button className="primary" type="submit" disabled={busy}>
          {first ? "Create account" : "Sign in"}
        </button>
        <p className="muted">Hnyzon is automation software, not investment advice.</p>
      </form>
      </div>
    </main>
  );
}
