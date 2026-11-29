// Settings → Connections and the consent card (Figma "06 Connector"; Release 3.4 row 12 adds "Outside services":
// 122:14356, 122:14561, 122:14775). A pending request comes from Claude or ChatGPT adding the connector. Matching the short code against the one the app shows is the only thing that stops a
// stranger's request being approved, so it is its own explicit step: Approve stays off until "Codes match" is tapped.
import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, errorText, type ConnApp, type Connection, type ConnectorStatus, type PendingRequest, type Proposal } from "../api";
import ConnectCard from "../ConnectCard";
import {
  actionLabel, callsPercent, callsText, capReached, connectedLine, creditsText, limitsText,
} from "../connectText";
import { ago } from "../format";
import { Icon } from "../icons";
import { withStepUp } from "../passkey";
import { appName, appTitle, CONNECTOR_URL, decidedLine, decidedOutcome, type Outcome } from "../connectorText";
import { orchName, orchTag } from "../orchestrator.ts";

const POLL_MS = 5000;
const lowerFirst = (t: string) => t.charAt(0).toLowerCase() + t.slice(1);
const shortDate = (iso: string) => new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short" });


/** Seconds left, counting down from what the server said when it answered. */
function useSecondsLeft(expiresIn: number): number {
  const [left, setLeft] = useState(expiresIn);
  useEffect(() => {
    const until = Date.now() + expiresIn * 1000;
    setLeft(expiresIn);
    const t = window.setInterval(() => setLeft(Math.max(0, Math.round((until - Date.now()) / 1000))), 1000);
    return () => window.clearInterval(t);
  }, [expiresIn]);
  return left;
}

// The tools the server grants (req.tools), grouped the way the spec groups them. A tool this screen does not know
// is still listed, by name, under "Other", so the consent card can never describe less than is granted.
const GROUPS = (): { id: string; chip: string; cls: string; tools: Record<string, string> }[] => [
  { id: "read", chip: "READ", cls: "chip-read", tools: {
    search: "search your documents, sessions, tracker and memory", fetch: "read any of them",
    agents_status: "see agent status", tracker: "see the tracker", pending_cards: "see cards waiting for you",
    recent_sessions: "see recent sessions", calendar: "read your calendar" } },
  { id: "internal", chip: "INTERNAL", cls: "chip-internal", tools: {
    save_document: "save documents", update_document: "update documents", [`ask_${orchTag().replace(/-/g, "_")}`]: `ask ${orchName()}`,
    request_from_agent: "send the app's fixed requests to agents", remember: "suggest memories you confirm" } },
  { id: "card", chip: "MAKES A CARD", cls: "chip-card", tools: {
    message_agent: "message an agent (each message waits for your OK here)" } },
];
const sentence = (parts: string[]) => { const t = parts.join(", "); return `${t.charAt(0).toUpperCase()}${t.slice(1)}.`; };

function ToolGroups({ app, tools }: { app: ConnApp; tools: string[] }) {
  const known = new Set(GROUPS().flatMap((g) => Object.keys(g.tools)));
  const other = tools.filter((t) => !known.has(t));
  return (
    <div className="can-do">
      <p className="can-do-head">What it can do</p>
      {GROUPS().map((g) => {
        const mine = tools.filter((t) => t in g.tools);
        if (!mine.length) return null;
        return (
          <div key={g.id}><span className={`tool-chip ${g.cls}`}>{g.chip}</span>
            <p>{sentence(mine.map((t) => g.tools[t]))}</p>
            <p className="tool-names">{mine.join(", ")}</p></div>
        );
      })}
      {other.length > 0 && (
        <div><span className="tool-chip chip-read">OTHER</span><p className="tool-names">{other.join(", ")}</p></div>
      )}
      <p className="limits"><Icon name="shield" size={16} />It can never approve, send, connect or delete anything. What it saves
        is marked From {app === "other" ? "another app" : appTitle(app)}.</p>
    </div>
  );
}

