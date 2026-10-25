import { AlertTriangle, ArrowDownRight, ArrowUpRight, CheckCircle2, CircleHelp, XCircle } from "lucide-react";
import type { CSSProperties } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { useLoad } from "../api/hooks";
import { useShell } from "../shell/context";
import { Badge } from "../ui/Badge";
import { Orb } from "../ui/Orb";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { calibrationTone, num, signed, statusTone, time } from "../ui/format";

function CheckIcon({ ok }: { ok: boolean | null }) {
  if (ok === true) return <CheckCircle2 size={18} color="var(--ok)" aria-label="OK" />;
  if (ok === false) return <XCircle size={18} color="var(--bad)" aria-label="Problem" />;
  return <CircleHelp size={18} color="var(--warn)" aria-label="Unknown" />;
}

function Direction({ value }: { value: string | null }) {
  if (value !== "buy" && value !== "sell") return <>{value ?? ""}</>;
  const Icon = value === "buy" ? ArrowUpRight : ArrowDownRight;
  return (
    <span className={`dir ${value}`}>
      <Icon size={15} aria-hidden /> {value}
    </span>
  );
}

/** The share of safety checks that pass, as a ring. The headline next to it carries the same information in words. */
function Ring({ passed, total, tone }: { passed: number; total: number; tone: "ok" | "attention" | "blocked" }) {
  const c = 2 * Math.PI * 46;
  const share = total === 0 ? 0 : passed / total;
  const colour = tone === "ok" ? "var(--ok)" : tone === "attention" ? "var(--warn)" : "var(--bad)";
  return (
    <div className="ring" aria-hidden="true" style={{ "--ring": colour } as CSSProperties}>
      <svg viewBox="0 0 112 112">
        <circle className="track" cx="56" cy="56" r="46" />
        <circle className="value" cx="56" cy="56" r="46" style={{ "--c": c.toFixed(2), "--off": (c * (1 - share)).toFixed(2) } as CSSProperties} />
      </svg>
      <div className="num">
        <span>
          {passed}/{total}
          <small>pass</small>
        </span>
      </div>
    </div>
  );
}

interface Guide {
  steps: { id: string; label: string; done: boolean; detail: string; required: boolean }[];
  complete: boolean;
  live_trading_off: boolean;
  live_note: string;
}

