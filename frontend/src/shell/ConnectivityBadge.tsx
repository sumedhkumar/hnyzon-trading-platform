import { api } from "../api/client";
import { useLoad } from "../api/hooks";
import type { Connectivity } from "../api/types";
import type { Tone } from "../ui/format";

const POLL_MS = 10_000;

/** Top-right status of the TradingView connection; hover or focus it for the chart, the MT5 link and the chart-data source. */
export function ConnectivityBadge() {
  const { data, error } = useLoad<Connectivity>((signal) => api.get("/api/v1/connectivity", signal), [], POLL_MS);
  const tv = data?.tradingview;
  const state = tv?.state ?? "unknown";
  const tone: Tone = state === "connected" ? "ok" : state === "disconnected" ? "bad" : "neutral";
  const word = state === "connected" ? "Connected" : state === "disconnected" ? "Disconnected" : state === "skipped" ? "Skipped" : error ? "Unknown" : "Checking";
  const lines = [
    tv?.chart?.symbol ? `Chart: ${tv.chart.symbol}${tv.chart.timeframe ? ` · ${tv.chart.timeframe}` : ""}` : null,
    tv?.detail || null,
    data ? `MT5: ${data.mt5.linked ? (data.mt5.connected ? "connected" : `not connected${data.mt5.detail ? ` (${data.mt5.detail})` : ""}`) : "not linked"}` : null,
    data ? `Chart data: ${data.data_feed.live ? `live (${data.data_feed.provider})` : `demo (${data.data_feed.provider})`}` : null,
    error ? `Status unavailable: ${error}` : null,
  ].filter(Boolean) as string[];
  return (
    <span className="conn-wrap">
      <span className={`badge conn-badge ${tone}`} role="status" tabIndex={0} aria-label={`TradingView ${word}`} data-testid="tv-status" data-state={state}>
        TradingView · {word}
      </span>
      <span className="conn-tip" role="tooltip">
        {lines.map((l) => (
          <span key={l}>{l}</span>
        ))}
      </span>
    </span>
  );
}
