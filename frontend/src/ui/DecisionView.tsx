import { useState } from "react";
import { api, errorText } from "../api/client";
import { useLoad } from "../api/hooks";
import type { DecisionDetail } from "../api/types";
import { useShell } from "../shell/context";
import { Badge } from "./Badge";
import { ExecuteButton } from "./ExecuteButton";
import { ErrorBox, Loading } from "./States";
import { ReplayDrawer } from "./ReplayDrawer";
import { calibrationTone, num, signed, statusTone, time } from "./format";
import { useToast } from "./Toast";

/** One decision, fully explained (FR-M10-01): verdict, reason chain, provenance-tagged claims, risk, confidence + calibration. */
export function DecisionView({ id, onChanged }: { id: string; onChanged?: () => void }) {
  const { data: d, error, loading, reload } = useLoad<DecisionDetail>((s) => api.get(`/api/v1/decisions/${id}`, s), [id]);
  const { refresh } = useShell();
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [replay, setReplay] = useState(false);

  if (loading && !d) return <Loading what="Loading decision" />;
  if (error && !d) return <ErrorBox error={error} onRetry={reload} />;
  if (!d) return null;

  async function act(kind: "confirm" | "reject") {
    setBusy(true);
    try {
      await api.post(`/api/v1/decisions/${id}/${kind}`, {});
      toast(kind === "confirm" ? "Order sent." : "Decision rejected. Nothing was sent.");
      reload();
      refresh();
      onChanged?.();
    } catch (e) {
      toast(errorText(e), "bad");
      reload();
    } finally {
      setBusy(false);
    }
  }

  return (
    <article className="stack" aria-label={`Decision ${d.instrument ?? ""}`}>
      <div className="row">
        <h2 style={{ margin: 0 }}>
          {d.instrument} {d.timeframe} {d.direction ?? "setup"}
        </h2>
        <Badge tone={statusTone(d.status)}>{d.status_label}</Badge>
        {d.cached_judgment && <Badge tone="info" title="Replayed from the response cache, not a fresh model call">cached judgment</Badge>}
        {d.ai_reviewed === false && <Badge tone="warn">not AI-reviewed</Badge>}
        <span className="muted right">{time(d.created_at)}</span>
      </div>

      <section className="card" aria-label="Confidence">
        <h3>Confidence</h3>
        <div className="row">
          <strong style={{ fontSize: "1.4rem" }}>{d.confidence.value ?? "—"}</strong>
          <Badge tone={calibrationTone(d.confidence.calibration_status)}>{d.confidence.calibration_status === "calibrated" ? "calibrated" : "not calibrated"}</Badge>
          {d.confidence.samples > 0 && <span className="muted">ECE {num(d.confidence.ece, 3)} over {d.confidence.samples} trades</span>}
        </div>
        <p className="muted">{d.confidence.note}</p>
      </section>

      <section className="card" aria-label="Verdict">
        <h3>Verdict</h3>
        <p>{d.verdict.thesis ?? d.block_reason ?? "No verdict."}</p>
        {d.verdict.invalidation && (
          <p>
            <strong>Invalidation:</strong> {d.verdict.invalidation}
          </p>
        )}
        {d.verdict.risk_notes && (
          <p>
            <strong>Risk notes:</strong> {d.verdict.risk_notes}
          </p>
        )}
        {d.verdict.advisory_levels && Object.values(d.verdict.advisory_levels).some(Boolean) && (
          <p className="muted">Levels suggested by the AI are advisory only; the risk engine sets the real stop and target.</p>
        )}
      </section>

      <section className="card" aria-label="Analysts">
        <h3>What the analysts said</h3>
        <div className="grid cols-2">
          {d.analysts.map((a) => (
            <div key={a.agent}>
              <strong>{a.agent}</strong> {a.failed ? <Badge tone="bad">failed</Badge> : a.bias && <Badge>{a.bias}</Badge>}
              <p className="muted">{a.failed ? a.error : a.headline}</p>
              <ul style={{ paddingLeft: "1.1rem", margin: 0 }}>
                {(a.claims ?? []).map((c) => (
                  <li key={c.text}>
                    <span className={`tag ${c.provenance}`}>{c.provenance === "live" ? "measured" : "model reasoning"}</span>
                    {c.text}
                  </li>
                ))}
              </ul>
            </div>
          ))}
          {d.analysts.length === 0 && <p className="muted">No analyst ran for this decision.</p>}
        </div>
      </section>

      <section className="card" aria-label="Risk engine">
        <h3>Risk engine (no AI)</h3>
        {d.risk ? (
          <>
            <p>
              <Badge tone={d.risk.action === "veto" ? "bad" : d.risk.action === "reduce" ? "warn" : "ok"}>{d.risk.action}</Badge> size {d.risk.size}
              {d.risk.sl && <> · stop {d.risk.sl}</>}
              {d.risk.tp && <> · target {d.risk.tp}</>}
              {d.risk.risk_amount && <> · risking {num(d.risk.risk_amount)}</>}
            </p>
            <ul className="checks">
              {d.risk.reasons
                .filter((r) => r.outcome !== "pass" || d.risk?.action === "veto")
                .map((r) => (
                  <li key={r.rule}>
                    <Badge tone={r.outcome === "veto" ? "bad" : r.outcome === "reduce" ? "warn" : "neutral"}>{r.outcome}</Badge>
                    <span>
                      <strong>{r.rule}</strong>: {r.detail}
                    </span>
                  </li>
                ))}
            </ul>
          </>
        ) : (
          <p className="muted">No risk assessment (the signal did not get that far).</p>
        )}
      </section>

      <section className="card" aria-label="Reason chain">
        <div className="row">
          <h3 style={{ margin: 0 }}>Reason chain</h3>
          <button className="right" onClick={() => setReplay(true)}>
            Replay this decision
          </button>
        </div>
        <ol className="timeline" style={{ marginTop: "0.6rem" }}>
          {d.reason_chain.map((line, i) => (
            <li key={i}>
              <span className="tag">{line.stage}</span>
              {line.text}
            </li>
          ))}
        </ol>
      </section>

      {d.execution && (
        <section className="card" aria-label="Execution">
          <h3>Execution</h3>
          <p>
            {d.execution.side} {d.execution.qty} on {d.execution.venue} ({d.execution.environment}) — position {d.execution.position?.status ?? "n/a"}
            {d.execution.position?.close_reason && ` (${d.execution.position.close_reason})`}
          </p>
          {d.outcome && (
            <p>
              Outcome: <Badge tone={d.outcome.result === "win" ? "ok" : d.outcome.result === "loss" ? "bad" : "neutral"}>{d.outcome.result}</Badge> {signed(d.outcome.r_multiple)} R, P&amp;L {signed(d.outcome.pnl)}
            </p>
          )}
        </section>
      )}

      <section className="card" aria-label="Provenance of this decision">
        <h3>Versions and cost</h3>
        <p className="muted mono">
          prompt {d.prompt_version ?? "—"} · model {d.model_id ?? "—"} · context {d.context_hash?.slice(0, 12) ?? "—"} · skills {d.skills.map((s) => `${s.slug}@${s.version}`).join(", ") || "none"}
          {d.cost && <> · {d.cost.calls} model calls, ${d.cost.usd}</>}
        </p>
      </section>

      <section className="card" aria-label="Your decision">
        <h3>Your decision</h3>
        {d.action ? (
          <p>
            {d.action.action === "approved" ? "Approved" : "Rejected"} by {d.action.actor} at {time(d.action.at)}.
          </p>
        ) : (
          <div className="row" style={{ alignItems: "flex-start" }}>
            <ExecuteButton decision={d} busy={busy} onExecute={() => void act("confirm")} />
            {d.status === "awaiting_confirmation" && (
              <button disabled={busy} onClick={() => void act("reject")}>
                Reject
              </button>
            )}
          </div>
        )}
        {d.action && d.execute.reasons.length > 0 && <span className="reason">{d.execute.reasons[0]}</span>}
      </section>
      <ReplayDrawer decisionId={id} open={replay} onClose={() => setReplay(false)} />
    </article>
  );
}