/** One pending request: who asks, where it sends you back to, the code to match, what it may do, Approve / Deny. */
/** `onAct(true)` when this device starts approving or denying, `onAct(false)` if that ends without an answer: the
 * list uses it so a poll never reports this device's own answer as "answered on another device". */
export function PendingRequestCard({ req, onDone, onAct }: {
  req: PendingRequest; onDone: (o: Outcome) => void; onAct?: (active: boolean) => void;
}) {
  const [matched, setMatched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const left = useSecondsLeft(req.expires_in);
  const name = appName(req.app);
  const finish = useRef(onDone);
  useEffect(() => { finish.current = onDone; });

  useEffect(() => { if (left === 0) finish.current({ kind: "expired" }); }, [left]);

  const gone = (e: unknown): boolean => {
    if (e instanceof ApiError && e.status === 404) { finish.current({ kind: "expired" }); return true; }
    const decided = decidedOutcome(e, req.app);
    if (decided) { finish.current(decided); return true; }
    return false;
  };

  async function approve() {
    if (!matched) return;
    setBusy(true);
    setError(null);
    onAct?.(true);
    try {
      const r = await withStepUp(() => api.post<{ app: ConnApp; decided_at?: string }>(
        `/api/v2/connections/pending/${encodeURIComponent(req.id)}/approve`));
      finish.current({ kind: "approved", app: r.app ?? req.app, at: r.decided_at ?? null });
    } catch (e) {
      if (!gone(e)) { onAct?.(false); setError(errorText(e, "Couldn't confirm it was you. Nothing was approved.")); }
    } finally { setBusy(false); }
  }

  async function deny() {
    setBusy(true);
    setError(null);
    onAct?.(true);
    try {
      const r = await api.post<{ decided_at?: string }>(`/api/v2/connections/pending/${encodeURIComponent(req.id)}/deny`);
      finish.current({ kind: "denied", at: r.decided_at ?? null });
    } catch (e) {
      if (!gone(e)) { onAct?.(false); setError(errorText(e, "Couldn't deny. Try again.")); }
    } finally { setBusy(false); }
  }

  const mins = Math.max(1, Math.ceil(left / 60));
  return (
    <div className="pending-card">
      <div className="conn-head">
        <span className="plug-badge"><Icon name="plug" size={18} /></span>
        <div className="grow">
          <p className="conn-title">Connect {appTitle(req.app)}?</p>
          <p className="meta">Asked {ago(req.created_at)} · {left < 60 ? `expires in ${left} s` : `expires in ${mins} min`}</p>
        </div>
      </div>
      <dl className="conn-details">
        <div><dt>App</dt><dd>{appTitle(req.app)}</dd></div>
        <div><dt>Sends you back to</dt><dd>{req.redirect_host ?? "unknown"}</dd></div>
        {req.client_name && req.client_name.toLowerCase() !== appTitle(req.app).toLowerCase() && (
          <div><dt>Name it gave</dt><dd className="conn-given">{req.client_name}</dd></div>
        )}
      </dl>
      <div className={`code-box${matched ? " matched" : ""}`}>
        <p className="meta">Code</p>
        <p className="code-value" aria-label={`Code ${req.short_code.split("").join(" ")}`}>{req.short_code}</p>
        <p className="code-hint">Check this matches the code shown in {name}.</p>
        <button className={`code-match${matched ? " on" : ""}`} aria-pressed={matched} disabled={busy}
          onClick={() => setMatched((m) => !m)}>
          {matched ? <><Icon name="checkGreen" size={16} />Codes match</> : "Codes match"}</button>
        {!matched && <p className="meta">If the codes differ, someone else started this. Deny it.</p>}
      </div>
      <ToolGroups app={req.app} tools={req.tools} />
      {error && <p className="note small note-error" role="alert">{error}</p>}
      <div className="conn-actions">
        <button className="primary big" disabled={busy || !matched} onClick={approve}>Approve with Face ID</button>
        {!matched && <p className="meta center">Tap Codes match first.</p>}
        <button className="big" disabled={busy} onClick={deny}>Deny</button>
      </div>
    </div>
  );
}

export function OutcomeNotice({ outcome }: { outcome: Outcome }) {
  if (outcome.kind === "approved" && outcome.elsewhere) {
    return <p className="conn-notice ok" role="status"><Icon name="checkGreen" size={16} />Answered on another device:
      {" "}{lowerFirst(decidedLine(outcome))}. {appTitle(outcome.app)} is connected.</p>;
  }
  if (outcome.kind === "approved") {
    return <p className="conn-notice ok" role="status"><Icon name="checkGreen" size={16} />{appTitle(outcome.app)} is connected.
      You can go back to {appName(outcome.app)} now.</p>;
  }
  if (outcome.kind === "denied") {
    return <p className="conn-notice" role="status">{outcome.elsewhere ? `Answered on another device: ${lowerFirst(decidedLine(outcome))}.`
      : `${decidedLine(outcome)}.`}</p>;
  }
  if (outcome.kind === "expired") return <p className="conn-notice" role="status">That request expired. Connect again in the app to get a new code.</p>;
  return <p className="conn-notice" role="status">That request was already answered, here or on another device.</p>;
}

// --- Outside services (Release 3.4 Task 12, spec 18.3) ------------------------------------------------------------

/** One catalog service: what it can do and what Pond never offers, then (connected) the key's last four, calls today
 * against the daily cap, the service's own usage figure, and Disconnect with its own confirmation on the card. */
function ServiceCard({ s, cardOpen, onConnect, onChanged }: {
  s: ConnectorStatus; cardOpen: boolean; onConnect: () => Promise<void>; onChanged: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const atCap = s.connected && capReached(s);

  async function connect() {
    setBusy(true);
    setError(null);
    try { await onConnect(); } catch (e) { setError(errorText(e, `Couldn't open the Connect card for ${s.name}.`)); }
    finally { setBusy(false); }
  }

  async function disconnect() {
    setBusy(true);
    setError(null);
    try {
      await withStepUp(() => api.del(`/api/v2/connect/${encodeURIComponent(s.id)}`));
      setConfirming(false);
      onChanged();
    } catch (e) {
      setError(errorText(e, `Couldn't disconnect ${s.name}. The key is still in the vault.`));
    } finally { setBusy(false); }
  }

  const offered = s.actions.filter((a) => a.offered);
  const never = s.actions.filter((a) => !a.offered);
  return (
    <div className={`card service-card${atCap ? " at-cap" : ""}`}>
      <div className="conn-head">
        <span className="key-badge"><Icon name="key" size={20} /></span>
        <div className="grow">
          <p className="service-name">{s.name}</p>
          <p className="meta">{s.connected ? connectedLine(s) : `Run by ${s.runs_it}`}</p>
        </div>
        {!s.connected ? <span className="pill pill-idle vault-pill"><i aria-hidden />Not connected</span>
          : atCap ? <span className="pill pill-warn vault-pill"><i aria-hidden />Limit reached</span>
          : <span className="pill pill-ok vault-pill"><i aria-hidden />Connected</span>}
      </div>
      {s.connected ? <>
        <div className="service-calls">
          <div className="service-calls-head"><b>Calls today</b><b className={atCap ? "warn" : ""}>{callsText(s)}</b></div>
          <div className={`meter${atCap ? " meter-warn" : ""}`} role="meter" aria-label="Calls today" aria-valuemin={0}
            aria-valuemax={s.cap} aria-valuenow={Math.min(s.calls_today, s.cap)}><span style={{ width: `${callsPercent(s)}%` }} /></div>
          {atCap && <p className="small warn">Resets at midnight (local time). Until then {orchName()} answers “{s.name}’s daily limit is reached.”</p>}
        </div>
        <div className="service-usage"><span className="muted">{s.name} credits left</span><b>{creditsText(s)}</b></div>
        {!s.usage && <p className="small muted">{s.name}’s reply had no credit figure, so only our own count shows.</p>}
        {confirming ? (
          <div className="service-confirm" role="group" aria-label={`Disconnect ${s.name}?`}>
            <p className="service-confirm-title">Disconnect {s.name}?</p>
            <p className="small muted">The key is deleted from the vault. Saved leads stay; {orchName()} answers “{s.name} is not
              connected” until you connect again.</p>
            <div className="service-confirm-actions">
              <button className="danger big grow" disabled={busy} onClick={disconnect}>{busy ? "Disconnecting…" : "Disconnect"}</button>
              <button className="link strong" disabled={busy} onClick={() => setConfirming(false)}>Cancel</button>
            </div>
          </div>
        ) : <div><button className="danger" disabled={busy} onClick={() => { setError(null); setConfirming(true); }}>Disconnect</button></div>}
      </> : <>
        {offered.length > 0 && <>
          <p className="service-eyebrow">What it can do</p>
          <ul className="service-actions">{offered.map((a) => (
            <li key={a.name}><span className="grow">{actionLabel(a)}</span><span className="pill pill-idle vault-pill"><i aria-hidden />Read</span></li>
          ))}</ul>
        </>}
        {never.length > 0 && <>
          <p className="service-eyebrow">Not offered in Pond</p>
          <ul className="service-actions">{never.map((a) => (
            <li key={a.name}><s className="grow muted">{actionLabel(a)}</s><span className="pill pill-bad vault-pill"><i aria-hidden />Not offered</span></li>
          ))}</ul>
        </>}
        <p className="small muted">{limitsText(s)}</p>
        <div><button className="primary" disabled={busy || cardOpen} onClick={connect}>
          {cardOpen ? "Connect card open" : busy ? "Opening…" : "Connect"}</button></div>
      </>}
      {error && <p className="note small note-error" role="alert">{error}</p>}
    </div>
  );
}

/** Settings → Connections: requests waiting for an answer, and the connected apps with Revoke. */
export default function Connections() {
  const [data, setData] = useState<Connection[] | null>(null);
  const [pending, setPending] = useState<PendingRequest[]>([]);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [services, setServices] = useState<ConnectorStatus[]>([]);
  const [cards, setCards] = useState<Proposal[]>([]);  // Connect cards made on this screen

  const loadServices = useCallback(async () => {
    try { setServices((await api.get<{ data: ConnectorStatus[] }>("/api/v2/connect")).data); }
    catch { /* keeps the last list; the apps below still load */ }
  }, []);

  const shown = useRef<PendingRequest[]>([]);   // the cards on screen after the last poll
  const answered = useRef(new Set<string>());    // requests answered on this screen (they get their own notice)

  const load = useCallback(async () => {
    try {
      const r = await api.get<{ data: Connection[]; pending: PendingRequest[] }>("/api/v2/connections");
      // A card that vanished without a tap here was answered elsewhere (or expired): say which instead of dropping it.
      const live = new Set(r.pending.map((x) => x.id));
      const gone = shown.current.filter((x) => !live.has(x.id) && !answered.current.has(x.id));
      shown.current = r.pending;
      setData(r.data);
      setPending(r.pending);
      setError(null);
      for (const g of gone) {
        try { await api.get(`/api/v2/connections/pending/${encodeURIComponent(g.id)}`); }
        catch (e) {
          // This device may have started answering it while the lookup ran: its own result wins.
          if (answered.current.has(g.id)) continue;
          const o = decidedOutcome(e, g.app) ?? (e instanceof ApiError && e.status === 404 ? { kind: "expired" as const } : null);
          if (o) setOutcome(o);  // a network or server error says nothing new: keep the notice already shown
        }
      }
    } catch (e) { setError(errorText(e, "Couldn't load connections.")); }
  }, []);

  useEffect(() => { loadServices(); }, [loadServices]);

  useEffect(() => {
    load();
    let t: number | undefined;
    const start = () => { if (t === undefined && !document.hidden) t = window.setInterval(load, POLL_MS); };
    const stop = () => { if (t !== undefined) { window.clearInterval(t); t = undefined; } };
    const vis = () => { if (document.hidden) stop(); else { load(); start(); } };
    start();
    document.addEventListener("visibilitychange", vis);
    return () => { stop(); document.removeEventListener("visibilitychange", vis); };
  }, [load]);

  const done = (id: string) => (o: Outcome) => {
    answered.current.add(id);
    setOutcome(o);
    setPending((p) => p.filter((x) => x.id !== id));
    load();
  };

  async function revoke(c: Connection) {
    setError(null);
    try { await api.del(`/api/v2/connections/${encodeURIComponent(c.id)}`); } catch (e) { setError(errorText(e, "Couldn't revoke.")); }
    load();
  }

  async function openCard(s: ConnectorStatus) {
    const r = await api.post<{ card: Proposal }>(`/api/v2/connect/${encodeURIComponent(s.id)}/card`);
    setCards((c) => [...c.filter((x) => x.payload?.connector !== s.id), r.card]);
  }
  const changeCard = (p: Proposal) => setCards((c) => c.map((x) => (x.id === p.id ? p : x)));
  const cardOf = (id: string) => cards.find((c) => c.payload?.connector === id);

  const n = data?.length ?? 0;
  const waiting = pending.length > 0 || cards.length > 0;
  return (
    <div className={`conn-grid${waiting ? " has-pending" : ""}`}>
      {waiting && (
        <div className="conn-col conn-waiting">
          <p className="conn-eyebrow">Waiting for you</p>
          {pending.map((r) => <PendingRequestCard key={r.id} req={r} onDone={done(r.id)}
            onAct={(active) => { if (active) answered.current.add(r.id); else answered.current.delete(r.id); }} />)}
          {cards.map((p) => <ConnectCard key={p.id} p={p} onChange={changeCard} onConnected={loadServices}
            entry={services.find((x) => x.id === p.payload?.connector) ?? null} />)}
        </div>
      )}
      <div className="conn-col">
        {services.length > 0 && <>
          <p className="conn-eyebrow muted-eyebrow">Outside services</p>
          {services.map((x) => <ServiceCard key={x.id} s={x} cardOpen={cardOf(x.id)?.status === "proposed"}
            onConnect={() => openCard(x)} onChanged={loadServices} />)}
        </>}
        {(pending.length > 0 || services.length > 0) && <p className="conn-eyebrow muted-eyebrow">Connected apps</p>}
        {outcome && <OutcomeNotice outcome={outcome} />}
        {error && <p className="note small note-error" role="alert">{error}</p>}
        <div className="card conn-card">
          <div className="conn-head">
            <span className="plug-badge"><Icon name="plug" size={18} /></span>
            <div className="grow"><p className="conn-title">Connected apps</p>
              <p className="meta">{data === null ? "Loading…" : n === 0 ? "None yet" : `${n} connected`}</p></div>
          </div>
          <p className="conn-copy">Claude and ChatGPT reach {orchName()}, your agents and your documents through these. Revoke cuts an
            app off at once.</p>
          {n > 0 && (
            <ul className="conn-list">
              {data!.map((c) => (
                <li key={c.id}>
                  <div className="grow"><b>{appTitle(c.app)}</b>
                    <p className="meta">Created {shortDate(c.created_at)} · {c.last_used_at ? `Last used ${ago(c.last_used_at)}` : "Not used yet"}</p></div>
                  <button className="danger" onClick={() => revoke(c)}>Revoke</button>
                </li>
              ))}
            </ul>
          )}
          <p className="meta">To connect an app, add {CONNECTOR_URL} as a connector in Claude or ChatGPT. Its request shows up
            here for you to approve.</p>
        </div>
      </div>
    </div>
  );
}
