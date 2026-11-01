import { RefreshCw } from "lucide-react";
import { useState } from "react";
import { api, query } from "../api/client";
import { useLoad } from "../api/hooks";
import type { FeedHealth, NewsResponse } from "../api/types";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import type { Tone } from "../ui/format";
import { ago, uaeDateTime, uaeSeconds } from "../ui/uae";

const TOPICS: { value: string; label: string }[] = [
  { value: "", label: "All topics" },
  { value: "gold", label: "Gold" },
  { value: "fx", label: "Currencies (FX)" },
  { value: "macro", label: "Macro & central banks" },
  { value: "india", label: "India markets" },
];
const REFRESH_MS = 5 * 60_000;

export const HEALTH_TONE: Record<FeedHealth, Tone> = { fresh: "ok", healthy: "ok", degraded: "warn", stale: "warn", down: "bad", offline: "neutral" };

const OFFLINE = "News is switched off (HNYZON_NEWS_SOURCE is not set to live), so there is nothing to show. Set it to live and restart to read market headlines.";

export default function News() {
  const [topic, setTopic] = useState("");
  const [q, setQ] = useState("");
  const { data, error, loading, reload } = useLoad((signal) => api.get<NewsResponse>(`/api/v1/news${query({ topic, q: q.trim() })}`, signal), [topic, q], REFRESH_MS);

  return (
    <div className="stack">
      <div className="page-head">
        <span className="eyebrow">Market context</span>
        <h1>News</h1>
        <p className="muted">Gold, currencies, macro and India market headlines in UAE time (UTC+4).</p>
      </div>

      <section className="card stack" aria-labelledby="news-h">
        <div className="row">
          <h2 id="news-h" style={{ margin: 0 }}>
            Trading news
          </h2>
          {data && (
            <Badge tone={HEALTH_TONE[data.health]} title={`Feed health: ${data.health}`}>
              {data.health}
            </Badge>
          )}
          <span className="right muted">Refreshes every 5 min{data ? ` · checked ${uaeSeconds(data.fetched_at)} UAE` : ""}</span>
          <button onClick={reload} disabled={loading} aria-label="Refresh news feeds">
            <RefreshCw size={15} aria-hidden /> Refresh news feeds
          </button>
        </div>

        <div className="filters">
          <label>
            Filter headlines
            <input type="search" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search headlines" maxLength={80} />
          </label>
          <label>
            News topic
            <select value={topic} onChange={(e) => setTopic(e.target.value)}>
              {TOPICS.map((t) => (
                <option key={t.value} value={t.value}>
                  {t.label}
                </option>
              ))}
            </select>
          </label>
        </div>

        {error && !data && <ErrorBox error={error} onRetry={reload} />}
        {!data && !error && <Loading what="Loading headlines" />}
        {data?.health === "offline" && <div className="banner caveat">{OFFLINE}</div>}
        {data && data.health === "down" && (
          <div className="banner blocked" role="alert">
            Every news feed failed ({data.failed_sources.join(", ")}). Nothing below is current.
          </div>
        )}
        {data && data.health === "stale" && (
          <div className="banner attention" role="status">
            The newest headline is more than 12 hours old, or the feeds are serving cached copies. Treat this list as out of date.
          </div>
        )}
        {data && data.failed_sources.length > 0 && data.health !== "down" && <p className="muted">Not reachable right now: {data.failed_sources.join(", ")}.</p>}

        {data && data.health !== "offline" && (
          <ul className="news-list" aria-label="Market headlines">
            {data.items.length === 0 ? (
              <li>
                <Empty>No recent headlines match your filters.</Empty>
              </li>
            ) : (
              data.items.map((n) => (
                <li key={`${n.source}|${n.published_at}|${n.headline}`} className={n.critical ? "critical" : undefined}>
                  <div className="meta">
                    <strong>{n.source}</strong>
                    <Badge>{n.topic}</Badge>
                    {n.critical && <Badge tone="bad">critical</Badge>}
                    <span className="muted" title={`${uaeDateTime(n.published_at)} UAE`}>
                      {ago(n.published_at)} · {uaeDateTime(n.published_at)}
                    </span>
                  </div>
                  {n.url ? (
                    <a href={n.url} target="_blank" rel="noopener noreferrer">
                      {n.headline}
                    </a>
                  ) : (
                    <span>{n.headline}</span>
                  )}
                </li>
              ))
            )}
          </ul>
        )}
      </section>
    </div>
  );
}
