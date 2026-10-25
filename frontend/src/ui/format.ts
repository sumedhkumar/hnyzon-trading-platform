export type Tone = "ok" | "warn" | "bad" | "info" | "neutral";

export function time(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
}

export function num(value: string | number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || value === "") return "—";
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits }) : String(value);
}

export function signed(value: string | number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return String(value);
  return `${n > 0 ? "+" : ""}${n.toFixed(digits)}`;
}

/** Decision status -> badge tone. Unknown statuses are neutral, never green. */
export function statusTone(status: string): Tone {
  switch (status) {
    case "executed":
    case "approved":
      return "ok";
    case "awaiting_confirmation":
      return "warn";
    case "vetoed":
    case "blocked":
    case "rejected":
      return "bad";
    case "shadow":
      return "info";
    default:
      return "neutral";
  }
}

export function calibrationTone(status: string): Tone {
  return status === "calibrated" ? "ok" : "warn";
}
