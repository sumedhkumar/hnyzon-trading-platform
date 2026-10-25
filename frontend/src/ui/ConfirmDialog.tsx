import { useState, type ReactNode } from "react";
import { Dialog } from "./Dialog";

/** A destructive or irreversible action behind a typed word, so it cannot be done by a stray click or key press. */
export function ConfirmDialog({
  open,
  title,
  phrase,
  confirmLabel,
  onCancel,
  onConfirm,
  children,
  danger = true,
  busy = false,
  disabled = false,
  error,
}: {
  open: boolean;
  title: string;
  phrase: string;
  confirmLabel: string;
  onCancel: () => void;
  onConfirm: () => void;
  children?: ReactNode;
  danger?: boolean;
  busy?: boolean;
  disabled?: boolean; // extra reason the action is not ready yet (e.g. a required field is empty)
  error?: string | null;
}) {
  const [typed, setTyped] = useState("");
  const ready = typed.trim() === phrase;
  return (
    <Dialog
      open={open}
      title={title}
      onClose={() => {
        setTyped("");
        onCancel();
      }}
    >
      {children}
      <label>
        Type <code>{phrase}</code> to continue
        <input value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" spellCheck={false} aria-label={`Type ${phrase} to confirm`} />
      </label>
      {error && (
        <p role="alert" className="badge bad">
          {error}
        </p>
      )}
      <div className="row">
        <button className={danger ? "danger" : "primary"} disabled={!ready || busy || disabled} onClick={onConfirm}>
          {busy ? "Working…" : confirmLabel}
        </button>
        <button onClick={onCancel}>Cancel</button>
      </div>
      {!ready && <span className="reason">The button unlocks when the word matches exactly.</span>}
    </Dialog>
  );
}
