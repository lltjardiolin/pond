import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { getAppearance, setAppearance, type Appearance } from "../appearance";
import { clearPersonal, setPerson } from "../personal";
import { api, ApiError, errorText, type Device, type Integration, type NewInvite, type OpenInvite, type Person } from "../api";
import { When } from "../components";
import { Icon } from "../icons";
import { registerPasskey, stepUp, withStepUp } from "../passkey";
import { currentSubscription, turnOff } from "../push";
import AutomationSettings from "./AutomationSettings";
import ChatSettings from "./ChatSettings";
import MailSettings from "./MailSettings";
import MemorySettings from "./MemorySettings";
import NotificationSettings from "./NotificationSettings";
import Connections from "./Connections";
import { orchName } from "../orchestrator.ts";

const APPEARANCES: { id: Appearance; label: string }[] = [
  { id: "device", label: "Follow device" }, { id: "dark", label: "Dark" }, { id: "light", label: "Light" },
];

/** Dark, light or the device's own setting, saved on this device only (it stays after signing out). */
function AppearanceCard() {
  const [mode, setMode] = useState<Appearance>(getAppearance);
  const pick = (a: Appearance) => { setAppearance(a); setMode(a); };
  // A radio group: one Tab stop (the chosen option), arrow keys move the choice and the focus (WAI-ARIA radio group).
  const onKey = (e: KeyboardEvent<HTMLDivElement>) => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    const at = APPEARANCES.findIndex((x) => x.id === mode);
    const next = step ? (at + step + APPEARANCES.length) % APPEARANCES.length
      : e.key === "Home" ? 0 : e.key === "End" ? APPEARANCES.length - 1 : null;
    if (next === null) return;
    e.preventDefault();
    pick(APPEARANCES[next].id);
    (e.currentTarget.children[next] as HTMLElement | undefined)?.focus();
  };
  return (
    <div className="card">
      <h2>Appearance</h2>
      <p className="muted small">On this device only. "Follow device" switches with the phone or computer's own dark
        and light setting.</p>
      <div className="segmented appearance-switch" role="radiogroup" aria-label="Appearance" onKeyDown={onKey}>
        {APPEARANCES.map((a) => (
          <button key={a.id} role="radio" aria-checked={mode === a.id} tabIndex={mode === a.id ? 0 : -1}
            className={mode === a.id ? "active" : ""} onClick={() => pick(a.id)}>{a.label}</button>
        ))}
      </div>
    </div>
  );
}

