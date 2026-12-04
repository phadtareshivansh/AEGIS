"use client";

import { useState } from "react";
import { motion } from "framer-motion";

import { AuthError } from "@/lib/auth";
import { useAuth } from "./AuthProvider";

const EASE = [0.22, 1, 0.36, 1] as const;

type Mode = "login" | "register";

/**
 * Sign-in / first-account creation.
 *
 * The first account on a fresh deployment becomes the admin (the backend
 * enforces this); every later registration requires an admin, so the register
 * form is only shown to signed-out visitors and admins.
 */
export default function LoginPanel() {
  const { login, register, error: authError } = useAuth();
  const [mode, setMode] = useState<Mode>("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [role, setRole] = useState<"operator" | "approver" | "admin" | "viewer">(
    "operator",
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      if (mode === "login") {
        await login(email.trim(), password);
      } else {
        await register({
          email: email.trim(),
          display_name: displayName.trim(),
          password,
          role,
        });
      }
    } catch (err) {
      const message =
        err instanceof AuthError
          ? err.status === 401
            ? "Invalid email or password."
            : err.message
          : (err as Error).message;
      setError(message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.5, ease: EASE }}
      className="mx-auto w-full max-w-md border border-white/10 bg-background/60 p-8 backdrop-blur"
    >
      <p className="font-mono text-[11px] tracking-[0.35em] text-accent">
        {mode === "login" ? "SIGN IN" : "CREATE ACCOUNT"}
      </p>
      <h2 className="mt-3 font-display text-2xl font-extrabold tracking-tight">
        {mode === "login" ? "Operator access" : "Register a responder"}
      </h2>
      <p className="mt-2 font-mono text-[11px] leading-relaxed tracking-wider text-muted">
        {mode === "login"
          ? "Approvals are attributed to your account, not a typed name."
          : "The first account created becomes the admin. After that, only an admin can add accounts."}
      </p>

      <form onSubmit={submit} className="mt-6 flex flex-col gap-3">
        {mode === "register" && (
          <input
            value={displayName}
            onChange={(e) => setDisplayName(e.target.value)}
            placeholder="Display name *"
            autoComplete="name"
            required
            className="w-full border border-white/15 bg-background/60 px-3 py-2 font-mono text-xs outline-none placeholder:text-muted focus:border-accent"
          />
        )}
        <input
          type="email"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          placeholder="Email *"
          autoComplete="username"
          required
          className="w-full border border-white/15 bg-background/60 px-3 py-2 font-mono text-xs outline-none placeholder:text-muted focus:border-accent"
        />
        <input
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          placeholder="Password *"
          autoComplete={mode === "login" ? "current-password" : "new-password"}
          required
          className="w-full border border-white/15 bg-background/60 px-3 py-2 font-mono text-xs outline-none placeholder:text-muted focus:border-accent"
        />
        {mode === "register" && (
          <label className="flex items-center justify-between gap-3 font-mono text-[11px] tracking-wider text-muted">
            ROLE
            <select
              value={role}
              onChange={(e) => setRole(e.target.value as typeof role)}
              className="border border-white/15 bg-background px-2 py-1.5 font-mono text-xs text-foreground outline-none focus:border-accent"
            >
              <option value="viewer">viewer — read only</option>
              <option value="operator">operator — run scenarios</option>
              <option value="approver">approver — approve / override</option>
              <option value="admin">admin — manage everything</option>
            </select>
          </label>
        )}

        {(error ?? authError) && (
          <p className="border border-red-500/40 bg-red-500/5 px-3 py-2 font-mono text-[11px] leading-relaxed text-red-300">
            {error ?? authError}
          </p>
        )}

        <button
          type="submit"
          disabled={busy}
          className="mt-2 border border-accent bg-accent px-5 py-2.5 font-display text-xs font-bold tracking-tight text-background transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
        >
          {busy ? "Working…" : mode === "login" ? "Sign in" : "Create account"}
        </button>
      </form>

      <button
        onClick={() => {
          setMode(mode === "login" ? "register" : "login");
          setError(null);
        }}
        className="mt-4 font-mono text-[11px] tracking-wider text-muted underline-offset-4 hover:text-foreground hover:underline"
      >
        {mode === "login" ? "Need an account? Register" : "Already registered? Sign in"}
      </button>
    </motion.div>
  );
}
