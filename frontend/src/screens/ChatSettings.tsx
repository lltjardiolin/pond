// Settings → Chat (Figma "07 CHAT"): Claude's sign-in (the same one orchestrator uses), "Sign in with ChatGPT" with a device
// code, and the models new chats start with. Signing in or out of ChatGPT asks for the 10-minute passkey check.
import { useCallback, useEffect, useState } from "react";
import { api, errorText, modelName, type ChatEngine, type ChatEngines, type ChatStorage } from "../api";
import { saveModel, startModel } from "../chatDefaults";
import { ConfirmDialog } from "../ConfirmDialog";
import { Icon } from "../icons";
import { fileSize } from "../mailText";
import { withStepUp } from "../passkey";
import { ClaudeSignIn, type Provider } from "./Orchestrator";
import { orchName } from "../orchestrator.ts";

const LOGIN_POLL_MS = 2000;
interface Login { login_id: string; url: string; code: string }

function Pill({ on, waiting, rejected }: { on: boolean; waiting?: boolean; rejected?: boolean }) {
  if (waiting) return <span className="state-pill state-stuck"><i />Waiting</span>;
  if (rejected) return <span className="state-pill state-stuck"><i />Needs sign-in</span>;
  return on ? <span className="state-pill state-replied"><i />Signed in</span> : <span className="state-pill state-done"><i />Not signed in</span>;
}

function DefaultModel({ engine, engines, enabled, onSaved }: {
  engine: ChatEngine; engines: ChatEngines; enabled: boolean; onSaved: () => void;
}) {
  const models = engines[engine].models;
  const value = startModel(engine, engines) ?? "";
  return (
    <label className="chat-default">
      Default model
      <select value={enabled ? value : ""} disabled={!enabled || !models.length}
        onChange={(e) => { saveModel(engine, e.target.value); onSaved(); }}>
        {!enabled && <option value="">Sign in first</option>}
        {enabled && models.map((m) => <option key={m} value={m}>{modelName(m)}</option>)}
      </select>
    </label>
  );
}

/** Chat files (spec 15.1, Figma 56:6462): the originals kept until their conversation is deleted, of the 300 MB. */
function StorageCard() {
  const [s, setS] = useState<ChatStorage | null>(null);
  const [err, setErr] = useState(false);
  useEffect(() => {
    api.get<ChatStorage>("/api/v2/chat/storage").then(setS, () => setErr(true));
  }, []);
  if (err) return <div className="card chat-storage"><b>Chat files</b><p className="note note-error small" role="alert">Couldn't load how much is stored.</p></div>;
  if (!s) return null;
  const pct = s.cap ? Math.min(100, Math.round((s.used / s.cap) * 100)) : 0;
  const mb = (n: number) => `${Math.round(n / (1024 * 1024))} MB`;
  return (
    <div className="card chat-storage">
      <div className="chat-storage-head"><b className="grow">Chat files</b><span>{s.used >= 1024 * 1024 ? mb(s.used) : fileSize(s.used)} of {mb(s.cap)}</span></div>
      <span className={`chat-storage-bar${s.used >= s.cap ? " full" : ""}`} role="meter" aria-label="Chat files stored" aria-valuemin={0}
        aria-valuemax={s.cap} aria-valuenow={s.used}><span style={{ width: `${pct}%` }} /></span>
      <p className="meta">Originals stay until you delete their conversation. Remove one file from its menu to free space early.
        {s.used >= s.cap && " Your storage is full: new files are refused until you free space."}</p>
      {(s.conversations?.length ?? 0) > 0 && (
        <ul className="chat-storage-list">
          {s.conversations!.map((c) => (
            <li key={c.id}><span className="grow">{c.title || "New chat"}</span>
              <span className="meta">{fileSize(c.used)} · {c.files} file{c.files === 1 ? "" : "s"}</span></li>
          ))}
        </ul>
      )}
    </div>
  );
}

