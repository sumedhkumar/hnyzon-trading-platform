import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CalendarResponse, CriticalResponse, NewsResponse } from "../api/types";
import { META, mockApi, overview, renderWithApp } from "../test/helpers";
import { Shell } from "../shell/Shell";
import { CriticalTicker } from "../ui/CriticalTicker";
import { ago, uaeClock, uaeDateTime } from "../ui/uae";
import Overview from "./Overview";
import News from "./News";
import NewsCalendar from "./NewsCalendar";

afterEach(() => vi.unstubAllGlobals());

const NEWS: NewsResponse = {
  items: [
    { headline: "Gold set for steep weekly loss as Fed rate hike bets build", source: "reuters.com", topic: "gold", published_at: "2026-10-31T10:00:00Z", url: "https://n.test/g", critical: true },
    { headline: "EURUSD steady ahead of data", source: "fxstreet", topic: "fx", published_at: "2026-10-31T09:00:00Z", url: null, critical: false },
  ],
  failed_sources: [],
  health: "fresh",
  fetched_at: "2026-10-31T15:20:20Z",
  topics: ["gold", "fx", "macro", "india"],
};

const CAL: CalendarResponse = {
  events: [
    { time: "2026-10-30T12:30:00Z", currency: "USD", impact: "medium", title: "Employment Cost Index q/q", forecast: "0.9%", previous: "0.8%" },
    { time: "2026-10-30T16:00:00Z", currency: "USD", impact: "low", title: "FOMC Member Daly Speaks", forecast: null, previous: null },
  ],
  total: 5,
  shown: 2,
  health: "healthy",
  note: null,
  blackout_active: false,
  checked_at: "2026-10-31T15:20:20Z",
};

describe("UAE time", () => {
  it("shows Dubai time (UTC+4) whatever the browser zone", () => {
    expect(uaeDateTime("2026-10-30T12:30:00Z")).toBe("30/10/2026, 16:30");
    expect(uaeClock("2026-10-30T23:30:00Z")).toBe("03:30"); // rolls over midnight
    expect(uaeDateTime(null)).toBe("—");
  });
  it("describes how fresh a headline is", () => {
    const now = Date.parse("2026-10-31T12:00:00Z");
    expect(ago("2026-10-31T11:48:00Z", now)).toBe("12 min ago");
    expect(ago("2026-10-31T09:00:00Z", now)).toBe("3 h ago");
  });
});

describe("News tab", () => {
  it("lists headlines with topic and source, flags critical ones and opens links safely", async () => {
    mockApi({ "/api/v1/news": NEWS });
    renderWithApp(<News />);
    const link = await screen.findByRole("link", { name: /Gold set for steep weekly loss/ });
    expect(link).toHaveAttribute("href", "https://n.test/g");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.getByText("critical")).toBeInTheDocument();
    expect(screen.getByText("EURUSD steady ahead of data")).toBeInTheDocument(); // no url: plain text, not a link
    expect(screen.getByText("fresh")).toBeInTheDocument();
  });

  it("sends the topic and search text to the API", async () => {
    const user = userEvent.setup();
    const calls = mockApi({ "/api/v1/news": NEWS });
    renderWithApp(<News />);
    await screen.findByRole("link", { name: /Gold set/ });
    await user.selectOptions(screen.getByLabelText("News topic"), "gold");
    await waitFor(() => expect(calls.mock.calls.some(([url]) => String(url).includes("topic=gold"))).toBe(true));
    await user.type(screen.getByLabelText("Filter headlines"), "fed");
    await waitFor(() => expect(calls.mock.calls.some(([url]) => /q=fed/.test(String(url)))).toBe(true));
  });

  it("says plainly when news is switched off, and when every feed failed", async () => {
    mockApi({ "/api/v1/news": { ...NEWS, items: [], health: "offline" } });
    const { unmount } = renderWithApp(<News />);
    expect(await screen.findByText(/News is switched off/)).toBeInTheDocument();
    unmount();
    mockApi({ "/api/v1/news": { ...NEWS, items: [], health: "down", failed_sources: ["fxstreet", "gold_news"] } });
    renderWithApp(<News />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Every news feed failed (fxstreet, gold_news)");
  });
});

