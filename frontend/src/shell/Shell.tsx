import { Activity, Bell, BookOpen, Bot, CalendarDays, ChartCandlestick, ClipboardList, FlaskConical, Gauge, Inbox, Layers, ListChecks, LogOut, Moon, Newspaper, PanelLeft, Settings, ShieldCheck, Sun, UserRound, Wallet } from "lucide-react";
import { useEffect, useState, type CSSProperties } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useOptionalAuth } from "../api/auth";
import { Badge } from "../ui/Badge";
import { ConnectivityBadge } from "./ConnectivityBadge";
import { KillSwitch } from "./KillSwitch";
import { useShell } from "./context";

const GROUPS = [
  {
    label: "Trade",
    links: [
      { to: "/", label: "Overview", icon: Gauge, end: true },
      { to: "/triggers", label: "Triggers", icon: Inbox },
      { to: "/decisions", label: "Decisions", icon: ListChecks },
      { to: "/desk", label: "AI Desk", icon: Bot },
      { to: "/positions", label: "Positions", icon: Wallet },
      { to: "/markets", label: "Markets", icon: ChartCandlestick },
    ],
  },
  {
    label: "Market context",
    links: [
      { to: "/news", label: "News", icon: Newspaper },
      { to: "/news-calendar", label: "News calendar", icon: CalendarDays },
    ],
  },
  {
    label: "Build",
    links: [
      { to: "/strategies", label: "Strategies", icon: Layers },
      { to: "/skills", label: "Skills", icon: BookOpen },
      { to: "/backtests", label: "Backtests", icon: FlaskConical },
    ],
  },
  {
    label: "Insight",
    links: [
      { to: "/analytics", label: "Analytics", icon: Activity },
      { to: "/review", label: "Weekly review", icon: ClipboardList },
    ],
  },
  {
    label: "System",
    links: [
      { to: "/settings", label: "Settings", icon: Settings },
      { to: "/account", label: "Account", icon: UserRound },
      { to: "/admin", label: "Admin", icon: ShieldCheck },
    ],
  },
];

/** The brand mark: a rounded tile with a horizon line and a rising stroke. */
function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 34 34" aria-hidden="true" focusable="false">
      <defs>
        <linearGradient id="brand-g" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#f6c453" />
          <stop offset="1" stopColor="#ff9a3c" />
        </linearGradient>
      </defs>
      <rect width="34" height="34" rx="10" fill="url(#brand-g)" />
      <path d="M7 24.5h20" stroke="#1a1203" strokeOpacity="0.45" strokeWidth="1.6" strokeLinecap="round" />
      <path d="M8.5 21 14 14.5l4.2 3.6L26 9.5" fill="none" stroke="#1a1203" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function useTheme() {
  const [theme, setTheme] = useState<"light" | "dark" | null>(() => {
    try {
      const saved = localStorage.getItem("hnyzon.theme");
      return saved === "light" || saved === "dark" ? saved : null;
    } catch {
      return null;
    }
  });
  // dark is the house look; a person's explicit choice is remembered and wins
  const effective = theme ?? "dark";
  useEffect(() => {
    document.documentElement.dataset.theme = effective;
    try {
      if (theme) localStorage.setItem("hnyzon.theme", theme);
    } catch {
      /* ignore */
    }
  }, [theme, effective]);
  return { effective, toggle: () => setTheme(effective === "dark" ? "light" : "dark") };
}

