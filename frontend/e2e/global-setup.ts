import type { FullConfig } from "@playwright/test";

/** Seed what a new user would do in their first minutes: allow an instrument, create a strategy, bind a skill, start paper trading. */
export default async function globalSetup(config: FullConfig) {
  const base = config.projects[0].use.baseURL as string;
  const call = async (method: string, path: string, body?: unknown) => {
    const r = await fetch(base + path, { method, headers: { "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });
    if (!r.ok) throw new Error(`${method} ${path} -> ${r.status} ${await r.text()}`);
    return r.json() as Promise<Record<string, unknown>>;
  };
  const existing = (await call("GET", "/api/v1/strategies")) as { items: unknown[] };
  if (existing.items.length > 0) return; // reused server
  await call("PUT", "/api/v1/settings/limits", { changes: { allowed_instruments: ["XAUUSD"], allowed_sessions: [] } });
  const s = (await call("POST", "/api/v1/strategies", { name: "gold-intraday", instrument: "XAUUSD", timeframe: "M15" })) as { id: string };
  await call("POST", "/api/v1/skills/seed-library", {});
  await call("POST", `/api/v1/strategies/${s.id}/skills`, { slug: "smc-intraday" });
  await call("POST", `/api/v1/strategies/${s.id}/state`, { to: "paper" });
}