function People({ onRenamed }: { onRenamed: () => void }) {
  const [people, setPeople] = useState<Person[]>([]);
  const [invites, setInvites] = useState<OpenInvite[]>([]);
  const [name, setName] = useState("");
  const [myName, setMyName] = useState("");
  const [created, setCreated] = useState<(NewInvite & { name: string }) | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  const load = async () => {
    const r = await api.get<{ data: Person[]; invites: OpenInvite[] }>("/api/v2/people");
    setPeople(r.data);
    setInvites(r.invites);
    setMyName((n) => n || r.data.find((p) => p.me)?.display_name || "");
  };
  useEffect(() => { load().catch(() => {}); }, []);

  async function run(fn: () => Promise<void>) {
    setMsg(null);
    try { await fn(); await load(); } catch (e) { setMsg(errorText(e, "Couldn't do that. Refresh to check, then try again.")); }
  }

  const invite = () => run(async () => {
    const inv = await withStepUp(() => api.post<NewInvite>("/api/v2/people/invites", { display_name: name }));
    setCreated({ ...inv, name: name.trim() });
    setName("");
  });

  const toggle = (p: Person) => {
    const action = p.disabled_at ? "enable" : "disable";
    if (action === "disable" && !window.confirm(`Disable ${p.display_name}? Their sessions end now and they can't sign in until re-enabled.`)) return;
    run(() => withStepUp(() => api.post(`/api/v2/people/${encodeURIComponent(p.id)}/${encodeURIComponent(action)}`)));
  };

  const [confirmVault, setConfirmVault] = useState<{ person: Person; on: boolean } | null>(null);
  // Release 3.2a: on rebuilds the person's vault from the records; off removes their vault notes (records stay).
  const setVault = (p: Person, on: boolean) => run(async () => {
    try {
      await withStepUp(() => api.put(`/api/v2/people/${encodeURIComponent(p.id)}/vault`, { enabled: on }));
    } finally { setConfirmVault(null); }
  });

  const copy = (text: string) => navigator.clipboard?.writeText(text).then(() => setMsg("Copied."), () => {});

  return (
    <div className="card">
      <h2>People</h2>
      <p className="muted small">Everyone here has full access: all agents, sending, Ask and approvals, each with their
        own passkeys, tasks and Inbox. Nobody can disable themselves.</p>
      <ul className="device-list">
        {people.map((p) => (
          <li key={p.id} className={p.disabled_at ? "revoked" : ""}>
            <div>
              <b>{p.display_name}</b>{p.me && <span className="tag">you</span>}
              <p className="muted small">{p.devices} passkey{p.devices === 1 ? "" : "s"} · last sign-in <When iso={p.last_sign_in} />
                {p.disabled_at && <> · disabled <When iso={p.disabled_at} /></>}</p>
            </div>
            {!p.me && <button className={p.disabled_at ? "" : "danger"} onClick={() => toggle(p)}>
              {p.disabled_at ? "Enable" : "Disable"}</button>}
            {!p.disabled_at && (
              <div className="vault-person">
                <div className="grow">
                  <b>Memory vault</b>
                  <p className="muted small">{p.vault_enabled ? `On · ${p.vault_notes ?? 0} note${p.vault_notes === 1 ? "" : "s"}`
                    : `Off · only ${p.me ? "your" : "their"} memory notes are used`}</p>
                </div>
                <button type="button" role="switch" aria-checked={!!p.vault_enabled} aria-label={`Memory vault for ${p.display_name}`}
                  disabled={!!confirmVault} className={`toggle${p.vault_enabled ? " on" : ""}`}
                  onClick={() => setConfirmVault({ person: p, on: !p.vault_enabled })}><span className="knob" /></button>
                {confirmVault?.person.id === p.id && (
                  <div className="vault-confirm" role="group" aria-label="Confirm">
                    <p>Confirm it's you to turn {confirmVault.on ? "on" : "off"} {p.me ? "your" : `${p.display_name}'s`} vault.
                      {!confirmVault.on && " Its vault notes are removed; the records stay."}</p>
                    <div className="row">
                      <button className="primary" onClick={() => setVault(p, confirmVault.on)}>Use passkey</button>
                      <button className="link" onClick={() => setConfirmVault(null)}>Cancel</button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </li>
        ))}
        {invites.map((i) => (
          <li key={i.id}>
            <div>
              <b>{i.display_name}</b><span className="tag">invited</span>
              <p className="muted small">By {i.created_by_name} · expires <When iso={i.expires_at} /></p>
            </div>
            <button className="danger" onClick={() => run(() => api.del(`/api/v2/people/invites/${encodeURIComponent(i.id)}`))}>Cancel</button>
          </li>
        ))}
      </ul>
      <p className="r3-note"><Icon name="alertNote" size={16} />Turning a vault on or off asks for your passkey if your
        last check was over 10 minutes ago. Off removes that person's vault notes; their records stay, and turning it
        back on rebuilds them.</p>
      <form className="row" onSubmit={(e) => { e.preventDefault(); invite(); }}>
        <input placeholder="Name, e.g. Sam" value={name} maxLength={60} onChange={(e) => setName(e.target.value)} />
        <button className="primary" disabled={!name.trim()}>Invite</button>
      </form>
      {created && (
        <div className="note">
          <p><b>Invite for {created.name}.</b> Send this link to them. They open it on their own phone or computer
            (on the tailnet) and create a passkey. It works once and expires <When iso={created.expires_at} />.
            It is shown only now.</p>
          <p><code className="wrap">{created.link}</code></p>
          <div className="row">
            <button onClick={() => copy(created.link)}>Copy link</button>
            <button className="link" onClick={() => setCreated(null)}>Done</button>
          </div>
        </div>
      )}
      <form className="row" onSubmit={(e) => { e.preventDefault(); run(async () => {
        await api.post("/api/v2/people/me/name", { display_name: myName }); onRenamed(); setMsg("Name saved."); }); }}>
        <input aria-label="Your name" value={myName} maxLength={60} onChange={(e) => setMyName(e.target.value)} />
        <button disabled={!myName.trim()}>Save my name</button>
      </form>
      {msg && <p className="note">{msg}</p>}
    </div>
  );
}

interface Terms { terms: string[]; masked: boolean }
const PRIVATE_URL = "/api/v2/people/me/private-terms";
const REVEAL_MS = 30_000;
const MAX_TERMS = 50;
const mask = (t: string) => `${t.slice(0, 2)}…`;

/** The owner's private details. The server sends them masked unless this session passed a passkey check in the
 * last 10 minutes; every Show and the first edit ask for that check. The full list stays in memory only while there
 * are unsaved edits. */
function PrivateDetails() {
  const [masked, setMasked] = useState<string[]>([]);  // what the server holds, masked
  // Only while there are unsaved edits: the edited full list and the full list it started from.
  const [draft, setDraft] = useState<string[] | null>(null);
  const [base, setBase] = useState<string[] | null>(null);
  const [unreadable, setUnreadable] = useState(false);
  const [revealed, setRevealed] = useState<Map<number, string>>(new Map());  // row index -> full value
  const [newTerm, setNewTerm] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ text: string; error?: boolean } | null>(null);
  const timers = useRef(new Map<number, number>());

  useEffect(() => {
    api.get<Terms>(PRIVATE_URL).then((r) => setMasked(r.masked ? r.terms : r.terms.map(mask)), (e) => {
      if (e instanceof ApiError && e.status === 409) setUnreadable(true);
      setMsg({ text: errorText(e, "Couldn't load your private terms."), error: true });
    });
    const t = timers.current;
    return () => t.forEach((id) => window.clearTimeout(id));
  }, []);

  /** The full list from the server; asks for a passkey check whenever the server answers masked. */
  async function fetchFull(): Promise<string[]> {
    let r = await api.get<Terms>(PRIVATE_URL);
    if (r.masked) {
      await stepUp();
      r = await api.get<Terms>(PRIVATE_URL);
    }
    if (r.masked) throw new Error("Couldn't confirm it was you. Try again.");
    return r.terms;
  }

  /** The list to edit: the pending edits, or else the full list fetched (with a passkey check) for this edit. */
  async function editable(): Promise<{ list: string[]; from: string[] }> {
    if (draft && base) return { list: draft, from: base };
    if (unreadable) return { list: [], from: [] };
    const full = await fetchFull();
    return { list: full, from: full };
  }

  /** Keep the full list in memory only while it differs from what was fetched. */
  function setEdits(list: string[], from: string[]) {
    if (JSON.stringify(list) === JSON.stringify(from)) {
      setDraft(null);
      setBase(null);
    } else {
      setDraft(list);
      setBase(from);
    }
  }

  async function run(fn: () => Promise<void>) {
    setMsg(null);
    setBusy(true);
    try { await fn(); } catch (e) { setMsg({ text: errorText(e, "Couldn't save. Try again."), error: true }); } finally { setBusy(false); }
  }

  const hide = (i: number) => {
    window.clearTimeout(timers.current.get(i));
    timers.current.delete(i);
    setRevealed((m) => { const n = new Map(m); n.delete(i); return n; });
  };
  const hideAll = () => {
    timers.current.forEach((id) => window.clearTimeout(id));
    timers.current.clear();
    setRevealed(new Map());
  };
  const show = (i: number) => run(async () => {
    // Every Show asks the server again, so a reveal never outlives the 10-minute verified window.
    const full = unreadable ? null : await fetchFull();
    const value = draft ? draft[i] : full?.[i];
    if (value === undefined) return;
    setRevealed((m) => new Map(m).set(i, value));
    window.clearTimeout(timers.current.get(i));
    timers.current.set(i, window.setTimeout(() => hide(i), REVEAL_MS));
  });
  const remove = (i: number) => run(async () => {
    const { list, from } = await editable();
    hideAll();  // row indexes shift
    setEdits(list.filter((_, j) => j !== i), from);
  });
  const add = () => run(async () => {
    const term = newTerm.trim();
    const { list, from } = await editable();
    if (list.some((t) => t.toLowerCase() === term.toLowerCase())) {
      setMsg({ text: "That one is already on the list." });
      return;
    }
    setEdits([...list, term], from);
    setNewTerm("");
  });
  const save = () => run(async () => {
    if (!draft) return;
    const r = await withStepUp(() => api.put<Terms>(PRIVATE_URL, { terms: draft }));
    hideAll();
    setDraft(null);
    setBase(null);
    setUnreadable(false);
    setMasked(r.terms.map(mask));
    setMsg({ text: `Saved. ${orchName()} holds back any message that contains one of these.` });
  });

  const dirty = draft !== null;
  const rows = draft ? draft.map(mask) : masked;
  const status = dirty ? `${rows.length} on the list · unsaved changes` : `${rows.length} saved · masked`;
  const term = newTerm.trim();

  return (
    <div className="card private-card">
      <div className="private-head">
        <span className="lock-badge"><Icon name="lock" size={18} /></span>
        <div><b>Private details</b><p className="muted small">{status}</p></div>
      </div>
      <p className="private-copy">{orchName()} will never send these to anyone. Add your home address, ID numbers, personal phone
        and family names.</p>
      {rows.length > 0 && (
        <ul className="term-list">
          {rows.map((t, i) => {
            const open = revealed.get(i);
            return (
              <li key={`${i}:${t}`} className={open !== undefined ? "revealed" : ""}>
                <div className="term-text">
                  <span className="term-value">{open ?? t}</span>
                  {open !== undefined && <span className="term-hint">Hides again in 30 s</span>}
                </div>
                {open !== undefined
                  ? <button onClick={() => hide(i)}><Icon name="eyeOff" size={16} />Hide</button>
                  : <button disabled={busy} onClick={() => show(i)}><Icon name="face" size={16} />Show</button>}
                <button className="danger" disabled={busy} onClick={() => remove(i)}>Remove</button>
              </li>
            );
          })}
        </ul>
      )}
      {rows.length > 0 && (
        <p className="face-hint"><Icon name="faceHint" size={14} />Show asks for Face ID, Touch ID or your passkey first.</p>
      )}
      <form className="term-add" onSubmit={(e) => { e.preventDefault(); if (term.length >= 2) add(); }}>
        <input aria-label="Add a detail" placeholder="Add a detail" value={newTerm} maxLength={120} autoComplete="off"
          onChange={(e) => setNewTerm(e.target.value)} />
        <button disabled={busy || term.length < 2 || rows.length >= MAX_TERMS}>Add</button>
      </form>
      <div className="private-foot">
        <p className="muted">If a message to an agent contains one of these, it is held back and you see "Not sent:
          contained personal details".</p>
        {msg && <p className={`note small${msg.error ? " note-error" : ""}`} role={msg.error ? "alert" : "status"}>{msg.text}</p>}
        <button className="primary big" disabled={busy || !dirty} onClick={save}>Save</button>
      </div>
    </div>
  );
}

export type SettingsSection = "account" | "devices" | "private" | "connections" | "chat" | "notifications" | "email" | "automations"
  | "memory";
const SECTIONS: { id: SettingsSection; label: string; lead: string }[] = [
  { id: "account", label: "Account", lead: "Appearance on this device, your name, the people with access, and signing out." },
  { id: "devices", label: "Devices", lead: "Devices that can sign in with a passkey. Revoking one ends its sessions at once." },
  { id: "private", label: "Private details", get lead() { return `Details ${orchName()} never sends to anyone.`; } },
  { id: "connections", label: "Connections", lead: "Apps that can reach Pond from outside, and requests waiting for your OK." },
  { id: "chat", label: "Chat", lead: "Claude and ChatGPT for the Chat tab. Both use your own sign-ins and can only read." },
  { id: "notifications", label: "Notifications", lead: "Pushes to this phone for things waiting for you. Never mail text, contact names or amounts." },
  { id: "email", label: "Email", get lead() { return `Mail accounts ${orchName()} can read and draft from. Nothing is sent without your tap. Each person adds their own.`; } },
  { id: "automations", label: "Automations", get lead() { return `Runs ${orchName()} does on its own, local time. Anything that leaves the company still waits for your tap.`; } },
  { id: "memory", label: "Memory", get lead() { return `What ${orchName()} and Chat can look up for you, built by the app from its own records. No model writes here.`; } },
];

export default function Settings({ onSignedOut, onRenamed, section, setSection, openDocuments, openChat, openDecisions, decisions = 0,
  openMail, integrations = [], openCard }: {
  onSignedOut: () => void; onRenamed: () => void;
  section: SettingsSection; setSection: (s: SettingsSection) => void; openDocuments: () => void; openChat: () => void;
  openDecisions?: () => void; decisions?: number;
  openMail?: () => void; integrations?: Integration[]; openCard?: (id: string) => void;
}) {
  const [devices, setDevices] = useState<Device[]>([]);
  const [label, setLabel] = useState("");
  const [msg, setMsg] = useState<string | null>(null);

  const load = async () => setDevices((await api.get<{ data: Device[] }>("/api/v2/devices")).data);
  useEffect(() => { load(); }, []);

  async function addDevice() {
    setMsg(null);
    try {
      await withStepUp(() => registerPasskey(label || "New device"));
      setLabel("");
      setMsg("Passkey added. It can sign in now and approve tasks after 24 hours.");
      load();
    } catch (e) {
      setMsg(errorText(e, "Couldn't add the passkey. Refresh to check, then try again."));
    }
  }

  async function revoke(d: Device) {
    const what = d.current ? "this device (you will be signed out)" : `"${d.label}"`;
    if (!window.confirm(`Revoke ${what}? It loses access immediately.`)) return;
    await api.del(`/api/v2/devices/${encodeURIComponent(d.id)}`);
    if (d.current) { clearPersonal(); setPerson(null); onSignedOut(); } else load();
  }

  async function signOut() {
    clearPersonal();  // unsent words, a waiting question, the orchestrator's last-seen time: never left for the next person
    setPerson(null);
    // This browser's pushes stop with the sign-out (a shared browser never shows the next person this one's counts).
    // Best effort, while still signed in; it never holds up the sign-out.
    try { if (await currentSubscription()) await turnOff(); } catch { /* offline or already gone */ }
    await api.post("/api/v2/auth/logout");
    onSignedOut();
  }

  const lead = SECTIONS.find((x) => x.id === section)?.lead;
  return (
    <section>
      {/* Phone: the tab bar is full, so Decisions, Mail, Documents and Chat live here under More. */}
      {openDecisions && (
        <button className="more-entry narrow-only-flex" onClick={openDecisions}>
          <span className="doc-empty-badge small-badge"><Icon name="decisionsGold" size={24} /></span>
          <span className="grow"><b>Decisions</b><span className="meta block">Cards waiting for you, oldest first</span></span>
          {decisions > 0 && <b className="count-badge">{decisions > 99 ? "99+" : decisions}</b>}
          <Icon name="chevRight" size={16} />
        </button>
      )}
      {openMail && (
        <button className="more-entry narrow-only-flex" onClick={openMail}>
          <span className="doc-empty-badge small-badge"><Icon name="mail" size={24} /></span>
          <span className="grow"><b>Mail</b><span className="meta block">Threads that need a reply, per account</span></span>
          <Icon name="chevRight" size={16} />
        </button>
      )}
      <button className="more-entry narrow-only-flex" onClick={openDocuments}>
        <span className="doc-empty-badge small-badge"><Icon name="doc" size={24} /></span>
        <span className="grow"><b>Documents</b><span className="meta block">Notes and drafts from you, {orchName()}, Claude and ChatGPT</span></span>
        <Icon name="chevRight" size={16} />
      </button>
      <button className="more-entry narrow-only-flex" onClick={openChat}>
        <span className="doc-empty-badge small-badge"><Icon name="chat" size={24} /></span>
        <span className="grow"><b>Chat</b><span className="meta block">Talk with Claude and ChatGPT on your own sign-ins</span></span>
        <Icon name="chevRight" size={16} />
      </button>
      <header className="settings-head">
        <div className="grow">
          <h1>Settings</h1>
          <p className="muted small">{lead}</p>
        </div>
        <div className="panel-switches settings-sections" role="group" aria-label="Settings sections">
          {SECTIONS.map((x) => (
            <button key={x.id} aria-pressed={section === x.id} className={section === x.id ? "active" : ""}
              onClick={() => setSection(x.id)}>{x.label}</button>
          ))}
        </div>
      </header>
      {section === "connections" && <Connections />}
      {section === "chat" && <ChatSettings />}
      {section === "private" && <PrivateDetails />}
      {section === "notifications" && <NotificationSettings />}
      {section === "email" && <MailSettings />}
      {section === "automations" && <AutomationSettings integrations={integrations} openCard={(id) => openCard?.(id)} />}
      {section === "memory" && <MemorySettings openPeople={() => setSection("account")} />}
      {section === "account" && <>
        <AppearanceCard />
        <People onRenamed={onRenamed} />
        <button className="danger" onClick={signOut}>Sign out</button>
      </>}
      {section === "devices" && <>
      <ul className="device-list">
        {devices.map((d) => (
          <li key={d.id} className={d.revoked_at ? "revoked" : ""}>
            <div>
              <b>{d.label}</b>{d.current && <span className="tag">this device</span>}
              <p className="muted small">Added <When iso={d.created_at} /> · last sign-in <When iso={d.last_used_at} />
                {d.revoked_at && <> · revoked <When iso={d.revoked_at} /></>}</p>
            </div>
            {!d.revoked_at && <button className="danger" onClick={() => revoke(d)}>Revoke</button>}
          </li>
        ))}
      </ul>
      <div className="card">
        <h2>Add a passkey</h2>
        <p className="muted small">Adds a passkey for this device (Face ID, Touch ID, Windows Hello PIN) or a security key.
          To add your phone from a computer, choose "Use a phone or tablet" in the prompt and scan the code.
          Your face or fingerprint never leaves your device; the server only stores a public key.</p>
        <div className="row">
          <input placeholder="Device name" value={label} maxLength={80} onChange={(e) => setLabel(e.target.value)} />
          <button className="primary" onClick={addDevice}>Add passkey</button>
        </div>
        {msg && <p className="note">{msg}</p>}
      </div>
      </>}
    </section>
  );
}
