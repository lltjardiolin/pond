// The `connect` card (Release 3.4 Task 12, spec 18.3; Figma 122:14356, 122:14561, 124:14587): connecting an outside
// service from the catalog. It shows the catalog's facts, then two steps: 1 "Confirm it's you" (a passkey check that
// opens the server's 10-minute window) and 2 the API key, in a password field that stays disabled until step 1 passed.
// "Check and connect" posts the key to POST /api/v2/connect/{id}/key, the only place it is ever sent; the server
// checks it with one free call and stores it in the vault only if the service accepts it.
//
// The key is never kept: it lives only in the DOM field (no React state, no storage, no URL; the input has no name, so
// even a native form submit could not carry it), is read once on submit, and the field is emptied on every outcome
// (connected, refused, unreachable, an error, the passkey window running out) and when the card unmounts. No message
// here ever quotes it; the server sends back only its last four characters.
import { useEffect, useRef, useState } from "react";
import { api, ApiError, errorText, type ConnectorStatus, type Proposal } from "./api";
import {
  expiresText, keyEnding, keyShapeOk, passkeyCheckedText, problemOf, problemText, STEP_UP_MS,
} from "./connectText";
import { When } from "./components";
import { Icon } from "./icons";
import { needsStepUp, stepUp } from "./passkey";

import { orchName } from "./orchestrator.ts";
const connectorOf = (p: Proposal) => (typeof p.payload?.connector === "string" ? p.payload.connector : "");

/** The catalog entry for the card's connector: given by Settings, else read once from GET /api/v2/connect. */
function useEntry(id: string, given?: ConnectorStatus | null): ConnectorStatus | null {
  const [fetched, setFetched] = useState<ConnectorStatus | null>(null);
  useEffect(() => {
    if (given || !id) return;
    let live = true;
    api.get<{ data: ConnectorStatus[] }>("/api/v2/connect")
      .then((r) => { if (live) setFetched(r.data.find((x) => x.id === id) ?? null); })
      .catch(() => { /* the card still works from its own title; facts read "not known" */ });
    return () => { live = false; };
  }, [id, given]);
  return given ?? fetched;
}

