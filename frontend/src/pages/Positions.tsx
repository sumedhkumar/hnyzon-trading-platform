import { useState } from "react";
import { Link } from "react-router-dom";
import { api, errorText, query } from "../api/client";
import { useEvents, useLoad } from "../api/hooks";
import type { PositionRow } from "../api/types";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { useToast } from "../ui/Toast";
import { num, signed, time } from "../ui/format";

interface OrderRow {
  intent_id: string;
  decision_id: string;
  instrument: string;
  venue: string;
  environment: string;
  side: string;
  qty: string;
  state: string;
  filled_qty: string;
  reject_reason: string | null;
  created_at: string;
}
interface Positions {
  items: PositionRow[];
  untracked: { venue_position_id: string; broker: string; instrument: string; side: string; qty: string; entry_price: string; unrealized_pnl: string; note: string }[];
  unreachable_brokers: string[];
  reconciliation: { clean: boolean | null; checked_at: string | null } | null;
}

export default function Positions() {
  const toast = useToast();
  const [status, setStatus] = useState<"open" | "closed" | "all">("open");
  const pos = useLoad<Positions>((s) => api.get(`/api/v1/positions${query({ status })}`, s), [status], 8000);
  const orders = useLoad<{ items: OrderRow[] }>((s) => api.get("/api/v1/orders", s), [], 15000);
  const [busy, setBusy] = useState<string | null>(null);
  useEvents(() => {
    pos.reload();
    orders.reload();
  }, ["order", "decision"]);

  async function close(p: PositionRow) {
    if (!window.confirm(`Close ${p.side} ${p.qty} ${p.instrument} now?`)) return;
    setBusy(p.id);
    try {
      await api.post(`/api/v1/positions/${p.id}/close`, { reason: "manual" });
      toast(`Closed ${p.instrument}.`);
      pos.reload();
    } catch (e) {
      toast(errorText(e), "bad");
    } finally {
      setBusy(null);
    }
  }
  async function reconcile() {
    try {
      const r = await api.post<{ clean: boolean; mismatches: { kind: string; detail: string }[] }>("/api/v1/reconciliation/run", {});
      toast(r.clean ? "Reconciliation is clean." : `${r.mismatches.length} mismatch(es): ${r.mismatches.map((m) => m.detail).join("; ")}`, r.clean ? "ok" : "bad");
      pos.reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }

  return (
    <div className="stack">
      <h1>Positions and orders</h1>
      <div className="row">
        <label className="inline">
          Show
          <select value={status} onChange={(e) => setStatus(e.target.value as typeof status)}>
            <option value="open">open</option>
            <option value="closed">closed</option>
            <option value="all">all</option>
          </select>
        </label>
        <button onClick={() => void reconcile()}>Reconcile now</button>
        {pos.data?.reconciliation && (
          <Badge tone={pos.data.reconciliation.clean ? "ok" : pos.data.reconciliation.clean === false ? "bad" : "neutral"}>
            reconciliation: {pos.data.reconciliation.clean === null ? "not run" : pos.data.reconciliation.clean ? "clean" : "mismatches"}
          </Badge>
        )}
      </div>
      {pos.error && <ErrorBox error={pos.error} onRetry={pos.reload} />}
      {pos.data?.unreachable_brokers.map((b) => (
        <div key={b} role="alert" className="banner blocked">
          Cannot reach {b}. Positions on that account may be missing from this list.
        </div>
      ))}
      {pos.loading && !pos.data && <Loading what="Loading positions" />}
      {pos.data && (
        <div className="card table-wrap">
          {pos.data.items.length === 0 ? (
            <Empty>No {status === "all" ? "" : status} positions.</Empty>
          ) : (
            <table>
              <caption className="sr-only">Positions opened by this platform</caption>
              <thead>
                <tr>
                  <th scope="col">Opened</th>
                  <th scope="col">Position</th>
                  <th scope="col">Entry</th>
                  <th scope="col">Stop / target</th>
                  <th scope="col">P&amp;L</th>
                  <th scope="col">Origin</th>
                  <th scope="col" />
                </tr>
              </thead>
              <tbody>
                {pos.data.items.map((p) => (
                  <tr key={p.id}>
                    <td>{time(p.opened_at)}</td>
                    <td>
                      <Link to={`/decisions/${p.decision_id}`}>
                        {p.side} {p.qty} {p.instrument}
                      </Link>{" "}
                      <Badge>{p.environment}</Badge>
                    </td>
                    <td>{num(p.entry_price)}</td>
                    <td>
                      {num(p.sl)} / {num(p.tp)}
                    </td>
                    <td>{p.status === "open" ? signed(p.unrealized_pnl) : `${p.close_reason ?? "closed"} @ ${num(p.close_price)}`}</td>
                    <td>
                      <Badge tone="info">platform</Badge>
                    </td>
                    <td>
                      {p.status === "open" && (
                        <button disabled={busy === p.id} onClick={() => void close(p)}>
                          Close
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
      {pos.data && pos.data.untracked.length > 0 && (
        <section className="card" aria-label="Positions not opened by this platform">
          <h2>Not opened by this platform</h2>
          <p className="muted">Shown for completeness. The platform never closes, modifies or counts these as its own — not even in a kill-switch sweep.</p>
          <table>
            <tbody>
              {pos.data.untracked.map((u) => (
                <tr key={u.venue_position_id}>
                  <td>
                    {u.side} {u.qty} {u.instrument}
                  </td>
                  <td>{num(u.entry_price)}</td>
                  <td>{signed(u.unrealized_pnl)}</td>
                  <td>
                    <Badge tone="warn">manual</Badge> {u.broker}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
      <section className="card table-wrap" aria-label="Orders">
        <h2>Orders</h2>
        {orders.data && orders.data.items.length === 0 ? (
          <Empty>No orders yet.</Empty>
        ) : (
          <table>
            <caption className="sr-only">Orders</caption>
            <thead>
              <tr>
                <th scope="col">Created</th>
                <th scope="col">Order</th>
                <th scope="col">State</th>
                <th scope="col">Filled</th>
                <th scope="col">Note</th>
              </tr>
            </thead>
            <tbody>
              {(orders.data?.items ?? []).map((o) => (
                <tr key={o.intent_id}>
                  <td>{time(o.created_at)}</td>
                  <td>
                    {o.side} {o.qty} {o.instrument} on {o.venue}
                  </td>
                  <td>
                    <Badge tone={o.state === "rejected" ? "bad" : o.state === "filled" ? "ok" : "neutral"}>{o.state}</Badge>
                  </td>
                  <td>{o.filled_qty}</td>
                  <td>{o.reject_reason ?? ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  );
}
