"use client"

import { useEffect } from "react"

const SESSION_CHECK_INTERVAL_MS = 15_000

export default function SessionRevocationMonitor() {
  useEffect(() => {
    let inFlight = false

    async function checkSession() {
      if (inFlight || document.visibilityState !== "visible") return
      inFlight = true
      try {
        const response = await fetch("/api/auth/session", {
          cache: "no-store",
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        })
        if (!response.ok) return
        const session: unknown = await response.json()
        const onLoginRoute = window.location.pathname === "/login" || window.location.pathname.startsWith("/login/")
        if (session && typeof session === "object" && "error" in session &&
            session.error === "RefreshTokenError" && !onLoginRoute) {
          window.location.replace("/login?error=session_ended")
        }
      } catch {
        // A temporary network failure should not interrupt the current screen.
      } finally {
        inFlight = false
      }
    }

    const interval = window.setInterval(() => void checkSession(), SESSION_CHECK_INTERVAL_MS)
    document.addEventListener("visibilitychange", checkSession)
    void checkSession()
    return () => {
      window.clearInterval(interval)
      document.removeEventListener("visibilitychange", checkSession)
    }
  }, [])

  return null
}
