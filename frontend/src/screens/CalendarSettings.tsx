// Settings → Google (Release 3.8 Task 7): Pond's own Google app (owners, behind the passkey), connecting and
// disconnecting the person's own Google Calendar, which of their calendars Pond reads, and (owners) which main agents
// may see it: one switch each, off by default; an agent hosted outside Pond needs a confirm and the passkey.
// Release 3.10 Task 11: the section is labelled "Google" (its id stays `calendar`), and an owner gets a Drive row:
// Connect again to allow Drive (or Connect, which asks both, when there is no connection). A member's status has no
// `drive`, so a member sees no Drive row at all.
import { useCallback, useEffect, useState } from "react";
import { ApiError, calendarApi, errorText, type CalendarAgent, type CalendarItem, type CalendarStatus } from "../api";
import { calendarName } from "../calendarText";
import { DRIVE_CONNECT, DRIVE_ROW, driveLine } from "../studioText";
import { ConfirmDialog } from "../ConfirmDialog";
import { Icon } from "../icons";
import { localLabel } from "../localtime";
import { withStepUp } from "../passkey";
import { orchName } from "../orchestrator.ts";

type Msg = { text: string; error?: boolean } | null;
const Note = ({ msg }: { msg: Msg }) => msg
  ? <p className={`note small${msg.error ? " note-error" : ""}`} role={msg.error ? "alert" : "status"}>{msg.text}</p> : null;

export default function CalendarSettings({ isOwner, openCalendar }: { isOwner: boolean; openCalendar?: () => void }) {
  const [st, setSt] = useState<CalendarStatus | null>(null);
  const [loadMsg, setLoadMsg] = useState<Msg>(null);
  const load = useCallback(async () => {
    try { setSt(await calendarApi.status()); setLoadMsg(null); }
    catch (e) { setLoadMsg({ text: errorText(e, "Couldn't load Settings → Google. Try again."), error: true }); }
  }, []);
  useEffect(() => { load(); }, [load]);

  if (!st) return loadMsg ? <Note msg={loadMsg} /> : <p className="muted">Loading…</p>;
  const ready = st.connected && st.status === "ok";
  return (
    <div className="cal-settings">
      {st.can_configure && <GoogleAppCard st={st} onSaved={load} />}
      <ConnectionCard st={st} onChanged={load} openCalendar={openCalendar} />
      {st.drive && <DriveCard st={st} drive={st.drive} />}
      {ready && <CalendarsCard />}
      {isOwner && <AgentsCard connected={st.connected} />}
    </div>
  );
}

// Final fix I-2 / M-7: a refresh token works only with the app that issued it, so a replaced app ends every connection.
const REPLACE_LINE = "Everyone will have to Connect again.";
const REPLACED_LINE = "Everyone must tap Connect again in Settings → Google.";

/** Pond's own Google OAuth app: pasted once by an owner, sealed on the server, never shown again. Replacing it
 * asks for a confirm first (everyone has to Connect again). */
