"use client";

import type { ReactNode } from "react";

import { useAuth } from "./AuthProvider";

/**
 * Renders the live operational surface only for a signed-in user.
 *
 * Signed-out visitors still get the landing content (what AEGIS is, how it
 * works) — they just cannot run or approve anything, which is also enforced
 * server-side. The prompt panel is shown in place of the live feed.
 */
export default function SessionGate({
  signedOut,
  children,
}: {
  signedOut: ReactNode;
  children: ReactNode;
}) {
  const { user, loading } = useAuth();

  if (loading) {
    return null;
  }

  if (!user) {
    return (
      <section className="border-t border-white/10 px-6 py-20 md:px-12" id="signin">
        {signedOut}
      </section>
    );
  }

  return <>{children}</>;
}
