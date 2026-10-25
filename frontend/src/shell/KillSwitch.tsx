import { useState } from "react";
import { api, errorText } from "../api/client";
import { ConfirmDialog } from "../ui/ConfirmDialog";
import { Dialog } from "../ui/Dialog";
import { useToast } from "../ui/Toast";
import { useShell } from "./context";

interface Sweep {
  engaged: boolean;
  closed: string[];
  failed: { position: string; error: string }[];
  left_alone: string[];
  brokers_failed: string[];
  elapsed_seconds: number;
}

/** FR-M10-03: reachable from every page, typed confirmation, and a per-position result summary. */
export function KillSwitch() {
  const { overview, refresh } = useShell();
  const toast = useToast();
  const engaged = overview?.kill_switch.engaged ?? false;
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<Sweep | null>(null);

  async function engage() {
    setBusy(true);
    setError(null);
    try {
      const r = await api.post<Sweep>("/api/v1/kill-switch/engage", { reason: reason.trim(), confirm: "ENGAGE" });
      setResult(r);
      setOpen(false);
      setReason("");
      refresh();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  async function release() {
    setBusy(true);
    setError(null);
    try {
      await api.post("/api/v1/kill-switch/release", { confirm: "RELEASE" });
      toast("Kill switch released. New entries are allowed again.");
      setOpen(false);
      refresh();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button className={engaged ? "primary" : "danger"} onClick={() => setOpen(true)} aria-haspopup="dialog" data-testid="kill-switch-button">
        {engaged ? "Kill switch ENGAGED — release…" : "Kill switch"}
      </button>
      {engaged ? (
        <ConfirmDialog open={open} danger={false} title="Release the kill switch?" phrase="RELEASE" confirmLabel="Release" busy={busy} error={error} onCancel={() => setOpen(false)} onConfirm={release}>
          <p>
            Engaged by <strong>{overview?.kill_switch.by}</strong>: {overview?.kill_switch.reason}. Releasing lets strategies open new positions again. Positions closed by the sweep stay closed.
          </p>
        </ConfirmDialog>
      ) : (
        <ConfirmDialog open={open} title="Engage the kill switch?" phrase="ENGAGE" confirmLabel="Engage and close positions" busy={busy} disabled={reason.trim().length < 3} error={error} onCancel={() => setOpen(false)} onConfirm={engage}>
          <p>
            New entries stop <strong>immediately</strong>, then every position this platform opened is closed. Positions you opened yourself are not touched.
          </p>
          <label>
            Why? (kept in the audit log)
            <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. unexpected news, drill" aria-label="Reason for engaging the kill switch" />
          </label>
        </ConfirmDialog>
      )}
      <Dialog open={result !== null} title="Kill switch engaged" onClose={() => setResult(null)}>
        {result && (
          <div className="stack" data-testid="kill-switch-result">
            <p>
              Done in {result.elapsed_seconds}s. Closed <strong>{result.closed.length}</strong> position(s); <strong>{result.failed.length}</strong> failed; {result.left_alone.length} left alone (not opened by this platform).
            </p>
            {result.closed.length > 0 && <p>Closed: {result.closed.join(", ")}</p>}
            {result.failed.map((f) => (
              <p key={f.position} role="alert" className="badge bad">
                {f.position}: {f.error} — close it at the broker manually
              </p>
            ))}
            {result.brokers_failed.length > 0 && (
              <p role="alert" className="badge bad">
                Could not reach: {result.brokers_failed.join(", ")} — check those accounts at the broker.
              </p>
            )}
          </div>
        )}
      </Dialog>
    </>
  );
}