export function Shell() {
  const { meta, overview, error, broker, setBroker } = useShell();
  const { effective, toggle } = useTheme();
  const auth = useOptionalAuth();
  const location = useLocation();
  const [pinned, setPinned] = useState(false);
  useEffect(() => setPinned(false), [location.pathname]);
  const here = GROUPS.flatMap((g) => g.links.map((l) => ({ ...l, group: g.label }))).find((l) => (l.end ? location.pathname === l.to : location.pathname.startsWith(l.to)));
  const user = auth?.status?.mode !== "none" ? auth?.status?.user : null;
  const env = meta?.environment ?? overview?.environment;
  const level = overview?.safety.level;
  return (
    <>
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <div className="app">
        <aside className={`sidebar${pinned ? " open" : ""}`}>
          <div className="brand">
            <BrandMark />
            <span className="label" style={{ "--i": 0 } as CSSProperties}>
              Hnyzon
              <small>Trading desk</small>
            </span>
          </div>
          <button className="rail-toggle" onClick={() => setPinned((v) => !v)} aria-expanded={pinned} aria-label={pinned ? "Close the menu panel" : "Pin the menu panel open"} title="Menu">
            <PanelLeft size={20} aria-hidden />
            <span className="label" style={{ "--i": 1 } as CSSProperties}>
              {pinned ? "Close panel" : "Pin panel"}
            </span>
          </button>
          <nav className="nav" aria-label="Main">
            {GROUPS.map((g, gi) => (
              <div className="nav-group" key={g.label}>
                <span className="nav-label">
                  <span className="label" style={{ "--i": 2 + gi } as CSSProperties}>
                    {g.label}
                  </span>
                </span>
                {g.links.map(({ to, label, icon: Icon, end }, li) => (
                  <NavLink key={to} to={to} end={end} title={label}>
                    <Icon size={20} aria-hidden />
                    <span className="label" style={{ "--i": 3 + gi * 3 + li } as CSSProperties}>
                      {label}
                    </span>
                  </NavLink>
                ))}
              </div>
            ))}
          </nav>
          <div className="sidebar-foot">
            <Bell size={18} aria-hidden />
            <span className="label" style={{ "--i": 16 } as CSSProperties}>
              {overview?.notifications_failed_24h ? `${overview.notifications_failed_24h} alert(s) failed to send` : "alerts ok"}
            </span>
          </div>
        </aside>
        <div className="workspace">
          <header className="topbar" role="banner">
            {here && (
              <span className="crumb">
                {here.group} / <strong>{here.label}</strong>
              </span>
            )}
            <span className={`badge env-badge env-${env ?? "UNKNOWN"}`} role="status" aria-label={`Environment: ${env ?? "unknown"}`} data-testid="env-badge">
              {env ?? "OFFLINE"}
            </span>
            {(overview?.auto_strategies.length ?? 0) > 0 && (
              <span className="badge auto-badge" role="status" data-testid="auto-indicator" title={`Auto mode: ${overview?.auto_strategies.join(", ")}`}>
                AUTO ON — {overview?.auto_strategies.join(", ")}
              </span>
            )}
            {level && (
              <Badge tone={level === "ok" ? "ok" : level === "attention" ? "warn" : "bad"} title={overview?.safety.headline}>
                {level === "ok" ? "Safe" : level === "attention" ? "Needs attention" : "Blocked"}
              </Badge>
            )}
            <span className="spacer" />
            <ConnectivityBadge />
            <label className="inline hide-sm">
              <span className="sr-only">Broker account</span>
              <select value={broker} onChange={(e) => setBroker(e.target.value)} aria-label="Broker account" data-testid="broker-switcher">
                {(overview?.brokers ?? [{ key: "paper", label: "Paper account", environment: "PAPER" }]).map((b) => (
                  <option key={b.key} value={b.key}>
                    {b.label || b.key} ({b.environment})
                  </option>
                ))}
              </select>
            </label>
            <button onClick={toggle} aria-label={effective === "dark" ? "Switch to light theme" : "Switch to dark theme"} title="Theme">
              {effective === "dark" ? <Sun size={16} aria-hidden /> : <Moon size={16} aria-hidden />}
            </button>
            {user && (
              <span className="badge hide-sm" title={`Signed in as ${user.email}`} data-testid="user-chip">
                {user.role}
              </span>
            )}
            {auth && user && (
              <button onClick={() => void auth.logout()} aria-label="Sign out" title="Sign out">
                <LogOut size={16} aria-hidden />
              </button>
            )}
            <KillSwitch />
          </header>
          {user?.support_session && (
            <div role="status" className="banner caveat" style={{ margin: "0.75rem 1.5rem" }} data-testid="support-banner">
              Support session: you are looking at this account read-only, with the owner&apos;s consent. Nothing here can change anything.
            </div>
          )}
          {error && (
            <div role="alert" className="banner blocked" style={{ margin: "0.75rem 1.5rem" }}>
              The dashboard cannot reach the API: {error}
            </div>
          )}
          <main id="main" tabIndex={-1}>
            <div className="page" key={location.pathname}>
              <Outlet />
            </div>
          </main>
          <footer className="disclaimer" role="contentinfo">
            {meta?.disclaimer ?? "Hnyzon is automation software that runs your own configured strategies. It is not investment advice, and results are never promised."}
          </footer>
        </div>
      </div>
    </>
  );
}
