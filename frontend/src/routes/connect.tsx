import { createFileRoute, useNavigate } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useAuth } from "@/contexts/auth-context";
import { approveConnection } from "@/lib/api";
import { Logo } from "@/keeps/ui";

// Consent screen for the Claude connector. The backend's /authorize sends the browser here with
// the sign-in request packed into one opaque `request` value. Allow posts it back (it is fully
// validated there) and returns to Claude with a one-time code. Only ever redirect to the URL the
// API returns, never to an address read from `request`.
export const Route = createFileRoute("/connect")({
  validateSearch: (s: Record<string, unknown>): { request?: string } => ({
    request: typeof s.request === "string" ? s.request : undefined,
  }),
  component: ConnectPage,
});

// Decoded only to word the warning below; null means the link is damaged.
function returnsToThisComputer(request: string | undefined): boolean | null {
  try {
    const { redirect_uri } = JSON.parse(atob(request!.replace(/-/g, "+").replace(/_/g, "/")));
    return ["localhost", "127.0.0.1"].includes(new URL(redirect_uri).hostname);
  } catch {
    return null;
  }
}

function ConnectPage() {
  const { user, loading } = useAuth();
  const navigate = useNavigate();
  const { request } = Route.useSearch();
  const local = returnsToThisComputer(request);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!loading && !user) {
      navigate({
        to: "/login",
        search: { redirect: `${window.location.pathname}${window.location.search}` },
      });
    }
  }, [user, loading, navigate]);

  if (loading || !user) {
    return (
      <main className="center-screen">
        <Logo />
      </main>
    );
  }

  if (!request || local === null) {
    return (
      <main className="center-screen">
        <Logo />
        <h1>Start from Claude</h1>
        <p>This page finishes connecting Claude to Keeps. Open Claude and connect Keeps there.</p>
        <a href="/" className="secondary">
          Back to your library
        </a>
      </main>
    );
  }

  const handleAllow = async () => {
    setBusy(true);
    setError(null);
    try {
      window.location.assign(await approveConnection(request));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't connect. Please try again.");
      setBusy(false);
    }
  };

  return (
    <main className="center-screen">
      <Logo />
      <h1>Let Claude read your notes?</h1>
      <p>
        Claude will be able to search and read every note saved by <strong>{user.email}</strong>. It
        can't add, change or delete anything. You can disconnect it in Settings.
      </p>
      {local && (
        <p>
          This request comes from an app on this computer. Only allow it if you just started
          connecting Keeps from Claude Code.
        </p>
      )}
      <div className="settings-actions">
        <button
          type="button"
          className="secondary"
          onClick={() => navigate({ to: "/" })}
          disabled={busy}
        >
          Cancel
        </button>
        <button type="button" className="primary" onClick={handleAllow} disabled={busy}>
          {busy ? "Connecting…" : "Allow"}
        </button>
      </div>
      {error && (
        <p className="login-error" role="alert">
          {error}
        </p>
      )}
    </main>
  );
}