describe("News calendar tab", () => {
  it("shows UAE times, impact, forecast and previous, and the filter note", async () => {
    mockApi({ "/api/v1/news/calendar": CAL });
    renderWithApp(<NewsCalendar />);
    const row = (await screen.findByText("Employment Cost Index q/q")).closest("tr") as HTMLElement;
    expect(within(row).getByText("30/10/2026, 16:30")).toBeInTheDocument();
    expect(within(row).getByText("medium")).toBeInTheDocument();
    expect(within(row).getByText("0.9%")).toBeInTheDocument();
    expect(within(row).getByText("0.8%")).toBeInTheDocument();
    const quiet = screen.getByText("FOMC Member Daly Speaks").closest("tr") as HTMLElement;
    expect(within(quiet).getAllByText("—")).toHaveLength(2);
    expect(screen.getByText(/Showing 2 of 5 events\. Filters do not change blackout protection/)).toBeInTheDocument();
    expect(screen.getByText("UAE · UTC+4")).toBeInTheDocument();
    expect(screen.queryByTestId("blackout-banner")).not.toBeInTheDocument();
  });

  it("passes the impact, search and upcoming filters to the API and shows an active blackout", async () => {
    const user = userEvent.setup();
    const calls = mockApi({ "/api/v1/news/calendar": { ...CAL, blackout_active: true } });
    renderWithApp(<NewsCalendar />);
    expect(await screen.findByTestId("blackout-banner")).toHaveTextContent("News blackout is active");
    await user.selectOptions(screen.getByLabelText("Calendar impact"), "high");
    await user.click(screen.getByLabelText("Upcoming only"));
    await waitFor(() => expect(calls.mock.calls.some(([url]) => /impact=high/.test(String(url)) && /upcoming=true/.test(String(url)))).toBe(true));
  });

  it("is honest when the feed is down or switched off", async () => {
    mockApi({ "/api/v1/news/calendar": { ...CAL, events: [], total: 0, shown: 0, health: "down", note: "calendar feed unavailable (X); blackout failed OPEN" } });
    const { unmount } = renderWithApp(<NewsCalendar />);
    expect(await screen.findByRole("alert")).toHaveTextContent("calendar feed is unavailable");
    unmount();
    mockApi({ "/api/v1/news/calendar": { ...CAL, events: [], total: 0, shown: 0, health: "offline" } });
    renderWithApp(<NewsCalendar />);
    expect(await screen.findByText(/calendar feed is switched off/)).toBeInTheDocument();
  });
});

const CRITICAL: CriticalResponse = {
  items: [
    { kind: "calendar", text: "USD CPI y/y (forecast 0.3%, previous 0.2%)", source: "Economic calendar", at: "2026-10-31T13:30:00Z", url: null },
    { kind: "news", text: "Fed signals another rate hike", source: "reuters.com", at: new Date(Date.now() - 20 * 60_000).toISOString(), url: "https://n.test/fed" },
  ],
  checked_at: "2026-10-31T12:00:00Z",
  health: "fresh",
};

describe("Overview critical ticker", () => {
  it("scrolls only the critical items, with links to the article and the calendar", async () => {
    mockApi({ "/api/v1/news/critical": CRITICAL });
    renderWithApp(<CriticalTicker />);
    const ticker = await screen.findByTestId("critical-ticker");
    expect(within(ticker).getAllByText(/USD CPI y\/y \(forecast 0\.3%, previous 0\.2%\)/).length).toBeGreaterThan(0);
    expect(within(ticker).getAllByText("HIGH IMPACT").length).toBeGreaterThan(0);
    const article = within(ticker).getAllByRole("link", { name: /Fed signals another rate hike/ })[0];
    expect(article).toHaveAttribute("href", "https://n.test/fed");
    expect(within(ticker).getAllByRole("link", { name: /USD CPI/ })[0]).toHaveAttribute("href", "/news-calendar");
    expect(ticker.querySelector('[aria-hidden="true"] a[tabindex="-1"]')).not.toBeNull(); // the looping copy is not tabbable
  });

  it("renders nothing when nothing is critical or the feed cannot be read", async () => {
    mockApi({ "/api/v1/news/critical": { ...CRITICAL, items: [] } });
    const { container, unmount } = renderWithApp(<CriticalTicker />);
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalled());
    expect(container.querySelector("[data-testid=critical-ticker]")).toBeNull();
    unmount();
    mockApi({ "/api/v1/news/critical": () => ({ status: 503, body: { detail: "down" } }) });
    const second = renderWithApp(<CriticalTicker />);
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalled());
    expect(second.container.querySelector("[data-testid=critical-ticker]")).toBeNull();
  });

  it("appears on the Overview and nowhere else", async () => {
    mockApi({ "/api/v1/meta": META, "/api/v1/overview": overview(), "/api/v1/news/critical": CRITICAL });
    const tree = (
      <Routes>
        <Route element={<Shell />}>
          <Route index element={<Overview />} />
          <Route path="news" element={<p>news page</p>} />
        </Route>
      </Routes>
    );
    const { unmount } = renderWithApp(tree);
    expect(await screen.findByTestId("critical-ticker")).toBeInTheDocument();
    unmount();
    renderWithApp(tree, "/news");
    expect(await screen.findByText("news page")).toBeInTheDocument();
    expect(screen.queryByTestId("critical-ticker")).not.toBeInTheDocument();
  });
});

describe("navigation", () => {
  it("has a Market context group with News and News calendar", async () => {
    mockApi({ "/api/v1/meta": META, "/api/v1/overview": overview(), "/api/v1/news/critical": { ...CRITICAL, items: [] } });
    renderWithApp(
      <Routes>
        <Route element={<Shell />}>
          <Route index element={<p>home</p>} />
        </Route>
      </Routes>,
    );
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByText("Market context")).toBeInTheDocument();
    expect(within(nav).getByRole("link", { name: "News" })).toHaveAttribute("href", "/news");
    expect(within(nav).getByRole("link", { name: "News calendar" })).toHaveAttribute("href", "/news-calendar");
  });
});
