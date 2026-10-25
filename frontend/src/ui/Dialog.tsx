import { useEffect, useRef, type ReactNode } from "react";

/** Native <dialog>: focus is trapped, Escape closes, focus returns to the opener — accessibility without a library. */
export function Dialog({ open, onClose, title, children, drawer = false, label }: { open: boolean; onClose: () => void; title: string; children: ReactNode; drawer?: boolean; label?: string }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open && !el.open) el.showModal();
    if (!open && el.open) el.close();
  }, [open]);
  return (
    <dialog ref={ref} className={drawer ? "drawer" : undefined} aria-label={label ?? title} onClose={onClose} onClick={(e) => e.target === ref.current && onClose()}>
      {open && (
        <div>
          <div className="row">
            <h2 style={{ margin: 0 }}>{title}</h2>
            <button className="right" onClick={onClose} aria-label="Close dialog">
              Close
            </button>
          </div>
          <div className="stack" style={{ marginTop: "0.75rem" }}>
            {children}
          </div>
        </div>
      )}
    </dialog>
  );
}
