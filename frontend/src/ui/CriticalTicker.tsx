import { AlertTriangle } from "lucide-react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { useLoad } from "../api/hooks";
import type { CriticalResponse } from "../api/types";
import { ago, uaeClock } from "./uae";

const POLL_MS = 60_000;

/**
 * The running strip at the bottom of the Overview: only what is critical right now (high-impact releases around now, headlines about
 * central banks, big data prints and shocks). It stays out of the way: nothing to show, or a feed that cannot be read, renders nothing.
 */
export function CriticalTicker() {
  const { data } = useLoad((signal) => api.get<CriticalResponse>("/api/v1/news/critical", signal), [], POLL_MS);
  if (!data || data.items.length === 0) return null;

  const row = (suffix: string) =>
    data.items.map((it) => {
      const label = it.kind === "calendar" ? `${uaeClock(it.at)} UAE` : ago(it.at);
      const body = (
        <>
          <span className={`tag ${it.kind}`}>{it.kind === "calendar" ? "HIGH IMPACT" : "BREAKING"}</span>
          <span className="when">{label}</span> {it.text}
          <span className="src"> — {it.source}</span>
        </>
      );
      const key = `${it.kind}|${it.at}|${it.text}|${suffix}`;
      const tabIndex = suffix === "b" ? -1 : undefined; // the hidden copy must not take keyboard focus
      if (it.url) {
        return (
          <a key={key} href={it.url} target="_blank" rel="noopener noreferrer" className="tick" tabIndex={tabIndex}>
            {body}
          </a>
        );
      }
      return it.kind === "calendar" ? (
        <Link key={key} to="/news-calendar" className="tick" tabIndex={tabIndex}>
          {body}
        </Link>
      ) : (
        <span key={key} className="tick">
          {body}
        </span>
      );
    });

  return (
    <section className="ticker" aria-label="Critical news" data-testid="critical-ticker">
      <span className="ticker-label">
        <AlertTriangle size={15} aria-hidden /> Critical
      </span>
      <div className="ticker-track">
        {/* the strip is listed twice so the loop has no gap; the copy is hidden from assistive technology */}
        <div className="ticker-run" style={{ animationDuration: `${Math.max(20, data.items.length * 9)}s` }}>
          <div className="ticker-set">{row("a")}</div>
          <div className="ticker-set" aria-hidden="true">
            {row("b")}
          </div>
        </div>
      </div>
    </section>
  );
}