function GoogleAppCard({ st, onSaved }: { st: CalendarStatus; onSaved: () => void }) {
  const [open, setOpen] = useState(!st.app_configured);
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<Msg>(null);
  const [copied, setCopied] = useState(false);
  const [confirming, setConfirming] = useState(false);

  async function copy() {
    try { await navigator.clipboard.writeText(st.redirect_uri); setCopied(true); setTimeout(() => setCopied(false), 2000); }
    catch { setMsg({ text: "Couldn't copy. Select the address and copy it by hand.", error: true }); }
  }
  function submit(e: React.FormEvent) {
    e.preventDefault();
    // replacing a working app ends everyone's connection (a refresh token is bound to its app): ask first
    if (st.app_configured) setConfirming(true);
    else void save();
  }
  async function save() {
    setBusy(true);
    setMsg(null);
    try {
      const r = await withStepUp(() => calendarApi.setApp(clientId.trim(), secret.trim()));
      setClientId(""); setSecret(""); setOpen(false); setConfirming(false);
      setMsg({ text: `Saved. Client ID ending ${r.client_id_hint}.${r.reconnect_all ? " " + REPLACED_LINE : ""}` });
      onSaved();
    } catch (err) {
      setConfirming(false);
      setMsg({ text: errorText(err, "Couldn't save the Google app. Try again."), error: true });
    } finally { setBusy(false); }
  }
  return (
    <div className="card">
      <div className="card-head"><h2>Pond's Google app</h2>
        {st.app_configured ? <span className="pill pill-ok vault-pill"><i aria-hidden />Set up</span>
          : <span className="pill pill-warn vault-pill"><i aria-hidden />Not set up</span>}</div>
      <p className="muted small">Pond uses its own Google Cloud app ("Web application" client), never another app's. Owners only;
        the secret is stored sealed and never shown again.{st.client_id_hint && <> Client ID ending <code>{st.client_id_hint}</code>.</>}</p>
      <div className="field">
        <span className="field-label">Redirect URI to paste in Google Cloud</span>
        <div className="cal-copy"><code className="grow">{st.redirect_uri}</code>
          <button type="button" onClick={copy}><Icon name="copy" size={14} />{copied ? "Copied" : "Copy"}</button></div>
      </div>
      {open ? (
        <form className="cal-form" onSubmit={submit} autoComplete="off">
          <label>Client ID<input value={clientId} maxLength={500} spellCheck={false} autoCapitalize="none"
            onChange={(e) => setClientId(e.target.value)} /></label>
          <label>Client secret<input type="password" value={secret} maxLength={500} autoComplete="new-password"
            onChange={(e) => setSecret(e.target.value)} /></label>
          {st.app_configured && <p className="small note-warn cal-hint">{REPLACE_LINE}</p>}
          <p className="small muted cal-hint">Saving asks for your passkey.</p>
          <div className="row">
            <button className="primary" disabled={busy || !clientId.trim() || !secret.trim()}>{busy ? "Saving…" : "Save Google app"}</button>
            {st.app_configured && <button type="button" className="link" onClick={() => setOpen(false)}>Cancel</button>}
          </div>
        </form>
      ) : <button className="link cal-replace" onClick={() => { setMsg(null); setOpen(true); }}>Replace the client ID and secret</button>}
      <Note msg={msg} />
      {confirming && <ConfirmDialog title="Replace Pond's Google app?" body={REPLACE_LINE}
        confirm="Replace" danger busy={busy} onConfirm={save} onClose={() => setConfirming(false)} />}
    </div>
  );
}

