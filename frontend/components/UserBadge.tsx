"use client";

import { useState } from "react";

import { useAuth } from "./AuthProvider";

const ROLE_LABEL: Record<string, string> = {
  viewer: "READ ONLY",
  operator: "OPERATOR",
  approver: "APPROVER",
  admin: "ADMIN",
};

/**
 * Current user + role + sign out.
 *
 * Shown in the header so the person approving a resolution is always visible
 * on screen — attribution is the whole point of Prompt 19.
 */
export default function UserBadge() {
  const { user, logout, loading } = useAuth();
  const [busy, setBusy] = useState(false);

  if (loading) {
    return (
      <span className="font-mono text-[11px] tracking-widest text-muted">
        CHECKING SESSION…
      </span>
    );
  }

  if (!user) {
    return (
      <span className="font-mono text-[11px] tracking-widest text-muted">
        NOT SIGNED IN
      </span>
    );
  }

  async function signOut() {
    if (busy) return;
    setBusy(true);
    try {
      await logout();
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex items-center gap-3">
      <div className="text-right leading-tight">
        <p className="font-mono text-[11px] tracking-wider text-foreground">
          {user.display_name}
        </p>
        <p className="font-mono text-[10px] tracking-[0.25em] text-accent">
          {ROLE_LABEL[user.role] ?? user.role.toUpperCase()}
        </p>
      </div>
      <button
        onClick={signOut}
        disabled={busy}
        className="border border-white/15 px-3 py-1.5 font-mono text-[10px] tracking-widest text-muted transition-colors hover:border-accent/60 hover:text-foreground disabled:opacity-40"
      >
        {busy ? "…" : "SIGN OUT"}
      </button>
    </div>
  );
}
