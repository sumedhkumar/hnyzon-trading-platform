import type { DecisionDetail } from "../api/types";

/** FR-M10-02: execution is an explicit act, and a disabled button always says why. */
export function ExecuteButton({ decision, busy, onExecute }: { decision: Pick<DecisionDetail, "execute" | "status_label">; busy?: boolean; onExecute: () => void }) {
  const { can_execute: can, reasons } = decision.execute;
  return (
    <div>
      <button className="primary" disabled={!can || busy} onClick={onExecute} aria-describedby="execute-reasons">
        {busy ? "Sending…" : "Execute this trade"}
      </button>
      <div id="execute-reasons" aria-live="polite">
        {!can &&
          reasons.map((r) => (
            <span key={r} className="reason">
              Not available: {r}.
            </span>
          ))}
        {can && <span className="reason">You are confirming one order. The risk engine and the broker pre-flight run again before anything is sent.</span>}
      </div>
    </div>
  );
}
