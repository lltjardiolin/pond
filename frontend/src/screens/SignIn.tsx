import { useState } from "react";
import { ApiError } from "../api";
import { registerPasskey, signInWithPasskey } from "../passkey";

function guessDevice(): string {
  const ua = navigator.userAgent;
  if (/iPad|Macintosh/.test(ua) && "ontouchend" in document) return "iPad";
  if (/iPhone/.test(ua)) return "iPhone";
  if (/Android/.test(ua)) return "Android";
  if (/Windows/.test(ua)) return "Windows PC";
  if (/Macintosh/.test(ua)) return "Mac";
  return "Device";
}

export default function SignIn({ hasOwner, invite, onSignedIn }:
  { hasOwner: boolean; invite: string | null; onSignedIn: () => void }) {
  const [token, setToken] = useState("");
  const [label, setLabel] = useState(guessDevice());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function run(fn: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await fn();
      onSignedIn();
    } catch (e) {
      if (e instanceof ApiError) setError(String(e.detail));
      else if (e instanceof Error && e.name === "NotAllowedError") setError("Passkey request was cancelled.");
      else setError(e instanceof Error ? e.message : "Something went wrong.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="signin">
      <div className="signin-card">
        <img className="signin-logo" src="/icons/icon-512.png" alt="Pond" width={152} height={152} />
        <h1 className="visually-hidden">Pond</h1>
        {invite ? (
          <form onSubmit={(e) => { e.preventDefault(); run(async () => {
            await registerPasskey(label, undefined, invite);
            await signInWithPasskey();
          }); }}>
            <p className="muted">You've been invited to Pond. Create your own passkey on this device
              (Face ID, Touch ID, Windows Hello PIN or a security key). The invite works once and expires after 24 hours.</p>
            <label>This device<input value={label} onChange={(e) => setLabel(e.target.value)} maxLength={80} /></label>
            <button className="primary big" disabled={busy}>
              {busy ? "Waiting for passkey…" : "Create my passkey and sign in"}
            </button>
            <p className="muted small">Already joined? Use "Sign in" on your usual device instead.</p>
          </form>
        ) : hasOwner ? (
          <>
            <p className="muted">Sign in with your passkey: Face ID, Touch ID, Windows Hello PIN or a security key.
              No passkey on this computer? Choose "Use a phone or tablet" and scan the code with your phone.</p>
            <button className="primary big" disabled={busy} onClick={() => run(signInWithPasskey)}>
              {busy ? "Waiting for passkey…" : "Sign in with passkey"}
            </button>
          </>
        ) : (
          <form onSubmit={(e) => { e.preventDefault(); run(async () => {
            await registerPasskey(label, token.trim());
            await signInWithPasskey();
          }); }}>
            <p className="muted">First-time setup. Paste the one-time setup code from the server
              (<code>uacc-admin bootstrap</code>), then create your passkey.</p>
            <label>Setup code<input value={token} onChange={(e) => setToken(e.target.value)}
              autoComplete="off" spellCheck={false} required /></label>
            <label>This device<input value={label} onChange={(e) => setLabel(e.target.value)} maxLength={80} /></label>
            <button className="primary big" disabled={busy || !token.trim()}>
              {busy ? "Waiting for passkey…" : "Create passkey and sign in"}
            </button>
          </form>
        )}
        {error && <p className="note note-error" role="alert">{error}</p>}
      </div>
    </main>
  );
}