export default function ChatSettings() {
  const [engines, setEngines] = useState<ChatEngines | null>(null);
  const [providers, setProviders] = useState<Provider[] | null>(null);
  const [login, setLogin] = useState<Login | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [confirmOut, setConfirmOut] = useState(false);
  const [reauth, setReauth] = useState(false);  // "Sign in again" for Claude while a token is stored
  const [, setTick] = useState(0);  // re-render after a default model is saved on this device

  const load = useCallback(async () => {
    try { setEngines(await api.get<ChatEngines>("/api/v2/chat/engines")); } catch (e) { setErr(errorText(e, "Couldn't load the sign-ins.")); }
    try { setProviders((await api.get<{ data: Provider[] }>("/api/v2/orchestrator/providers")).data); } catch { setProviders([]); }
  }, []);
  useEffect(() => { load(); }, [load]);

  // While the device code is out, ask every 2 s whether the sign-in finished.
  useEffect(() => {
    if (!login) return;
    let stopped = false;
    const t = window.setInterval(async () => {
      try {
        const r = await api.get<{ status: string; signed_in: boolean }>(`/api/v2/chat/chatgpt/login/${encodeURIComponent(login.login_id)}`);
        if (stopped) return;
        if (r.status === "done" || r.signed_in) { setLogin(null); setMsg("Signed in to ChatGPT."); load(); }
        else if (r.status === "failed") { setLogin(null); setErr("The ChatGPT sign-in did not finish. Try again."); }
        else if (r.status === "unknown") { setLogin(null); setErr("That sign-in expired. Start again."); }
      } catch { /* transient; keep asking */ }
    }, LOGIN_POLL_MS);
    return () => { stopped = true; window.clearInterval(t); };
  }, [login, load]);

  async function run(fn: () => Promise<void>, fallback: string) {
    setErr(null);
    setMsg(null);
    setBusy(true);
    try { await fn(); } catch (e) { setErr(errorText(e, fallback)); } finally { setBusy(false); }
  }
  const signIn = () => run(async () => {
    const r = await withStepUp(() => api.post<Login>("/api/v2/chat/chatgpt/login"));
    setLogin(r);
  }, "Couldn't start the ChatGPT sign-in. Try again.");
  // The dialog closes either way, so a failure (a cancelled passkey, a server error) shows in the card, not under it.
  const signOut = () => run(async () => {
    try { await withStepUp(() => api.del("/api/v2/chat/chatgpt/login")); } finally { setConfirmOut(false); }
    setMsg("Signed out of ChatGPT.");
    await load();
  }, "Couldn't sign out. Try again.");
  const copy = (value: string, what: string) =>
    navigator.clipboard?.writeText(value).then(() => setMsg(`${what} copied.`), () => setErr("Couldn't copy. Select it and copy it instead."));

  if (!engines) {
    return <div className="chat-settings">{err ? <p className="note note-error" role="alert">{err}</p> : <p className="muted">Loading…</p>}</div>;
  }
  const subscription = providers?.find((p) => p.kind === "claude_subscription" && p.signed_in);
  const rejected = Boolean(engines.claude.signed_in && engines.claude.needs_sign_in);
  const gpt = engines.chatgpt;
  // The orchestrator runs on this same sign-in when the owner chose ChatGPT for it (the orchestrator → Models).
  const orchOnChatgpt = Boolean(providers?.some((p) => p.kind === "chatgpt_subscription" && p.is_default));
  // Only an https link from the server is shown as a link.
  const safeUrl = login && /^https:\/\//i.test(login.url) ? login.url : null;

  return (
    <div className="chat-settings">
      <div className="chat-settings-col">
        <p className="conn-eyebrow muted-eyebrow wide-only">CLAUDE</p>
        {engines.claude.signed_in || !providers ? (
          <div className="card chat-engine-card">
            <div className="chat-engine-head">
              <span className="chat-mark chat-claude" aria-hidden>C</span>
              <div className="grow"><b>Claude</b><p className="meta">Your Claude sign-in, the same one {orchName()} uses</p></div>
              <Pill on={engines.claude.signed_in} rejected={rejected} />
            </div>
            {rejected && <p className="note note-warn small" role="status">Claude refused the stored sign-in on the last reply
              (it expired or was revoked). Sign in again to replace it.</p>}
            <DefaultModel engine="claude" engines={engines} enabled={engines.claude.signed_in} onSaved={() => setTick((n) => n + 1)} />
            {engines.claude.signed_in && providers && !reauth && (
              <div className="card-actions">
                <button className={rejected ? "primary big" : "big"} onClick={() => setReauth(true)}>Sign in again</button>
              </div>
            )}
          </div>
        ) : null}
        {providers && (!engines.claude.signed_in || reauth) && <>
          {/* Finishing a sign-in replaces the stored token on the same Claude subscription. */}
          <ClaudeSignIn provider={engines.claude.signed_in ? undefined : subscription}
            reload={() => { setReauth(false); load(); }} />
          {engines.claude.signed_in && <button className="link strong" onClick={() => setReauth(false)}>Keep the current sign-in</button>}
        </>}
        <p className="meta wide-only">Both can only read: documents, agent status, tracker, sessions and waiting cards. Only {orchName()} acts.
          New chats start with these models; this device remembers them.</p>
      </div>

      <div className="chat-settings-col">
        <p className="conn-eyebrow muted-eyebrow wide-only">CHATGPT</p>
        <div className={`card chat-engine-card${login ? " waiting" : ""}`}>
          <div className="chat-engine-head">
            <span className="chat-mark chat-chatgpt" aria-hidden>G</span>
            <div className="grow"><b>ChatGPT</b><p className="meta">Your own ChatGPT account</p></div>
            <Pill on={gpt.signed_in} waiting={Boolean(login)} />
          </div>
          {login ? <>
            <div className="chat-step">
              <p className="chat-step-label">1. Open this page</p>
              <div className="chat-link-box">
                {safeUrl ? <a className="ext-link grow" href={safeUrl} target="_blank" rel="noopener noreferrer">
                  <Icon name="ext" size={16} />{safeUrl.replace(/^https:\/\//i, "")}</a> : <span className="grow">{login.url}</span>}
                <button className="icon-btn chat-copy" aria-label="Copy the link" onClick={() => copy(login.url, "Link")}><Icon name="copy" size={16} /></button>
              </div>
            </div>
            <div className="chat-step">
              <p className="chat-step-label">2. Enter this code</p>
              <div className="code-box">
                <span className="meta">Code</span>
                <p className="code-value chat-code">{login.code}</p>
                <button className="link chat-copy-code" onClick={() => copy(login.code, "Code")}><Icon name="copy" size={14} />Copy code</button>
              </div>
            </div>
            <div className="chat-wait">
              <span className="chat-dots" aria-hidden><i /><i /><i /></span>
              <span className="grow muted">Waiting for you to finish on ChatGPT</span>
              <button className="link strong" onClick={() => setLogin(null)}>Cancel</button>
            </div>
          </> : gpt.signed_in ? <>
            <dl className="conn-details"><div><dt>Tools</dt><dd>{gpt.tools ? "Read-only" : "Talk only"}</dd></div></dl>
            {!gpt.tools && <p className="chat-note">Tools are off for ChatGPT on this server</p>}
          </> : <>
            <p className="chat-engine-copy">Sign in to talk with ChatGPT in Chat. Its replies use your ChatGPT plan.</p>
            <button className="primary big" disabled={busy} onClick={signIn}>{busy ? "Starting…" : "Sign in with ChatGPT"}</button>
          </>}
          <DefaultModel engine="chatgpt" engines={engines} enabled={gpt.signed_in} onSaved={() => setTick((n) => n + 1)} />
          {gpt.signed_in && !login && <button className="chat-signout" disabled={busy} onClick={() => setConfirmOut(true)}>Sign out</button>}
          {err && <p className="note note-error small" role="alert">{err}</p>}
          {msg && <p className="note small" role="status">{msg}</p>}
        </div>
        <StorageCard />
        <p className="meta narrow-only-flex">New chats start with these models. You can change them in each chat. This device remembers them.</p>
      </div>

      {confirmOut && (
        <ConfirmDialog title="Sign out of ChatGPT?" body={"ChatGPT stops answering in Chat until you sign in again. Your chats stay."
          + (orchOnChatgpt ? ` ${orchName()} also stops using ChatGPT and answers on Claude until you sign in again.` : "")}
          confirm="Sign out" danger busy={busy} onConfirm={signOut} onClose={() => setConfirmOut(false)} />
      )}
    </div>
  );
}
