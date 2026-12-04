"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import type { ReactNode } from "react";

import {
  type CurrentUser,
  type Role,
  fetchCurrentUser,
  login as loginRequest,
  logout as logoutRequest,
  register as registerRequest,
  roleAtLeast,
} from "@/lib/auth";

type AuthState = {
  /** null while the initial session probe is in flight. */
  user: CurrentUser | null;
  loading: boolean;
  error: string | null;
  login: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  register: (input: {
    email: string;
    display_name: string;
    password: string;
    role: Role;
  }) => Promise<CurrentUser>;
  refresh: () => Promise<void>;
  can: {
    runScenarios: boolean;
    approve: boolean;
    editInventory: boolean;
    atLeast: (role: Role) => boolean;
  };
};

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<CurrentUser | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setUser(await fetchCurrentUser());
      setError(null);
    } catch (err) {
      // A backend that is unreachable is not "you are logged out" — surface it.
      setError((err as Error).message);
      setUser(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const login = useCallback(async (email: string, password: string) => {
    const me = await loginRequest(email, password);
    setUser(me);
    setError(null);
  }, []);

  const logout = useCallback(async () => {
    await logoutRequest();
    setUser(null);
  }, []);

  const register = useCallback(
    async (input: {
      email: string;
      display_name: string;
      password: string;
      role: Role;
    }) => {
      const created = await registerRequest(input);
      // Bootstrap registration signs the new admin in directly.
      await refresh();
      return created;
    },
    [refresh],
  );

  const value = useMemo<AuthState>(() => {
    const role = user?.role;
    return {
      user,
      loading,
      error,
      login,
      logout,
      register,
      refresh,
      can: {
        runScenarios: role ? roleAtLeast(role, "operator") : false,
        approve: role ? roleAtLeast(role, "approver") : false,
        editInventory: role ? roleAtLeast(role, "admin") : false,
        atLeast: (minimum: Role) => (role ? roleAtLeast(role, minimum) : false),
      },
    };
  }, [user, loading, error, login, logout, register, refresh]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
