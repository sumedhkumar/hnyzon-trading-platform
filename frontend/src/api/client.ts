/** Thin typed fetch wrapper. Every mutating call sends JSON (the API has no CORS: a JSON POST from another site cannot reach it). */

export class ApiError extends Error {
  status: number;
  code: string;
  detail: unknown;
  constructor(status: number, code: string, message: string, detail?: unknown) {
    super(message);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

/** FastAPI errors arrive as {error:{code,message}} (our handler) — `message` may itself be {message, unmet[]} for refusals. */
function describe(body: unknown, status: number): { code: string; message: string; detail?: unknown } {
  if (body && typeof body === "object" && "error" in body) {
    const e = (body as { error: { code?: string; message?: unknown } }).error;
    const msg = e.message;
    if (msg && typeof msg === "object") {
      const m = msg as { message?: string; unmet?: string[] };
      return { code: e.code ?? `http_${status}`, message: [m.message, ...(m.unmet ?? [])].filter(Boolean).join(" — "), detail: msg };
    }
    return { code: e.code ?? `http_${status}`, message: String(msg ?? `HTTP ${status}`) };
  }
  return { code: `http_${status}`, message: `HTTP ${status}` };
}

async function request<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers: body === undefined ? { Accept: "application/json" } : { Accept: "application/json", "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ApiError(0, "network", "The API is unreachable. Is the backend running?");
  }
  const text = await response.text();
  let parsed: unknown = undefined;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }
  if (!response.ok) {
    const d = describe(parsed, response.status);
    throw new ApiError(response.status, d.code, d.message, d.detail);
  }
  return parsed as T;
}

export const api = {
  get: <T>(path: string, signal?: AbortSignal) => request<T>("GET", path, undefined, signal),
  post: <T>(path: string, body: unknown = {}) => request<T>("POST", path, body),
  put: <T>(path: string, body: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body: unknown) => request<T>("PATCH", path, body),
  del: <T>(path: string) => request<T>("DELETE", path),
};

export function query(params: Record<string, string | number | boolean | undefined | null>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  const s = q.toString();
  return s ? `?${s}` : "";
}

export function errorText(e: unknown): string {
  return e instanceof ApiError ? e.message : e instanceof Error ? e.message : "Something went wrong";
}