export default function ConnectCard({ p, onChange, entry: given, inline = false, onConnected }: {
  p: Proposal; onChange: (p: Proposal) => void;
  /** Settings passes the entry it already has. */
  entry?: ConnectorStatus | null;
  /** In an orchestrator thread: the compact card of Figma 124:14587. */
  inline?: boolean;
  /** After the server stored the key (Settings reloads its list). */
  onConnected?: () => void;
}) {
  const id = connectorOf(p);
  const entry = useEntry(id, given);
  const name = entry?.name ?? (p.title.replace(/^Connect\s+/, "") || "the service");
  const [checkedAt, setCheckedAt] = useState<number | null>(null);
  const [phase, setPhase] = useState<"idle" | "passkey" | "checking" | "denying">("idle");
  const [problem, setProblem] = useState<string | null>(null);
  const [filled, setFilled] = useState(false);  // whether the field has anything in it; never what
  const [last4, setLast4] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const field = useRef<HTMLInputElement | null>(null);

  const clearField = () => {
    if (field.current) field.current.value = "";
    setFilled(false);
  };

  // The field is emptied when the card goes away, whatever it held.
  useEffect(() => {
    const el = field.current;
    return () => { if (el) el.value = ""; };
  }, []);

  // The server's passkey window is 10 minutes: after that step 2 closes again and the field is emptied.
  useEffect(() => {
    if (checkedAt === null) return;
    const t = window.setTimeout(() => {
      setCheckedAt(null);
      if (field.current) field.current.value = "";
      setFilled(false);
    }, Math.max(0, checkedAt + STEP_UP_MS - Date.now()));
    return () => window.clearTimeout(t);
  }, [checkedAt]);

  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(t);
  }, []);

  // --- decided or closed ---------------------------------------------------------------------------------------
  if (p.status === "approved") {
    const tail = last4 ?? entry?.last4 ?? null;
    return (
      <div className="connect-done" role="status">
        <Icon name="checkGreen" size={16} />
        <p className="small">{tail ? `Connected · ${keyEnding(tail)}.` : `${name} is connected.`} The card is cleared; the key is only in the vault.
          {p.decided_at && <span className="muted"> · <When iso={p.decided_at} /></span>}</p>
      </div>
    );
  }
  if (p.status !== "proposed") {
    const why = p.status === "dismissed" ? "You said no. Nothing was stored."
      : p.status === "expired" ? "Expired after 24 hours. Nothing was stored."
      : `Not allowed: ${p.refusal_reason ?? "refused"}. Nothing was stored.`;
    return <div className="card-closed"><p className="small"><b>{p.title}</b></p><p className="small muted">{why}</p></div>;
  }

  const busy = phase !== "idle";
  const step2 = checkedAt !== null;

  async function confirm() {
    setPhase("passkey");
    setProblem(null);
    try {
      await stepUp();
      setCheckedAt(Date.now());
      window.setTimeout(() => field.current?.focus(), 0);
    } catch {
      setProblem("Couldn't confirm it was you. Nothing was sent; try the passkey again.");
    } finally {
      setPhase("idle");
    }
  }

  async function connect(e: React.FormEvent) {
    e.preventDefault();
    const el = field.current;
    if (!el || !step2 || busy || !id) return;
    const key = el.value;
    if (!keyShapeOk(key)) {
      clearField();
      setProblem(problemText("shape", name));
      return;
    }
    setPhase("checking");
    setProblem(null);
    el.readOnly = true;
    try {
      const r = await api.post<{ last4?: unknown }>(`/api/v2/connect/${encodeURIComponent(id)}/key`, { card_id: p.id, key });
      setLast4(typeof r.last4 === "string" ? r.last4.slice(-4) : null);
      onChange({ ...p, status: "approved", nonce: null, decided_at: new Date().toISOString() });
      onConnected?.();
    } catch (ex) {
      const kind = problemOf(ex instanceof ApiError ? ex.status : null, needsStepUp(ex));
      if (kind === "passkey") setCheckedAt(null);
      // "other" (a 403 device hold, say) quotes the server's own wording, which is built from fixed text, never the key
      setProblem(problemText(kind, name, kind === "other" ? errorText(ex, "") : undefined));
    } finally {
      el.readOnly = false;
      el.value = "";
      setFilled(false);
      setPhase("idle");
    }
  }

  async function deny() {
    if (!p.nonce) return;
    setPhase("denying");
    setProblem(null);
    clearField();
    try {
      await api.post(`/api/v2/proposals/${encodeURIComponent(p.id)}/dismiss`, { nonce: p.nonce });
      onChange({ ...p, status: "dismissed", nonce: null });
    } catch (ex) {
      setProblem(errorText(ex, "Couldn't deny the card. Try again."));
    } finally {
      setPhase("idle");
    }
  }

  const reads = entry ? `${entry.reads.split(":")[0]} (read only)` : "Not known";
  const hosts = entry?.hosts?.length ? entry.hosts.join(", ") : "Not known";
  const asked = p.turn_id ? `Asked in ${orchName()}` : "Asked by you in Settings";
  const refused = problem !== null;
  return (
    <form className={`connect-card${inline ? " connect-inline" : ""}`} method="post" autoComplete="off" noValidate onSubmit={connect}
      aria-label={`Connect ${name}`}>
      <p className="connect-eyebrow">Connect · waiting for you</p>
      <div className="connect-head">
        {!inline && <span className="key-badge"><Icon name="key" size={20} /></span>}
        {inline && <Icon name="key" size={20} />}
        <div className="grow">
          <p className="connect-title">Connect {name}?</p>
          {!inline && <p className="meta">{asked} · {expiresText(p.expires_at, now)}</p>}
        </div>
      </div>
      {inline ? (
        <p className="small muted">{entry ? `${entry.runs_it.split(",")[0]} · people and company search · read only · ${hosts} · ${entry.cap} calls a day`
          : `${asked} · ${expiresText(p.expires_at, now)}`}</p>
      ) : (
        <dl className="connect-facts">
          <div><dt>Runs at</dt><dd>{hosts}</dd></div>
          <div><dt>Reads</dt><dd>{reads}</dd></div>
          <div><dt>Key goes to</dt><dd>The vault on this box, for you only</dd></div>
        </dl>
      )}
      <div className="connect-step">
        <p className="connect-step-title grow"><span className="step-n">1</span>Confirm it’s you</p>
        {step2 ? <span className="pill pill-ok vault-pill"><i aria-hidden />{inline ? "Passkey checked" : passkeyCheckedText(checkedAt ?? now)}</span>
          : <button type="button" className="primary" disabled={busy} onClick={confirm}>{phase === "passkey" ? "Checking…" : "Use passkey"}</button>}
      </div>
      <div className="connect-step-2">
        <p className="connect-step-title"><span className="step-n">2</span>Paste the API key</p>
        {!inline && <label className="connect-label" htmlFor={`key-${p.id}`}>{name} API key</label>}
        <div className={`key-field${!step2 ? " off" : ""}${refused && step2 ? " bad" : ""}`}>
          <Icon name="lockKey" size={20} />
          <input ref={field} id={`key-${p.id}`} type="password" autoComplete="off" autoCorrect="off" autoCapitalize="off"
            spellCheck={false} data-lpignore="true" data-1p-ignore="true" data-bwignore="true"
            aria-label={`${name} API key`} disabled={!step2 || phase === "denying"} maxLength={200}
            placeholder={step2 ? "Paste the key" : "Confirm it’s you first"}
            onInput={(ev) => setFilled(ev.currentTarget.value.length > 0)} />
        </div>
        {phase === "checking" && <span className="pill pill-accent vault-pill connect-checking" role="status"><i aria-hidden />Checking with one free search…</span>}
        {problem && <p className="connect-problem small" role="alert">{problem}</p>}
        {!inline && <p className="small muted">It goes straight to the vault and is never shown again. It never enters chat, prompts or
          logs. We check it with one free search first.</p>}
      </div>
      <div className="connect-actions">
        <button type="submit" className="primary big grow" disabled={busy || !step2 || !filled}>
          {phase === "checking" ? "Checking…" : refused && step2 ? "Try again" : "Check and connect"}</button>
        <button type="button" className="big" disabled={busy || !p.nonce} onClick={deny}>Deny</button>
      </div>
    </form>
  );
}
