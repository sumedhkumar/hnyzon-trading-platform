import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api } from "./client";

export interface AuthUser {
  id: string;
  email: string;
  role: "owner" | "trader" | "viewer" | "admin";
  mfa_enabled: boolean;
  mfa_verified: boolean;
  support_session: boolean;
  permissions: string[];
}

export interface AuthStatus {
  mode: "none" | "local" | "jwt";
  setup_required: boolean;
  authenticated: boolean;
  user: AuthUser | null;
  environment: string;
}

interface AuthState {
  status: AuthStatus | null;
  loading: boolean;
  can: (permission: string) => boolean;
  reload: () => Promise<void>;
  login: (email: string, password: string, code?: string) => Promise<void>;
  setup: (email: string, password: string, setupCode: string) => Promise<void>;
  logout: () => Promise<void>;
}

const Ctx = createContext<AuthState | null>(null);

/** When the status endpoint is missing or unreachable the app behaves as before (no sign-in screen); the API still enforces everything. */
export function AuthProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus | null>(null);
  const [loading, setLoading] = useState(true);

  const reload = useCallback(async () => {
    try {
      setStatus(await api.get<AuthStatus>("/api/v1/auth/status"));
    } catch {
      setStatus(null);
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => {
    void reload();
  }, [reload]);

  const value = useMemo<AuthState>(
    () => ({
      status,
      loading,
      can: (permission) => status?.user?.permissions.includes(permission) ?? false,
      reload,
      login: async (email, password, code) => {
        await api.post("/api/v1/auth/login", { email, password, ...(code ? { code } : {}) });
        await reload();
      },
      setup: async (email, password, setupCode) => {
        await api.post("/api/v1/auth/setup", { email, password, setup_code: setupCode });
        await reload();
      },
      logout: async () => {
        await api.post("/api/v1/auth/logout", {});
        await reload();
      },
    }),
    [status, loading, reload],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/** For components that also render in tests and tools without a provider: no provider means "no sign-in in play". */
export function useOptionalAuth(): AuthState | null {
  return useContext(Ctx);
}

export function useAuth(): AuthState {
  const v = useContext(Ctx);
  if (!v) throw new Error("useAuth outside AuthProvider");
  return v;
}
