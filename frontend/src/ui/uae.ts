/** UAE time (UTC+4, no daylight saving) for the News tabs. Fixed on purpose: the desk reads one clock whatever the browser's zone. */
const ZONE = "Asia/Dubai";

function parts(iso: string, options: Intl.DateTimeFormatOptions): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return new Intl.DateTimeFormat("en-GB", { timeZone: ZONE, hour12: false, ...options }).format(d);
}

/** 30/10/2026, 16:30 */
export function uaeDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  return parts(iso, { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

/** 16:30 */
export function uaeClock(iso: string | null | undefined): string {
  if (!iso) return "—";
  return parts(iso, { hour: "2-digit", minute: "2-digit" });
}

/** 31/10/2026, 19:20:20 (for "checked at") */
export function uaeSeconds(iso: string | null | undefined): string {
  if (!iso) return "—";
  return parts(iso, { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

/** "12 min ago", "3 h ago": how fresh a headline is, independent of the time zone. */
export function ago(iso: string, now: number = Date.now()): string {
  const minutes = Math.max(0, Math.round((now - new Date(iso).getTime()) / 60000));
  if (Number.isNaN(minutes)) return "—";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  return hours < 48 ? `${hours} h ago` : `${Math.round(hours / 24)} d ago`;
}
