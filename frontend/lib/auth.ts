/**
 * Identity for the browser (Prompt 19).
 *
 * The session token lives in an httpOnly cookie the backend sets on login —
 * JavaScript never sees it, and nothing is written to localStorage. Every
 * request that needs identity therefore just needs `credentials: "include"`.
 */

export const API_BASE = (
  process.env.NEXT_PUBLIC_BACKEND_URL ?? "http://localhost:8000"
).replace(/\/+$/, "");

export type Role = "viewer" | "operator" | "approver" | "admin";

export type CurrentUser = {
  id: string;
  email: string;
  display_name: string;
  role: Role;
  permissions: {
    run_scenarios: boolean;
    approve: boolean;
    edit_inventory: boolean;
  };
};

/** Ordered ladder — mirrors `auth.ROLE_ORDER` on the backend. */
export const ROLE_ORDER: Role[] = ["viewer", "operator", "approver", "admin"];

export function roleAtLeast(role: Role, minimum: Role): boolean {
  return ROLE_ORDER.indexOf(role) >= ROLE_ORDER.indexOf(minimum);
}

export class AuthError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  const text = await res.text();
  const body = text ? JSON.parse(text) : null;
  if (!res.ok) {
    throw new AuthError(body?.detail ?? `HTTP ${res.status}`, res.status);
  }
  return body as T;
}

/** Current user, or null when there is no live session (401 is expected). */
export async function fetchCurrentUser(): Promise<CurrentUser | null> {
  try {
    return await request<CurrentUser>("/auth/me");
  } catch (err) {
    if (err instanceof AuthError && err.status === 401) return null;
    throw err;
  }
}

export function login(email: string, password: string): Promise<CurrentUser> {
  return request<CurrentUser>("/auth/login", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
}

export async function logout(): Promise<void> {
  await request("/auth/logout", { method: "POST" });
}

/**
 * Registration. The first ever account bootstraps as admin regardless of the
 * requested role; every later account requires an authenticated admin.
 */
export function register(input: {
  email: string;
  display_name: string;
  password: string;
  role: Role;
}): Promise<CurrentUser> {
  return request<CurrentUser>("/auth/register", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export type UserSummary = {
  id: string;
  email: string;
  display_name: string;
  role: Role;
  created_at: string;
};

export function listUsers(): Promise<UserSummary[]> {
  return request<UserSummary[]>("/auth/users");
}

export function changeRole(userId: string, role: Role): Promise<UserSummary> {
  return request<UserSummary>(`/auth/users/${userId}/role`, {
    method: "PATCH",
    body: JSON.stringify({ role }),
  });
}