/** The first-run guide: shown until the required steps are done, never offers a way to turn real money on. */
function GettingStarted() {
  const { data } = useLoad<Guide>((s) => api.get("/api/v1/onboarding", s));
  if (!data || data.complete) return null;
  const done = data.steps.filter((s) => s.done).length;
  return (
    <section className="card" aria-label="Getting started" data-testid="getting-started">
      <div className="row">
        <h2 style={{ margin: 0 }}>Getting started</h2>
        <span className="muted right mono">
          {done} of {data.steps.length} done
        </span>
      </div>
      <div className="progress" style={{ margin: "0.7rem 0" }} aria-hidden>
        <i style={{ width: `${(100 * done) / Math.max(1, data.steps.length)}%` }} />
      </div>
      <p className="muted">{data.live_note}</p>
      <ul className="checks">
        {data.steps.map((s) => (
          <li key={s.id}>
            <CheckIcon ok={s.done ? true : s.required ? false : null} />
            <span>
              <strong>{s.label}</strong>
              {s.required ? "" : " (optional for now)"} — {s.done ? "done" : s.detail}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Built around three questions answered in ten seconds: is it safe? what did it decide? why? */
export default function Overview() {
  const { overview: o, error } = useShell();
  if (!o) return error ? <ErrorBox error={error} /> : <Loading what="Loading overview" />;
  const latest = o.recent_decisions[0];
  const result = Number(o.today.pnl_r);
  const tone = result > 0 ? "pos" : result < 0 ? "neg" : "";
  const top = Math.max(1, o.today.decisions);
  const funnel = [
    { label: "Decisions", n: o.today.decisions },
    { label: "Taken", n: o.today.taken },
    { label: "Executed", n: o.today.executed },
    { label: "Vetoed", n: o.today.vetoed },
  ];
  const passed = o.safety.checks.filter((c) => c.ok === true).length;
  return (
    <div className="stack">
      <div className="page-head">
        <h1>Overview</h1>
        <p className="muted">Safety first, then what the system decided today and why.</p>
      </div>
      <GettingStarted />

      <section aria-labelledby="safe-h" className="stack">
        <div className="section-head">
          <h2 id="safe-h">1. Is the system safe?</h2>
        </div>
        <div className="bento">
          <div className="card safety span-4" data-tilt>
            <Ring passed={passed} total={o.safety.checks.length} tone={o.safety.level} />
            <div className={`banner ${o.safety.level}`} role="status" data-testid="safety-banner">
              {o.safety.level === "ok" ? <CheckCircle2 aria-hidden /> : <AlertTriangle aria-hidden />}
              <div>
                <strong>{o.safety.headline}</strong>
              </div>
            </div>
          </div>
          <div className="check-grid span-8">
            {o.safety.checks.map((c) => (
              <div className="check-tile" key={c.id} data-testid={`check-${c.id}`}>
                <CheckIcon ok={c.ok} />
                <span>
                  <strong>{c.label}</strong>
                  <span className="reason">{c.detail}</span>
                </span>
              </div>
            ))}
          </div>
        </div>
      </section>

      <section aria-labelledby="decided-h" className="stack">
        <div className="section-head">
          <h2 id="decided-h">2. What did it decide?</h2>
        </div>
        {o.pending_approvals.length > 0 && (
          <div className="banner attention" role="status" data-testid="pending-banner">
            <strong>{o.pending_approvals.length} decision(s) waiting for you.</strong>
            <Link to={`/decisions/${o.pending_approvals[0]}`}>Review the first one</Link>
          </div>
        )}
        <div className="bento">
          <div className="card hero span-7" aria-label="Today" data-tilt>
            <Orb />
            <span className="eyebrow">Today&apos;s result</span>
            <p className={`hero-figure ${tone}`}>
              {signed(o.today.pnl_r)}
              <small>R</small>
            </p>
            <div className="hero-meta">
              <span>
                <strong>{o.today.open_positions}</strong> open
              </span>
              <span>
                model cost <strong>${num(o.today.llm_usd, 2)}</strong>
              </span>
            </div>
          </div>
          <div className="card span-5">
            <h3>Decisions today</h3>
            <ul className="funnel" aria-label="Decisions today">
              {funnel.map((f) => (
                <li key={f.label}>
                  <span className="muted">{f.label}</span>
                  <span className="bar" aria-hidden>
                    <i style={{ width: `${Math.min(100, (100 * f.n) / top)}%`, opacity: f.n === 0 ? 0.25 : 1 }} />
                  </span>
                  <span className="n">{f.n}</span>
                </li>
              ))}
            </ul>
          </div>
        </div>
        {o.calibration.length > 0 && (
          <div className="grid cols-3">
            {o.calibration.map((c) => (
              <div className="card kpi" key={c.strategy} data-tilt>
                <h3>{c.strategy}</h3>
                <p className="row" style={{ margin: 0 }}>
                  <Badge>{c.state}</Badge> <Badge tone={calibrationTone(c.status)}>{c.status === "calibrated" ? "calibrated" : "not calibrated"}</Badge>
                </p>
                <p className="muted" style={{ margin: 0 }}>
                  <span className="mono">{c.samples}</span> closed trades measured
                </p>
              </div>
            ))}
          </div>
        )}
        <div className="card table-wrap">
          {o.recent_decisions.length === 0 ? (
            <Empty>No decisions yet today. Send a signal from the AI Desk or a TradingView alert.</Empty>
          ) : (
            <table>
              <caption className="sr-only">Recent decisions</caption>
              <thead>
                <tr>
                  <th scope="col">Time</th>
                  <th scope="col">Instrument</th>
                  <th scope="col">Result</th>
                  <th scope="col">Confidence</th>
                  <th scope="col">Headline</th>
                </tr>
              </thead>
              <tbody>
                {o.recent_decisions.map((d) => (
                  <tr key={d.id}>
                    <td className="muted">{time(d.created_at)}</td>
                    <td>
                      <Link to={`/decisions/${d.id}`}>
                        {d.instrument} <Direction value={d.direction} />
                      </Link>
                    </td>
                    <td>
                      <Badge tone={statusTone(d.status)}>{d.status_label}</Badge>
                    </td>
                    <td className="mono">{d.confidence ?? "—"}</td>
                    <td>{d.headline}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </section>

      <div className="bento">
        <section aria-labelledby="why-h" className="stack span-5">
          <div className="section-head">
            <h2 id="why-h">3. Why?</h2>
          </div>
          <div className="card">
            {latest ? (
              <>
                <p>
                  <strong>
                    {latest.instrument} {latest.direction ?? ""}
                  </strong>{" "}
                  — {latest.status_label}.
                </p>
                <p>{latest.headline || "No explanation was recorded."}</p>
                <Link to={`/decisions/${latest.id}`}>See the full reason chain, the analysts and the risk checks</Link>
              </>
            ) : (
              <p className="muted">Every decision shows its reason chain, what was measured versus inferred, and the risk checks. They appear here once there is one.</p>
            )}
          </div>
        </section>

        <section aria-labelledby="where-h" className="stack span-7">
          <div className="section-head">
            <h2 id="where-h">Where the system runs</h2>
          </div>
          <div className="grid cols-2">
            <div className="card">
              <h3>Broker accounts</h3>
              <ul className="checks">
                {o.brokers.map((b) => (
                  <li key={b.key}>
                    <CheckIcon ok={b.connected} />
                    <span>
                      <strong>{b.label || b.key}</strong> <Badge>{b.environment}</Badge> — {b.detail}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
            <div className="card">
              <h3>Background services</h3>
              {o.services.length === 0 ? (
                <p className="muted">Background services are not running in this process.</p>
              ) : (
                <ul className="checks">
                  {o.services.map((s) => (
                    <li key={s.name}>
                      <CheckIcon ok={s.state === "running"} />
                      <span>{s.detail}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