/** This person's own connection: Connect, Connect again, Disconnect. */
function ConnectionCard({ st, onChanged, openCalendar }: { st: CalendarStatus; onChanged: () => void; openCalendar?: () => void }) {
  const [busy, setBusy] = useState(false);
  const [asking, setAsking] = useState(false);
  const [msg, setMsg] = useState<Msg>(null);
  async function connect() {
    setBusy(true);
    setMsg(null);
    try {
      // Release 3.10: Connect again keeps Drive for an owner who had it (a member's status has no `drive`)
      const { url } = await calendarApi.connect(!!st.drive && st.drive.status !== null);
      if (!/^https:\/\//i.test(url)) throw new Error("not https");
      location.assign(url);
    } catch (e) { setMsg({ text: errorText(e, "Couldn't start Connect. Try again."), error: true }); setBusy(false); }
  }
  async function disconnect() {
    setBusy(true);
    setMsg(null);
    try {
      await calendarApi.disconnect();
      setAsking(false);
      setMsg({ text: "Google Calendar disconnected. Pond forgot your events." });
      onChanged();
    } catch (e) { setMsg({ text: errorText(e, "Couldn't disconnect. Try again."), error: true }); }
    finally { setBusy(false); }
  }
  const reconnect = st.connected && st.status === "reconnect";
  return (
    <div className="card">
      <div className="card-head"><h2>Your Google Calendar</h2>
        {!st.connected ? <span className="pill pill-idle vault-pill"><i aria-hidden />Not connected</span>
          : reconnect ? <span className="pill pill-warn vault-pill"><i aria-hidden />Connect again</span>
          : <span className="pill pill-ok vault-pill"><i aria-hidden />Connected</span>}</div>
      {st.connected
        ? <p className="small">{st.google_email ? <>Connected as <b>{st.google_email}</b>.</> : "Connected."}
          {st.last_synced_at && <span className="muted"> Last read {localLabel(st.last_synced_at)}.</span>}</p>
        : <p className="muted small">Your own calendar only: nobody else in Pond sees your events. Pond reads it every 10
          minutes, and when you open the Calendar tab or ask {orchName()}. It adds an event only when you tap Add or approve
          {orchName()}'s card.</p>}
      {reconnect && <p className="note note-warn small">Google access ended. Connect again to see your events.</p>}
      {!st.app_configured && !st.connected && <p className="note small">{st.can_configure ? "Add Pond's Google app above first."
        : "Calendar is not set up yet: an owner adds Pond's Google app first."}</p>}
      <div className="row">
        {(!st.connected || reconnect) && <button className="primary" disabled={busy || !st.app_configured} onClick={connect}>
          {reconnect ? "Connect again" : "Connect Google Calendar"}</button>}
        {st.connected && !reconnect && openCalendar && <button onClick={openCalendar}>Open Calendar</button>}
        {st.connected && <button className="danger" disabled={busy} onClick={() => setAsking(true)}>Disconnect</button>}
      </div>
      <Note msg={msg} />
      {asking && <ConfirmDialog title="Disconnect Google Calendar?" body="Pond forgets your events and stops agents from seeing them."
        confirm="Disconnect" danger busy={busy} onConfirm={disconnect} onClose={() => setAsking(false)} />}
    </div>
  );
}

/** Release 3.10 Task 11 (owners): Drive, for the files Pond's agents make. Asked by incremental consent: with a
 * calendar connection, Google adds Drive to it; with none, Connect asks for the calendar and Drive together. */
function DriveCard({ st, drive }: { st: CalendarStatus; drive: NonNullable<CalendarStatus["drive"]> }) {
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<Msg>(null);
  async function connect() {
    setBusy(true);
    setMsg(null);
    try {
      const { url } = await calendarApi.connect(true);
      if (!/^https:\/\//i.test(url)) throw new Error("not https");
      location.assign(url);
    } catch (e) { setMsg({ text: errorText(e, "Couldn't start Connect. Try again."), error: true }); setBusy(false); }
  }
  const ended = drive.status === "reconnect";
  const word = !st.connected ? "Connect" : ended ? "Connect again" : DRIVE_CONNECT;
  return (
    <div className="card">
      <div className="card-head"><h2>Drive</h2>
        {drive.connected ? <span className="pill pill-ok vault-pill"><i aria-hidden />Connected</span>
          : ended ? <span className="pill pill-warn vault-pill"><i aria-hidden />Connect again</span>
          : <span className="pill pill-idle vault-pill"><i aria-hidden />Not connected</span>}</div>
      <p className="muted small">{DRIVE_ROW}</p>
      <p className="small">{driveLine(drive)}</p>
      {!st.connected && <p className="small muted">Connect asks Google for your calendar and Drive together.</p>}
      {!drive.connected && <div className="row">
        <button className="primary" disabled={busy || !st.app_configured} onClick={connect}>{word}</button>
      </div>}
      <Note msg={msg} />
    </div>
  );
}

/** Which of the person's Google calendars Pond reads (default: the main one only). */
function CalendarsCard() {
  const [cals, setCals] = useState<CalendarItem[] | null>(null);
  const [picked, setPicked] = useState<string[]>([]);
  const [saved, setSaved] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<Msg>(null);
  const load = useCallback(async () => {
    try {
      const r = await calendarApi.calendars();
      setCals(r.calendars);
      const on = r.calendars.filter((c) => c.chosen).map((c) => c.id);
      setPicked(on); setSaved(on);
    } catch (e) { setMsg({ text: errorText(e, "Couldn't read your calendars from Google. Try again."), error: true }); }
  }, []);
  useEffect(() => { load(); }, [load]);
  const dirty = picked.length !== saved.length || picked.some((x) => !saved.includes(x));
  async function save() {
    setBusy(true);
    setMsg(null);
    try {
      const r = await calendarApi.choose(picked);
      setSaved(r.ids); setPicked(r.ids);
      setMsg({ text: "Saved. Pond reads these calendars from now on." });
    } catch (e) { setMsg({ text: errorText(e, "Couldn't save. Try again."), error: true }); }
    finally { setBusy(false); }
  }
  return (
    <div className="card">
      <h2>Calendars Pond reads</h2>
      <p className="muted small">Events from the calendars ticked here show in Pond, and {orchName()} can read them. New events go
        to your main calendar.</p>
      {cals === null ? (msg ? null : <p className="small muted">Loading…</p>) : (
        <ul className="set-rows cal-cal-list">{cals.map((c, i) => (
          <li key={c.id} className="set-row"><label className="check grow">
            <input type="checkbox" checked={picked.includes(c.id)}
              onChange={(e) => setPicked(e.target.checked ? [...picked, c.id] : picked.filter((x) => x !== c.id))} />
            <span className="cal-cal-name">{calendarName(c, i)}</span>{c.primary && <span className="tag">main</span>}</label></li>
        ))}</ul>
      )}
      {cals !== null && <div className="row">
        <button className="primary" disabled={busy || !dirty || !picked.length} onClick={save}>{busy ? "Saving…" : "Save"}</button>
        {!picked.length && <span className="small muted">Pick at least one calendar.</span>}
      </div>}
      <Note msg={msg} />
    </div>
  );
}

/** Owners: one switch per main agent, "Can see your calendar", off by default. */
function AgentsCard({ connected }: { connected: boolean }) {
  const [agents, setAgents] = useState<CalendarAgent[] | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [asking, setAsking] = useState<{ agent: CalendarAgent; message: string } | null>(null);
  const [msg, setMsg] = useState<Msg>(null);
  const load = useCallback(async () => {
    try { setAgents((await calendarApi.agents()).agents); }
    catch (e) { setMsg({ text: errorText(e, "Couldn't load the agents. Try again."), error: true }); }
  }, []);
  useEffect(() => { load(); }, [load]);
  const idOf = (a: CalendarAgent) => `${a.integration_id}:${a.profile_key}`;
  const outsideWords = (a: CalendarAgent) => `${a.agent} is hosted outside Pond; your events will leave this server.`;

  async function put(a: CalendarAgent, access: "off" | "read", confirm = false) {
    setBusy(idOf(a));
    setMsg(null);
    try {
      const r = await withStepUp(() => calendarApi.setAgent(a, access, confirm));
      setAgents((list) => list?.map((x) => (idOf(x) === idOf(a) ? { ...x, access: r.access === "read" ? "read" : "off" } : x)) ?? list);
      setAsking(null);
      setMsg({ text: access === "read" ? `${a.agent} can see your calendar now.` : `${a.agent} can't see your calendar now.` });
    } catch (e) {
      const d = e instanceof ApiError && e.status === 409 && typeof e.detail === "object" && e.detail !== null
        ? e.detail as { confirm_required?: boolean; message?: string } : null;
      if (d?.confirm_required) setAsking({ agent: a, message: d.message ?? outsideWords(a) });
      else { setAsking(null); setMsg({ text: errorText(e, "Couldn't change the switch. Try again."), error: true }); }
    } finally { setBusy(null); }
  }
  const flip = (a: CalendarAgent) => {
    if (a.access === "read") { put(a, "off"); return; }
    if (a.outside) { setAsking({ agent: a, message: outsideWords(a) }); return; }
    put(a, "read");
  };

  return (
    <div className="card">
      <h2>Agents who can see your calendar</h2>
      <p className="muted small">An agent switched on may get your events in what {orchName()} sends it; one switched off never does.
        Each is off until you switch it on. Pond's chat engines and your Claude/ChatGPT connection can read what {orchName()} reads
        from your calendar.</p>
      {!connected && <p className="small muted">Your calendar is not connected; the switches apply once it is.</p>}
      {agents === null ? (msg ? null : <p className="small muted">Loading…</p>) : agents.length === 0
        ? <p className="small muted">No main agents yet.</p> : (
        <ul className="set-rows">{agents.map((a) => (
          <li key={idOf(a)} className="set-row">
            <span className="grow"><b>{a.agent}</b><span className="meta block">{a.company}{a.outside ? " · hosted outside Pond" : ""}</span></span>
            {a.outside && <span className="pill pill-warn vault-pill"><i aria-hidden />Outside</span>}
            <button type="button" role="switch" aria-checked={a.access === "read"} aria-label={`${a.agent} can see your calendar`}
              disabled={busy !== null} className={`toggle${a.access === "read" ? " on" : ""}`} onClick={() => flip(a)}><span className="knob" /></button>
          </li>
        ))}</ul>
      )}
      <Note msg={msg} />
      {asking && <ConfirmDialog title={`Let ${asking.agent.agent} see your calendar?`} body={asking.message}
        confirm={`Let ${asking.agent.agent} see it`} danger busy={busy !== null}
        onConfirm={() => put(asking.agent, "read", true)} onClose={() => setAsking(null)}>
        <p className="small muted cal-hint">Asks for your passkey.</p>
      </ConfirmDialog>}
    </div>
  );
}
