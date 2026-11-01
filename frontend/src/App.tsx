import { Suspense, lazy, useCallback, useEffect, useState } from "react";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { MotionConfig } from "framer-motion";
import { AuthProvider, useAuth } from "./api/auth";
import { Shell } from "./shell/Shell";
import { ShellProvider } from "./shell/context";
import { ToastProvider } from "./ui/Toast";
import { CursorFx } from "./ui/fx";
import Account from "./pages/Account";
import Admin from "./pages/Admin";
import Analytics from "./pages/Analytics";
import Backtests from "./pages/Backtests";
import { DecisionList, DecisionPage } from "./pages/Decisions";
import Desk from "./pages/Desk";
import Login from "./pages/Login";
import News from "./pages/News";
import NewsCalendar from "./pages/NewsCalendar";
import Overview from "./pages/Overview";
import Positions from "./pages/Positions";
import ReviewPage from "./pages/Review";
import Settings from "./pages/Settings";
import Setup, { type SetupStatus } from "./pages/Setup";
import { api } from "./api/client";
import { SkillEditor, SkillList } from "./pages/Skills";
import { StrategyList, StrategyPage } from "./pages/Strategies";
import Triggers from "./pages/Triggers";

const Markets = lazy(() => import("./pages/Markets")); // the chart library is only fetched when the page is opened

/** Nothing behind the sign-in screen is requested until there is a session (or the server runs without login, for development). */
function Gate() {
  const { status, loading } = useAuth();
  const signedIn = !!status && (status.mode === "none" || status.authenticated);
  const [setup, setSetup] = useState<SetupStatus | null>(null);
  const [setupChecked, setSetupChecked] = useState(false);
  const finished = useCallback(() => setSetup(null), []);
  useEffect(() => {
    if (!signedIn) return;
    api
      .get<SetupStatus>("/api/v1/setup/status")
      .then((r) => setSetup(r.wizard ? r : null))
      .catch(() => setSetup(null))
      .finally(() => setSetupChecked(true));
  }, [signedIn]);
  if (loading) return <p role="status" className="muted" style={{ padding: "1rem" }}>Loading…</p>;
  if (status && status.mode !== "none" && !status.authenticated) return <Login />;
  if (!setupChecked) return <p role="status" className="muted" style={{ padding: "1rem" }}>Loading…</p>;
  if (setup) return <Setup initial={setup} onDone={finished} />;
  return (
    <ShellProvider>
      <Routes>
              <Route element={<Shell />}>
                <Route index element={<Overview />} />
                <Route path="triggers" element={<Triggers />} />
                <Route path="decisions" element={<DecisionList />} />
                <Route path="decisions/:id" element={<DecisionPage />} />
                <Route path="desk" element={<Desk />} />
                <Route path="positions" element={<Positions />} />
                <Route path="markets" element={<Suspense fallback={<p role="status">Loading chart…</p>}><Markets /></Suspense>} />
                <Route path="news" element={<News />} />
                <Route path="news-calendar" element={<NewsCalendar />} />
                <Route path="strategies" element={<StrategyList />} />
                <Route path="strategies/:id" element={<StrategyPage />} />
                <Route path="skills" element={<SkillList />} />
                <Route path="skills/:slug" element={<SkillEditor />} />
                <Route path="analytics" element={<Analytics />} />
                <Route path="review" element={<ReviewPage />} />
                <Route path="backtests" element={<Backtests />} />
                <Route path="settings" element={<Settings />} />
                <Route path="account" element={<Account />} />
                <Route path="admin" element={<Admin />} />
                <Route path="*" element={<p>That page does not exist.</p>} />
              </Route>
      </Routes>
    </ShellProvider>
  );
}

export default function App() {
  return (
    <MotionConfig reducedMotion="user">
      <BrowserRouter>
        <ToastProvider>
          <AuthProvider>
            <Gate />
            <CursorFx />
          </AuthProvider>
        </ToastProvider>
      </BrowserRouter>
    </MotionConfig>
  );
}
