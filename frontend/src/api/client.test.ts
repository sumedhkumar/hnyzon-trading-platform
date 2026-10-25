import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, api, errorText, query } from "./client";

afterEach(() => vi.unstubAllGlobals());

function respond(status: number, body: unknown) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(typeof body === "string" ? body : JSON.stringify(body), { status })));
}

describe("api client", () => {
  it("sends JSON bodies with a JSON content type (the CSRF defence relies on it)", async () => {
    const fetchMock = vi.fn(async () => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    await api.post("/api/v1/x", { a: 1 });
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.method).toBe("POST");
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
    expect(init.body).toBe('{"a":1}');
  });

  it("turns the server's error body into an ApiError with a readable message", async () => {
    respond(409, { error: { code: "http_409", message: "the kill switch is engaged" } });
    await expect(api.post("/api/v1/decisions/1/confirm", {})).rejects.toMatchObject({ status: 409, code: "http_409", message: "the kill switch is engaged" });
  });

  it("flattens a refusal that carries a list of unmet conditions", async () => {
    respond(409, { error: { code: "http_409", message: { message: "not earned", unmet: ["paper_trades: 1 of 30", "calibration: not calibrated"] } } });
    try {
      await api.post("/x", {});
      expect.unreachable();
    } catch (e) {
      expect((e as ApiError).message).toBe("not earned — paper_trades: 1 of 30 — calibration: not calibrated");
    }
  });

  it("explains an unreachable API plainly and keeps aborts distinct", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch"); }));
    await expect(api.get("/x")).rejects.toMatchObject({ status: 0, code: "network" });
    vi.stubGlobal("fetch", vi.fn(async () => { throw Object.assign(new Error("aborted"), { name: "AbortError" }); }));
    await expect(api.get("/x")).rejects.toMatchObject({ name: "AbortError" });
  });

  it("handles empty and non-JSON responses", async () => {
    respond(200, "");
    expect(await api.get("/x")).toBeUndefined();
    respond(502, "<html>Bad gateway</html>");
    await expect(api.get("/x")).rejects.toMatchObject({ status: 502, message: "HTTP 502" });
  });

  it("builds query strings without empty values", () => {
    expect(query({ a: 1, b: "", c: undefined, d: null, e: "x y", f: false })).toBe("?a=1&e=x+y&f=false");
    expect(query({})).toBe("");
  });

  it("renders any thrown value as text", () => {
    expect(errorText(new ApiError(400, "c", "bad"))).toBe("bad");
    expect(errorText(new Error("boom"))).toBe("boom");
    expect(errorText("weird")).toBe("Something went wrong");
  });
});
