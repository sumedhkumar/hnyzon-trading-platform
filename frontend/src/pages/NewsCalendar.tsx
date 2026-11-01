import { RefreshCw } from "lucide-react";
import { useState } from "react";
import { api, query } from "../api/client";
import { useLoad } from "../api/hooks";
import type { CalendarResponse } from "../api/types";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import type { Tone } from "../ui/format";
import { uaeDateTime, uaeSeconds } from "../ui/uae";
import { HEALTH_TONE } from "./News";

const IMPACT_TONE: Record<string, Tone> = { high: "bad", medium: "warn", low: "info" };
const REFRESH_MS = 60_000;

export default function NewsCalendar() {
  const [impact, setImpact] = useState("");
  const [q, setQ] = useState("");
  const [upcoming, setUpcoming] = useState(false);
  const { data, error, loading, reload } = useLoad(
    (signal) => api.get<CalendarResponse>(`/api/v1/news/calendar${query({ impact, q: q.trim(), upcoming: upcoming || undefined })}`, signal),
    [impact, q, upcoming],
    REFRESH_MS,
  );

  return (
    <div className="stack">
      <div className="page-head">
        <span className="eyebrow">Market context</span>
        <h1>News calendar</h1>
        <p className="muted">This week&apos;s economic releases in UAE time (UTC+4), with the forecast and the previous figure.</p>
      </div>

      <section className="card stack" aria-labelledby="cal-h">
        <div className="row">
          <h2 id="cal-h" style={{ margin: 0 }}>
            Economic calendar
          </h2>
          <Badge title="All times on this page">UAE · UTC+4</Badge>
          {data && (
            <Badge tone={HEALTH_TONE[data.health]} title={`Feed health: ${data.health}`}>
              {data.health}
            </Badge>
          )}
          <span className="right muted">{data ? `Checked ${uaeSeconds(data.checked_at)} UAE` : ""}</span>
          <button onClick={reload} disabled={loading} aria-label="Refresh calendar">
            <RefreshCw size={15} aria-hidden /> Refresh
          </button>
        </div>

        {data?.blackout_active && (
          <div className="banner blocked" role="status" data-testid="blackout-banner">
            News blackout is active: a high-impact release is within 30 minutes. New entries are blocked for the affected currencies.
          </div>
        )}
        {data?.health === "offline" && (
          <div className="banner caveat">The calendar feed is switched off (HNYZON_NEWS_SOURCE is not set to live). Set it to live and restart to load this week&apos;s events.</div>
        )}
        {data?.health === "down" && (
          <div className="banner blocked" role="alert">
            The calendar feed is unavailable. {data.note ?? ""}
          </div>
        )}
        {data?.health === "stale" && <div className="banner attention">Showing a cached copy of the calendar. {data.note ?? ""}</div>}

        <div className="filters">
          <label>
            Calendar impact
            <select value={impact} onChange={(e) => setImpact(e.target.value)}>
              <option value="">All impacts</option>
              <option value="high">High</option>
              <option value="medium">Medium</option>
              <option value="low">Low</option>
            </select>
          </label>
          <label>
            Find calendar event
            <input type="search" value={q} onChange={(e) => setQ(e.target.value)} placeholder="CPI, USD, FOMC…" maxLength={80} />
          </label>
          <label className="inline">
            <input type="checkbox" checked={upcoming} onChange={(e) => setUpcoming(e.target.checked)} />
            Upcoming only
          </label>
        </div>

        {error && !data && <ErrorBox error={error} onRetry={reload} />}
        {!data && !error && <Loading what="Loading the calendar" />}
        {data && data.health !== "offline" && (
          <>
            <p className="muted" role="status">
              Showing {data.shown} of {data.total} events. Filters do not change blackout protection.
            </p>
            <div className="table-wrap">
              {data.events.length === 0 ? (
                <Empty>No events match your filters.</Empty>
              ) : (
                <table>
                  <caption className="sr-only">Scheduled events, UAE time</caption>
                  <thead>
                    <tr>
                      <th scope="col">UAE date and time</th>
                      <th scope="col">Currency</th>
                      <th scope="col">Impact</th>
                      <th scope="col">Event</th>
                      <th scope="col">Forecast</th>
                      <th scope="col">Previous</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.events.map((e) => (
                      <tr key={`${e.time}|${e.currency}|${e.title}`}>
                        <td className="mono">{uaeDateTime(e.time)}</td>
                        <td>{e.currency}</td>
                        <td>
                          <Badge tone={IMPACT_TONE[e.impact] ?? "neutral"}>{e.impact}</Badge>
                        </td>
                        <td>{e.title}</td>
                        <td className="mono">{e.forecast ?? "—"}</td>
                        <td className="mono">{e.previous ?? "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </>
        )}
        <p className="muted">The actual figure is not shown: the free calendar feed publishes the schedule, forecast and previous value only.</p>
      </section>
    </div>
  );
}
