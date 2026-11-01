import { CandlestickSeries, ColorType, createChart, createSeriesMarkers, type CandlestickData, type IChartApi, type ISeriesApi, type SeriesMarker, type Time } from "lightweight-charts";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api/client";
import { useLoad } from "../api/hooks";
import type { ChartFrame, Strategy } from "../api/types";
import { Badge } from "../ui/Badge";
import { ErrorBox, Loading } from "../ui/States";
import { num } from "../ui/format";

function css(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
}

/** Candles with trigger, entry and exit markers. Frames arrive over a WebSocket and fall back to polling when it cannot connect. */
function Chart({ frame }: { frame: ChartFrame }) {
  const el = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const series = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const markers = useRef<ReturnType<typeof createSeriesMarkers<Time>> | null>(null);

  useEffect(() => {
    if (!el.current) return;
    const c = createChart(el.current, {
      autoSize: true,
      height: 420,
      layout: { background: { type: ColorType.Solid, color: css("--surface") }, textColor: css("--text") },
      grid: { vertLines: { color: css("--surface-2") }, horzLines: { color: css("--surface-2") } },
      timeScale: { timeVisible: true, secondsVisible: false },
    });
    const s = c.addSeries(CandlestickSeries, { upColor: css("--ok"), downColor: css("--bad"), borderVisible: false, wickUpColor: css("--ok"), wickDownColor: css("--bad") });
    chart.current = c;
    series.current = s;
    markers.current = createSeriesMarkers(s, []);
    return () => {
      c.remove();
      chart.current = null;
      series.current = null;
      markers.current = null;
    };
  }, []);

  useEffect(() => {
    if (!series.current) return;
    series.current.setData(frame.candles.map((k): CandlestickData<Time> => ({ time: k.time as Time, open: k.open, high: k.high, low: k.low, close: k.close })));
    const ms: SeriesMarker<Time>[] = frame.markers
      .map((m): SeriesMarker<Time> => {
        const t = Math.floor(new Date(m.time).getTime() / 1000) as Time;
        if (m.kind === "trigger") return { time: t, position: "aboveBar", shape: "circle", color: css("--accent"), text: "signal" };
        if (m.kind === "entry") return { time: t, position: m.direction === "sell" ? "aboveBar" : "belowBar", shape: m.direction === "sell" ? "arrowDown" : "arrowUp", color: css("--ok"), text: `entry ${num(m.price)}` };
        return { time: t, position: "aboveBar", shape: "square", color: css("--warn"), text: `exit ${m.reason ?? ""}` };
      })
      .sort((a, b) => Number(a.time) - Number(b.time));
    markers.current?.setMarkers(ms);
    chart.current?.timeScale().fitContent();
  }, [frame]);

  return <div ref={el} className="chart" role="region" aria-label={`${frame.instrument} ${frame.timeframe} candlestick chart with ${frame.markers.length} markers`} data-testid="chart" />;
}

export default function Markets() {
  const navigate = useNavigate();
  const strategies = useLoad<{ items: Strategy[] }>((s) => api.get("/api/v1/strategies", s));
  const [instrument, setInstrument] = useState("XAUUSD");
  const [timeframe, setTimeframe] = useState("M15");
  const [live, setLive] = useState<ChartFrame | null>(null);
  const [mode, setMode] = useState<"connecting" | "websocket" | "polling">("connecting");
  const { data, error, loading, reload } = useLoad<ChartFrame>((s) => api.get(`/api/v1/chart/${encodeURIComponent(instrument)}/${timeframe}`, s), [instrument, timeframe], mode === "websocket" ? undefined : 10000);

  useEffect(() => {
    setLive(null);
    if (typeof WebSocket === "undefined") {
      setMode("polling");
      return;
    }
    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${window.location.host}/api/v1/ws/chart/${timeframe}?instrument=${encodeURIComponent(instrument)}`);
    ws.onopen = () => setMode("websocket");
    ws.onmessage = (m) => {
      try {
        const frame = JSON.parse(m.data as string) as ChartFrame & { error?: string };
        if (!frame.error) setLive(frame);
      } catch {
        /* ignore a malformed frame */
      }
    };
    ws.onerror = () => setMode("polling");
    ws.onclose = () => setMode((cur) => (cur === "websocket" ? "polling" : cur));
    return () => ws.close();
  }, [instrument, timeframe]);

  const frame = live ?? data;
  const names = Array.from(new Set(["XAUUSD", "EURUSD", "BTCUSDT", ...(strategies.data?.items.map((s) => s.instrument) ?? [])]));
  return (
    <div className="stack">
      <h1>Markets</h1>
      <div className="row">
        <label className="inline">
          Instrument
          <select value={instrument} onChange={(e) => setInstrument(e.target.value)}>
            {names.map((n) => (
              <option key={n}>{n}</option>
            ))}
          </select>
        </label>
        <label className="inline">
          Timeframe
          <select value={timeframe} onChange={(e) => setTimeframe(e.target.value)}>
            {["M5", "M15", "M30", "H1", "H4", "D1"].map((t) => (
              <option key={t}>{t}</option>
            ))}
          </select>
        </label>
        <Badge tone={mode === "websocket" ? "ok" : "neutral"}>{mode === "websocket" ? "live" : mode === "polling" ? "refreshing every 10 s" : "connecting"}</Badge>
        {frame?.source && (
          <Badge tone={frame.live ? "ok" : "warn"} title={frame.source_note ?? undefined}>
            {frame.live ? `Live data (${frame.source})` : "Demo data — not a real market"}
          </Badge>
        )}
        {frame?.tick && (
          <span className="muted">
            bid {num(frame.tick.bid)} / ask {num(frame.tick.ask)}
          </span>
        )}
      </div>
      {error && !frame && <ErrorBox error={error} onRetry={reload} />}
      {loading && !frame && <Loading what="Loading chart" />}
      {frame && (
        <div className="card">
          <Chart frame={frame} />
          <p className="muted">
            Markers: blue circle = signal, green arrow = entry, orange square = exit. Click a marker's list entry below to open its decision.
          </p>
          <ul>
            {frame.markers
              .filter((m) => m.kind !== "trigger")
              .slice(-8)
              .map((m, i) => (
                <li key={`${m.id}-${m.kind}-${i}`}>
                  <button onClick={() => navigate("/positions")}>{m.kind}</button> {new Date(m.time).toLocaleString()} {m.price ? `@ ${num(m.price)}` : ""} {m.reason ?? ""}
                </li>
              ))}
          </ul>
        </div>
      )}
    </div>
  );
}
