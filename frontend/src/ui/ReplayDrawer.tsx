import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useLoad } from "../api/hooks";
import type { ReplayStage } from "../api/types";
import { Dialog } from "./Dialog";
import { ErrorBox, Loading } from "./States";

/** FR-M10-08: step through trigger -> data -> context -> analysts -> judge -> risk -> executor with what each stage saw and produced. */
export function ReplayDrawer({ decisionId, open, onClose }: { decisionId: string; open: boolean; onClose: () => void }) {
  const { data, error, loading, reload } = useLoad<{ stages: ReplayStage[] }>((s) => (open ? api.get(`/api/v1/decisions/${decisionId}/replay`, s) : Promise.resolve({ stages: [] })), [decisionId, open]);
  const [step, setStep] = useState(0);
  const [playing, setPlaying] = useState(false);
  const reduced = useReducedMotion();
  const stages = data?.stages ?? [];

  useEffect(() => {
    if (!open) {
      setStep(0);
      setPlaying(false);
    }
  }, [open]);
  useEffect(() => {
    if (!playing) return;
    if (step >= stages.length - 1) {
      setPlaying(false);
      return;
    }
    const id = window.setTimeout(() => setStep((s) => s + 1), reduced ? 0 : 1100);
    return () => window.clearTimeout(id);
  }, [playing, step, stages.length, reduced]);

  const current = stages[step];
  return (
    <Dialog open={open} onClose={onClose} title="Decision replay" drawer>
      {loading && stages.length === 0 && <Loading what="Loading replay" />}
      {error && <ErrorBox error={error} onRetry={reload} />}
      {stages.length > 0 && (
        <>
          <ol className="row" style={{ listStyle: "none", padding: 0 }} aria-label="Stages">
            {stages.map((s, i) => (
              <li key={s.stage}>
                <button className={i === step ? "primary" : undefined} aria-current={i === step ? "step" : undefined} onClick={() => setStep(i)}>
                  {i + 1}. {s.title}
                </button>
              </li>
            ))}
          </ol>
          <div className="row">
            <button onClick={() => setStep(Math.max(0, step - 1))} disabled={step === 0}>
              Previous
            </button>
            <button onClick={() => setStep(Math.min(stages.length - 1, step + 1))} disabled={step >= stages.length - 1}>
              Next
            </button>
            <button onClick={() => { setStep(0); setPlaying(true); }}>Play</button>
          </div>
          <AnimatePresence mode="wait">
            {current && (
              <motion.section key={current.stage} className="card" initial={reduced ? false : { opacity: 0, x: 24 }} animate={{ opacity: 1, x: 0 }} exit={reduced ? undefined : { opacity: 0, x: -24 }} transition={{ duration: reduced ? 0 : 0.25 }} aria-live="polite" aria-label={current.title}>
                <h3>{current.title}</h3>
                <h4 className="muted" style={{ margin: "0.4rem 0 0.2rem" }}>What it saw</h4>
                <pre className="code">{JSON.stringify(current.saw, null, 2)}</pre>
                <h4 className="muted" style={{ margin: "0.4rem 0 0.2rem" }}>What it produced</h4>
                {current.produced.length === 0 ? <p className="muted">Nothing recorded.</p> : <ul>{current.produced.map((p, i) => <li key={i}>{p}</li>)}</ul>}
              </motion.section>
            )}
          </AnimatePresence>
        </>
      )}
    </Dialog>
  );
}
