import { useCallback, useEffect, useRef, useState } from "react";
import { errorText } from "./client";

export interface Loaded<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => void;
}

/** Load once (and on `deps` change), optionally poll. Polling keeps the previous data on screen while it refreshes. */
export function useLoad<T>(load: (signal: AbortSignal) => Promise<T>, deps: unknown[] = [], pollMs?: number): Loaded<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  const loader = useRef(load);
  loader.current = load;

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    loader
      .current(controller.signal)
      .then((d) => {
        setData(d);
        setError(null);
      })
      .catch((e: unknown) => {
        if ((e as Error).name !== "AbortError") setError(errorText(e));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tick, ...deps]);

  useEffect(() => {
    if (!pollMs) return;
    const id = window.setInterval(() => setTick((t) => t + 1), pollMs);
    return () => window.clearInterval(id);
  }, [pollMs]);

  const reload = useCallback(() => setTick((t) => t + 1), []);
  return { data, error, loading, reload };
}

export interface LiveEvent {
  kind: string;
  data: Record<string, unknown>;
  id: string;
}

/** Subscribe to the server-sent event stream (agent progress, decisions, orders, kill switch...). Reconnects with Last-Event-ID. */
export function useEvents(onEvent: (e: LiveEvent) => void, kinds?: string[]): { connected: boolean } {
  const [connected, setConnected] = useState(false);
  const handler = useRef(onEvent);
  handler.current = onEvent;
  const key = kinds?.join(",") ?? "";

  useEffect(() => {
    if (typeof EventSource === "undefined") return;
    const url = `/api/v1/events${key ? `?kinds=${key}` : ""}`;
    const source = new EventSource(url);
    source.onopen = () => setConnected(true);
    source.onerror = () => setConnected(false);
    const names = key ? key.split(",") : ["progress", "decision", "order", "kill_switch", "service", "job", "notification"];
    const listeners = names.map((name) => {
      const fn = (ev: MessageEvent<string>) => {
        try {
          handler.current({ kind: name, data: JSON.parse(ev.data) as Record<string, unknown>, id: ev.lastEventId });
        } catch {
          /* a malformed event must not break the page */
        }
      };
      source.addEventListener(name, fn as EventListener);
      return [name, fn] as const;
    });
    return () => {
      for (const [name, fn] of listeners) source.removeEventListener(name, fn as EventListener);
      source.close();
      setConnected(false);
    };
  }, [key]);

  return { connected };
}
