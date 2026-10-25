import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api } from "../api/client";
import { useEvents, useLoad } from "../api/hooks";
import type { Meta, Overview } from "../api/types";

interface ShellState {
  meta: Meta | null;
  overview: Overview | null;
  error: string | null;
  refresh: () => void;
  broker: string;
  setBroker: (key: string) => void;
}
const Ctx = createContext<ShellState | null>(null);

export function ShellProvider({ children }: { children: ReactNode }) {
  const meta = useLoad<Meta>((s) => api.get("/api/v1/meta", s));
  const overview = useLoad<Overview>((s) => api.get("/api/v1/overview", s), [], 10_000);
  const [broker, setBrokerState] = useState(() => {
    try {
      return localStorage.getItem("hnyzon.broker") ?? "paper";
    } catch {
      return "paper";
    }
  });
  const setBroker = (key: string) => {
    setBrokerState(key);
    try {
      localStorage.setItem("hnyzon.broker", key);
    } catch {
      /* private mode: the choice just is not remembered */
    }
  };
  const { reload } = overview;
  useEvents(() => reload(), ["decision", "order", "kill_switch", "service"]);
  useEffect(() => {
    const onVisible = () => document.visibilityState === "visible" && reload();
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [reload]);
  const value = useMemo<ShellState>(
    () => ({ meta: meta.data, overview: overview.data, error: overview.error ?? meta.error, refresh: reload, broker, setBroker }),
    [meta.data, overview.data, overview.error, meta.error, reload, broker],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useShell(): ShellState {
  const v = useContext(Ctx);
  if (!v) throw new Error("useShell outside ShellProvider");
  return v;
}
