import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import { getAppearance, setAppearance, type Appearance } from "../appearance";
import { clearPersonal, setPerson } from "../personal";
import {
  api, ApiError, errorText, logout, type Device, type Integration, type MyVentures, type NewInvite, type OpenInvite, type Person, type Venture,
} from "../api";
import { filterLine, invitesWaiting, personChanges, sectionAllowed, venturesLine, type Role, type VentureRef } from "../peopleText";
import { VentureChip } from "./Leads";
import { When } from "../components";
import { localLabel } from "../localtime";
import { Icon } from "../icons";
import { registerPasskey, stepUp, withStepUp } from "../passkey";
import { currentSubscription, turnOff } from "../push";
import AutomationSettings from "./AutomationSettings";
import ChatSettings from "./ChatSettings";
import MailSettings from "./MailSettings";
import MemorySettings from "./MemorySettings";
import OrchFeedbackSettings from "./OrchFeedbackSettings";
import NotificationSettings from "./NotificationSettings";
import VentureSettings from "./VentureSettings";
import Connections from "./Connections";
import { orchName } from "../orchestrator.ts";
import CalendarSettings from "./CalendarSettings";
import SkillSettings from "./SkillSettings";
import { ConfirmDialog } from "../ConfirmDialog";
import { hasUnsaved, leaveWords, setLeaveGuard } from "../leaveGuard";
import { NEW_WORDS } from "../pondText";
import { GOOGLE_LABEL, GOOGLE_LEAD } from "../studioText";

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

type PersonRow = Person;
type InviteRow = OpenInvite;
interface Draft { role: Role; venture_ids: string[]; outside_hosted: boolean }

/** Owner / Member, the two roles (Release 3.4). */
function RolePill({ role }: { role: string }) {
  return role === "owner" ? <span className="pill pill-accent vault-pill"><i aria-hidden />Owner</span>
    : <span className="pill pill-idle vault-pill"><i aria-hidden />Member</span>;
}

/** The venture picks (active ventures only): a tap turns one on or off. */
function VenturePicks({ all, picked, onChange, label }: {
  all: VentureRef[]; picked: string[]; onChange: (ids: string[]) => void; label: string;
}) {
  if (!all.length) return <p className="small muted">No ventures yet. Add them in Settings → Ventures.</p>;
  return (
    <div className="venture-picks" role="group" aria-label={label}>
      {all.map((v) => {
        const on = picked.includes(v.id);
        return <button key={v.id} type="button" aria-pressed={on} className={`venture-pick${on ? " on" : ""}`}
          onClick={() => onChange(on ? picked.filter((x) => x !== v.id) : [...picked, v.id])}>{on ? "✓ " : ""}{v.title}</button>;
      })}
    </div>
  );
}

function RoleSwitch({ role, onChange, wide }: { role: Role; onChange: (r: Role) => void; wide?: boolean }) {
  return (
    <div className={`segmented role-switch${wide ? " role-switch-wide" : ""}`} role="radiogroup" aria-label="Role">
      {(["member", "owner"] as Role[]).map((r) => (
        <button key={r} type="button" role="radio" aria-checked={role === r} className={role === r ? "active" : ""}
          onClick={() => onChange(r)}>{r === "owner" ? "Owner" : "Member"}</button>
      ))}
    </div>
  );
}

function OutsideBox() {
  return <p className="note note-warn small people-warn">This account sees statuses, counts and app-written titles only. No Leads,
    Sessions, Documents or agent-written text. Instructions show as "Instruction (text hidden)". Lead names never reach it.</p>;
}

/** Your name: everyone (owners and members) renames themselves here. */
function YourName({ name: initial, onRenamed }: { name: string; onRenamed: () => void }) {
  const [name, setName] = useState(initial);
  const [msg, setMsg] = useState<{ text: string; error?: boolean } | null>(null);
  return (
    <div className="card">
      <h2>Your name</h2>
      <form className="row" onSubmit={(e) => { e.preventDefault(); setMsg(null);
        api.post("/api/v2/people/me/name", { display_name: name }).then(() => { onRenamed(); setMsg({ text: "Name saved." }); },
          (err) => setMsg({ text: errorText(err, "Couldn't save your name. Try again."), error: true })); }}>
        <input aria-label="Your name" value={name} maxLength={60} onChange={(e) => setName(e.target.value)} />
        <button disabled={!name.trim()}>Save my name</button>
      </form>
      {msg && <p className={`note small${msg.error ? " note-error" : ""}`} role={msg.error ? "alert" : "status"}>{msg.text}</p>}
    </div>
  );
}

/** A member's own ventures, read only: an owner sets them in Settings → People. */
function MyVenturesCard({ outsideHosted }: { outsideHosted: boolean }) {
  const [mine, setMine] = useState<MyVentures | null>(null);
  useEffect(() => { api.get<MyVentures>("/api/v2/people/me/ventures").then(setMine).catch(() => { /* the card says so */ }); }, []);
  return (
    <div className="card">
      <div className="people-head"><h2 className="grow">Your ventures</h2><RolePill role="member" />
        {outsideHosted && <span className="pill pill-warn vault-pill"><i aria-hidden />Outside-hosted</span>}</div>
      <p className="muted small">You read these ventures only, and nothing can be changed from this account. An owner
        changes the list in Settings → People.</p>
      {mine === null ? <p className="small muted">Loading…</p> : mine.ventures.length
        ? <div className="venture-chips">{mine.ventures.map((v) => <VentureChip key={v.id} title={v.title} />)}</div>
        : <p className="small muted">No ventures yet: an owner has not given you any.</p>}
      {outsideHosted && <OutsideBox />}
    </div>
  );
}

/** One person's edit panel: role, ventures and outside-hosted (members only), saved with a passkey; Disable. For the
 * owner's own row the ventures are their "My ventures" filter (saved without a passkey: it only hides). */
function PersonPanel({ p, all, onClose, onSaved, onToggleDisabled }: {
  p: PersonRow; all: VentureRef[]; onClose: () => void; onSaved: (msg: string) => void; onToggleDisabled: (p: PersonRow) => void;
}) {
  const start: Draft = { role: p.role === "owner" ? "owner" : "member", venture_ids: p.venture_ids ?? [], outside_hosted: !!p.outside_hosted };
  const [d, setD] = useState<Draft>(start);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [confirmVault, setConfirmVault] = useState<boolean | null>(null);
  // One column (a phone): the panel sits under the invite card, so it comes into view when opened.
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => { if (window.matchMedia?.("(max-width: 900px)").matches) box.current?.scrollIntoView?.({ block: "start", behavior: "smooth" }); }, []);
  const filterChanged = p.me && (d.venture_ids.length !== start.venture_ids.length || d.venture_ids.some((v) => !start.venture_ids.includes(v)));
  // Nobody changes their own role (the server refuses it), so one's own panel has no role switch.
  const changes = p.me ? null : personChanges(start, d);
  const dirty = Boolean(changes || filterChanged);

  const save = async () => {
    setBusy(true);
    setErr(null);
    try {
      if (filterChanged) await api.put("/api/v2/people/me/ventures", { venture_ids: d.venture_ids });
      if (changes) await withStepUp(() => api.patch(`/api/v2/people/${encodeURIComponent(p.id)}`, changes));
      onSaved(p.me ? "Saved. My ventures only hides; you still see everything with it off." : `Saved. ${p.display_name} sees it on their next tap.`);
    } catch (e) {
      // The last-owner refusal (409) and every other refusal: the server's own words, nothing changed.
      setErr(errorText(e, "Couldn't save. Nothing changed."));
    } finally { setBusy(false); }
  };
  const setVault = async (on: boolean) => {
    setBusy(true);
    setErr(null);
    try {
      await withStepUp(() => api.put(`/api/v2/people/${encodeURIComponent(p.id)}/vault`, { enabled: on }));
      onSaved(`Memory vault ${on ? "on" : "off"}.`);
    } catch (e) { setErr(errorText(e, "Couldn't change the vault. Nothing changed.")); }
    finally { setBusy(false); setConfirmVault(null); }
  };
  const member = d.role === "member";
  const outside = member && d.outside_hosted;
  return (
    <div ref={box} className="card people-edit" role="group" aria-label={`Edit ${p.display_name}`}>
      <div className="people-head"><h2 className="grow">Edit {p.display_name}</h2>
        {outside ? <span className="pill pill-warn vault-pill"><i aria-hidden />Outside-hosted</span> : <RolePill role={d.role} />}</div>
      <div className="people-field">
        <p className="field-label">Role</p>
        {p.me ? <p className="small muted">You are {d.role === "owner" ? "an owner" : "a member"}. Another owner changes your role.</p>
          : <RoleSwitch role={d.role} wide onChange={(role) => setD({ ...d, role })} />}
      </div>
      {err && <p className="note note-error small" role="alert">{err}</p>}
      {(member || p.me) && <div className="people-field">
        <p className="field-label">{p.me ? "My ventures (a filter: it hides, never blocks)" : "Ventures"}</p>
        <VenturePicks all={all} picked={d.venture_ids} label="Ventures" onChange={(venture_ids) => setD({ ...d, venture_ids })} />
      </div>}
      {!member && !p.me && <p className="small muted">An owner sees all ventures. Their own My ventures filter is theirs to set.</p>}
      {member && !p.me && <div className="people-toggle-row">
        <p className="grow"><b>Outside-hosted</b></p>
        <button type="button" role="switch" aria-checked={d.outside_hosted} aria-label="Outside-hosted account"
          className={`toggle${d.outside_hosted ? " on" : ""}`} onClick={() => setD({ ...d, outside_hosted: !d.outside_hosted })}><span className="knob" /></button>
      </div>}
      {outside && <OutsideBox />}
      <div className="row people-save">
        <button type="button" className="primary grow" disabled={busy || !dirty} onClick={save}>
          {busy ? "Saving…" : p.me && !changes ? "Save" : "Save with passkey"}</button>
        <button type="button" className="link strong" onClick={onClose}>Cancel</button>
      </div>
      {!p.disabled_at && <div className="vault-person">
        <div className="grow">
          <b>Memory vault</b>
          <p className="muted small">{p.vault_enabled ? `On · ${p.vault_notes ?? 0} note${p.vault_notes === 1 ? "" : "s"}`
            : `Off · only ${p.me ? "your" : "their"} memory notes are used`}</p>
        </div>
        <button type="button" role="switch" aria-checked={!!p.vault_enabled} aria-label={`Memory vault for ${p.display_name}`}
          disabled={busy || confirmVault !== null} className={`toggle${p.vault_enabled ? " on" : ""}`}
          onClick={() => setConfirmVault(!p.vault_enabled)}><span className="knob" /></button>
        {confirmVault !== null && (
          <div className="vault-confirm" role="group" aria-label="Confirm">
            <p>Confirm it's you to turn {confirmVault ? "on" : "off"} {p.me ? "your" : `${p.display_name}'s`} vault.
              {!confirmVault && " Its vault notes are removed; the records stay."}</p>
            <div className="row">
              <button className="primary" onClick={() => setVault(confirmVault)}>Use passkey</button>
              <button className="link" onClick={() => setConfirmVault(null)}>Cancel</button>
            </div>
          </div>
        )}
      </div>}
      {!p.me && <div className="row people-disable">
        <p className="small muted grow">{p.disabled_at ? `${p.display_name} is disabled and can't sign in.` : `Disabling signs ${p.display_name} out everywhere.`}</p>
        <button type="button" className={p.disabled_at ? "" : "danger"} disabled={busy} onClick={() => onToggleDisabled(p)}>
          {p.disabled_at ? "Enable" : "Disable"}</button>
      </div>}
    </div>
  );
}

/** Settings → People (Release 3.4, Figma 117:13765 / 117:14079): who signs in, as owner or member, which ventures each
 * member sees, and the outside-hosted account. Every change but an owner's own filter asks for the passkey step. */
function People() {
  const [people, setPeople] = useState<PersonRow[]>([]);
  const [invites, setInvites] = useState<InviteRow[]>([]);
  const [all, setAll] = useState<VentureRef[]>([]);
  const [editing, setEditing] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [inv, setInv] = useState<Draft>({ role: "member", venture_ids: [], outside_hosted: false });
  const [created, setCreated] = useState<(NewInvite & { name: string }) | null>(null);
  const [msg, setMsg] = useState<{ text: string; error?: boolean } | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    const r = await api.get<{ data: PersonRow[]; invites: InviteRow[] }>("/api/v2/people");
    setPeople(r.data);
    setInvites(r.invites);
  }, []);
  useEffect(() => {
    load().catch((e) => setMsg({ text: errorText(e, "Couldn't load the people."), error: true }));
    api.get<{ ventures: Venture[] }>("/api/v2/ventures").then((r) => setAll(r.ventures.map((v) => ({ id: v.id, title: v.title }))))
      .catch(() => { /* the rows show no venture names */ });
  }, [load]);

  async function run(fn: () => Promise<void>) {
    setMsg(null);
    setBusy(true);
    try { await fn(); await load(); } catch (e) { setMsg({ text: errorText(e, "Couldn't do that. Refresh to check, then try again."), error: true }); }
    finally { setBusy(false); }
  }
  const invite = () => run(async () => {
    const member = inv.role === "member";
    const body = { display_name: name, role: inv.role, venture_ids: member ? inv.venture_ids : [], outside_hosted: member && inv.outside_hosted };
    const made = await withStepUp(() => api.post<NewInvite>("/api/v2/people/invites", body));
    setCreated({ ...made, name: name.trim() });
    setName("");
    setInv({ role: "member", venture_ids: [], outside_hosted: false });
  });
  const toggle = (p: PersonRow) => {
    const action = p.disabled_at ? "enable" : "disable";
    if (action === "disable" && !window.confirm(`Disable ${p.display_name}? Their sessions end now and they can't sign in until re-enabled.`)) return;
    run(async () => { await withStepUp(() => api.post(`/api/v2/people/${encodeURIComponent(p.id)}/${encodeURIComponent(action)}`)); setEditing(null); });
  };
  const copy = (text: string) => navigator.clipboard?.writeText(text).then(() => setMsg({ text: "Copied." }), () => {});
  const open = people.find((p) => p.id === editing) ?? null;
  const member = inv.role === "member";

  return (
    <div className="people-cols">
      <div className="people-col">
        <div className="card">
          <div className="people-head"><h2 className="grow">People · {people.length}</h2>
            {invites.length > 0 && <span className="pill pill-warn vault-pill"><i aria-hidden />{invitesWaiting(invites.length)}</span>}</div>
          <p className="muted small">Owners see and do everything. Members read their ventures only: no cards, no {orchName()} or
            Chat, no Mail, no Decisions, no amounts. The server enforces it.</p>
          <ul className="people-list">
            {people.map((p) => {
              const v = venturesLine(p.role, p.venture_ids ?? [], all);
              return (
                <li key={p.id} className={`person${p.disabled_at ? " revoked" : ""}${editing === p.id ? " selected" : ""}`}>
                  <span className="avatar" aria-hidden>{p.display_name.slice(0, 1).toUpperCase()}</span>
                  <div className="grow person-info">
                    <p className="person-name"><b>{p.display_name}</b>{p.me && <span className="muted small">you</span>}<RolePill role={p.role} />
                      {p.outside_hosted && <span className="pill pill-warn vault-pill"><i aria-hidden />Outside-hosted</span>}
                      {p.disabled_at && <span className="pill pill-bad vault-pill"><i aria-hidden />Disabled</span>}</p>
                    <p className="muted small">{p.devices} passkey{p.devices === 1 ? "" : "s"} · last sign-in <When iso={p.last_sign_in} />
                      {p.disabled_at && <> · disabled <When iso={p.disabled_at} /></>}</p>
                    {v.text ? <p className="small person-ventures">{v.text}</p>
                      : <div className="venture-chips">{v.chips.map((t) => <VentureChip key={t} title={t} />)}</div>}
                    {p.me && p.role === "owner" && <p className="small muted">{filterLine(p.venture_ids ?? [], all)}</p>}
                    {p.outside_hosted && <p className="small ind-text-warn">Statuses, counts and app-written titles only. No Leads,
                      Sessions, Documents or agent text.</p>}
                  </div>
                  <button type="button" onClick={() => setEditing(editing === p.id ? null : p.id)} aria-expanded={editing === p.id}>Edit</button>
                </li>
              );
            })}
            {invites.map((i) => {
              const v = venturesLine(i.role ?? "member", i.venture_ids ?? [], all);
              return (
                <li key={i.id} className="person person-invite">
                  <span className="avatar" aria-hidden>{i.display_name.slice(0, 1).toUpperCase()}</span>
                  <div className="grow person-info">
                    <p className="person-name"><b>{i.display_name}</b><RolePill role={i.role ?? "member"} />
                      {i.outside_hosted && <span className="pill pill-warn vault-pill"><i aria-hidden />Outside-hosted</span>}
                      <span className="pill pill-warn vault-pill"><i aria-hidden />Invite waiting</span></p>
                    <p className="muted small">Invited by {i.created_by_name} · link expires {localLabel(i.expires_at)}</p>
                    {v.text ? <p className="small person-ventures">{v.text}</p>
                      : <div className="venture-chips">{v.chips.map((t) => <VentureChip key={t} title={t} />)}</div>}
                  </div>
                  <button type="button" className="link strong" disabled={busy}
                    onClick={() => run(() => api.del(`/api/v2/people/invites/${encodeURIComponent(i.id)}`))}>Cancel invite</button>
                </li>
              );
            })}
          </ul>
          <p className="small muted narrow-only">Tap Edit to change a person's role and ventures.</p>
          {msg && <p className={`note small${msg.error ? " note-error" : ""}`} role={msg.error ? "alert" : "status"}>{msg.text}</p>}
        </div>

        <div className="card">
          <h2>Invite someone</h2>
          <form className="people-invite" onSubmit={(e) => { e.preventDefault(); if (name.trim()) invite(); }}>
            <div className="people-invite-row">
              <label className="people-field grow"><span className="field-label">Name</span>
                <input placeholder="Name, e.g. Dana Lim" value={name} maxLength={60} onChange={(e) => setName(e.target.value)} /></label>
              <div className="people-field"><p className="field-label">Role</p>
                <RoleSwitch role={inv.role} onChange={(role) => setInv({ ...inv, role })} /></div>
            </div>
            <div className="people-field">
              <p className="field-label">{member ? "Ventures this member sees" : "Ventures"}</p>
              {member ? <VenturePicks all={all} picked={inv.venture_ids} label="Ventures this member sees"
                onChange={(venture_ids) => setInv({ ...inv, venture_ids })} />
                : <p className="small muted">An owner sees all ventures; they pick their own My ventures filter later.</p>}
            </div>
            {member && <div className="people-toggle-row">
              <div className="grow"><b>Outside-hosted account</b>
                <p className="small muted">Turn on when an outside service signs in with it (like an outside bot).</p></div>
              <button type="button" role="switch" aria-checked={inv.outside_hosted} aria-label="Outside-hosted account"
                className={`toggle${inv.outside_hosted ? " on" : ""}`} onClick={() => setInv({ ...inv, outside_hosted: !inv.outside_hosted })}><span className="knob" /></button>
            </div>}
            {member && inv.outside_hosted && <OutsideBox />}
            <div className="row people-save">
              <button className="primary" disabled={busy || !name.trim()}>Create invite link</button>
              <span className="small muted">Asks for your passkey if your last check was over 10 minutes ago.</span>
            </div>
          </form>
          {created && (
            <div className="note">
              <p><b>Invite for {created.name}.</b> Send this link to them. They open it on their own phone or computer
                (on the tailnet) and create a passkey. It works once and expires {localLabel(created.expires_at)}.
                It is shown only now.</p>
              <p><code className="wrap">{created.link}</code></p>
              <div className="row">
                <button onClick={() => copy(created.link)}>Copy link</button>
                <button className="link" onClick={() => setCreated(null)}>Done</button>
              </div>
            </div>
          )}
        </div>
      </div>
      <div className="people-col">
        {open && <PersonPanel key={open.id} p={open} all={all} onClose={() => setEditing(null)} onToggleDisabled={toggle}
          onSaved={(text) => { setEditing(null); setMsg({ text }); load().catch(() => {}); }} />}
        <div className="card people-rules">
          <h2>What a member sees</h2>
          <p className="people-rule"><b className="ind-text-ok">Sees</b><span className="small muted">Overview counts, the board, Week
            (scorecard, the planner's assessment, the approved plan), Sessions read only, Leads and Ideas, trusted documents tagged
            to their ventures, their own notes.</span></p>
          <p className="people-rule"><b className="ind-text-bad">Never</b><span className="small muted">No card taps (approve, send,
            connect, confirm done), no {orchName()} or Chat, no Mail, no Decisions, no People, Connections or Automations. Push says
            only "&lt;Agent&gt; has an update".</span></p>
        </div>
        <p className="r3-note"><Icon name="alertNote" size={16} />Role, ventures, outside-hosted, disabling and the memory vault
          ask for your passkey if your last check was over 10 minutes ago. The last owner can never be made a member.</p>
      </div>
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

export type SettingsSection = "account" | "people" | "devices" | "private" | "connections" | "chat" | "notifications" | "email" | "automations"
  | "ventures" | "memory" | "orch-feedback" | "calendar" | "skills";
const SECTIONS: { id: SettingsSection; label: string; lead: string }[] = [
  { id: "account", label: "Account", lead: "Appearance on this device, your name, and signing out." },
  { id: "people", label: "People", lead: "People: who signs in, as owner or member, and which ventures each member sees." },
  { id: "devices", label: "Devices", lead: "Devices that can sign in with a passkey. Revoking one ends its sessions at once." },
  { id: "private", label: "Private details", get lead() { return `Details ${orchName()} never sends to anyone.`; } },
  { id: "connections", label: "Connections", lead: "Connections: apps that reach Pond from outside, and outside services Pond reads from." },
  { id: "chat", label: "Chat", lead: "Claude and ChatGPT for the Chat tab. Both use your own sign-ins and can only read." },
  { id: "notifications", label: "Notifications", lead: "Pushes to this phone for things waiting for you. Never mail text, contact names or amounts." },
  // Release 3.10: Settings → Google (the id stays "calendar", so old #settings?section=calendar links keep working)
  { id: "calendar", label: GOOGLE_LABEL, lead: GOOGLE_LEAD },
  { id: "email", label: "Email", get lead() { return `Mail accounts ${orchName()} can read and draft from. Nothing is sent without your tap. Each person adds their own.`; } },
  { id: "automations", label: "Automations", get lead() { return `Runs ${orchName()} does on its own, local time. Anything that leaves the company still waits for your tap.`; } },
  { id: "skills", label: "Skills", get lead() { return NEW_WORDS.skillsLead; } },
  { id: "ventures", label: "Ventures", lead: "Ventures: the businesses the weekly plan and the Friday scorecard are grouped by. One list for the whole business; every owner sees and edits it." },
  { id: "memory", label: "Memory", get lead() { return `What ${orchName()} and Chat can look up for you, built by the app from its own records. No model writes here.`; } },
  { id: "orch-feedback", get label() { return `${orchName()} feedback`; }, get lead() { return `${orchName()} feedback: the answers you rated, newest first, for your own review. ${orchName()} never reads them.`; } },
];

export default function Settings({ onSignedOut, onRenamed, section, setSection, openDocuments, openChat, openDecisions, decisions = 0,
  openMail, integrations = [], openCard, openWeek, weekWaiting = false, openLeads, staleLeads = 0, openIdeas, isOwner = true,
  outsideHosted = false, displayName, openCalendar }: {
  onSignedOut: () => void; onRenamed: () => void;
  section: SettingsSection; setSection: (s: SettingsSection) => void;
  /** Release 3.4: each is left out for a person who does not get that screen (a member has no Chat, Mail or Decisions;
   * an outside-hosted member no Documents, Leads or Ideas). */
  openDocuments?: () => void; openChat?: () => void;
  /** Release 3.4: a member gets Account, Devices and Notifications only. */
  isOwner?: boolean; outsideHosted?: boolean; displayName?: string | null;
  openDecisions?: () => void; decisions?: number;
  openMail?: () => void; integrations?: Integration[]; openCard?: (id: string) => void;
  /** Release 3.3: the Review screen; on a phone it is the first row here. */
  openWeek?: () => void; weekWaiting?: boolean;
  /** Release 3.4: Leads, the row under Week on a phone, with the "n no contact 5+" pill. */
  openLeads?: () => void; staleLeads?: number;
  /** Release 3.4: Ideas, the row under Leads on a phone (a Documents sub-tab on the desktop). */
  openIdeas?: () => void;
  /** Release 3.8: the Calendar screen, the first row here on a phone (left out for the outside-hosted member). */
  openCalendar?: () => void;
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
    await logout();  // an already-dead session (401) still signs out here
    onSignedOut();
  }

  // Release 3.9 Task 10: a section with unsaved edits (a skill) asks before another section replaces it.
  const [askSection, setAskSection] = useState<SettingsSection | null>(null);
  const pick = (s: SettingsSection) => { if (s !== section && hasUnsaved()) setAskSection(s); else setSection(s); };
  const lead = SECTIONS.find((x) => x.id === section)?.lead;
  return (
    <section>
      {/* Phone: the tab bar is full, so Calendar, Week, Leads, Ideas, Decisions, Mail, Documents and Chat live here under More. */}
      {openCalendar && (
        <button className="more-entry narrow-only-flex" onClick={openCalendar}>
          <span className="doc-empty-badge small-badge"><Icon name="calendar" size={22} /></span>
          <span className="grow"><b>Calendar</b><span className="meta block">Your Google Calendar: month, week and agenda</span></span>
          <Icon name="chevRight" size={16} />
        </button>
      )}
      {openWeek && (
        <button className={`more-entry narrow-only-flex${weekWaiting ? " more-entry-on" : ""}`} onClick={openWeek}>
          <span className="doc-empty-badge small-badge"><Icon name="calendar" size={22} /></span>
          <span className="grow"><b>Week</b><span className="meta block">{isOwner ? "Friday scorecard, what the planner reports and next week's plan"
            : "Your ventures' scorecard, what the planner reports and the approved plan. Read only"}</span></span>
          {weekWaiting && <span className="pill pill-warn vault-pill more-waiting"><i aria-hidden />Card waiting</span>}
          <Icon name="chevRight" size={16} />
        </button>
      )}
      {openLeads && (
        <button className="more-entry narrow-only-flex" onClick={openLeads}>
          <span className="doc-empty-badge small-badge"><Icon name="leads" size={22} /></span>
          <span className="grow"><b>Leads</b><span className="meta block">{isOwner ? "Who each venture is talking to" : "Your ventures' leads · read only"}</span></span>
          {staleLeads > 0 && <span className="pill pill-warn vault-pill more-waiting"><i aria-hidden />{staleLeads} no contact 5+</span>}
          <Icon name="chevRight" size={16} />
        </button>
      )}
      {openIdeas && (
        <button className="more-entry narrow-only-flex" onClick={openIdeas}>
          <span className="doc-empty-badge small-badge"><Icon name="idea" size={22} /></span>
          <span className="grow"><b>Ideas</b><span className="meta block">{isOwner ? "Money ideas and web-app ideas" : "Your ventures' ideas · read only"}</span></span>
          <Icon name="chevRight" size={16} />
        </button>
      )}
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
      {openDocuments && <button className="more-entry narrow-only-flex" onClick={openDocuments}>
        <span className="doc-empty-badge small-badge"><Icon name="doc" size={24} /></span>
        <span className="grow"><b>Documents</b><span className="meta block">{isOwner ? `Notes and drafts from you, ${orchName()}, Claude and ChatGPT`
          : "Shared with your ventures, and your own notes"}</span></span>
        <Icon name="chevRight" size={16} />
      </button>}
      {/* Release 3.9 Task 10: Settings → Skills, a row of its own on a phone (owners only). */}
      {isOwner && <button className="more-entry narrow-only-flex" onClick={() => { pick("skills"); requestAnimationFrame(() => document.querySelector(".settings-head")?.scrollIntoView()); }}>
        <span className="doc-empty-badge small-badge"><Icon name="playbook" size={22} /></span>
        <span className="grow"><b>Skills</b><span className="meta block">How-tos your agents and {orchName()} follow</span></span>
        <Icon name="chevRight" size={16} />
      </button>}
      {openChat && <button className="more-entry narrow-only-flex" onClick={openChat}>
        <span className="doc-empty-badge small-badge"><Icon name="chat" size={24} /></span>
        <span className="grow"><b>Chat</b><span className="meta block">Talk with Claude and ChatGPT on your own sign-ins</span></span>
        <Icon name="chevRight" size={16} />
      </button>}
      {!isOwner && <p className="small muted narrow-only-block more-note">Members have no {orchName()}, Tasks, Decisions, Mail or Chat.</p>}
      <header className="settings-head">
        <div className="grow">
          <h1>Settings</h1>
          <p className="muted small">{lead}</p>
        </div>
        <div className="panel-switches settings-sections" role="group" aria-label="Settings sections">
          {SECTIONS.filter((x) => sectionAllowed(x.id, { role: isOwner ? "owner" : "member", outside_hosted: outsideHosted })).map((x) => (
            <button key={x.id} aria-pressed={section === x.id} className={section === x.id ? "active" : ""}
              onClick={() => pick(x.id)}>{x.label}</button>
          ))}
        </div>
      </header>
      {section === "connections" && <Connections />}
      {section === "calendar" && !outsideHosted && <CalendarSettings isOwner={isOwner} openCalendar={openCalendar} />}
      {section === "chat" && <ChatSettings />}
      {section === "private" && <PrivateDetails />}
      {section === "notifications" && <NotificationSettings />}
      {section === "email" && <MailSettings />}
      {section === "automations" && <AutomationSettings integrations={integrations} openCard={(id) => openCard?.(id)} />}
      {section === "ventures" && <VentureSettings integrations={integrations} />}
      {section === "skills" && isOwner && <SkillSettings />}
      {askSection && <ConfirmDialog title={leaveWords()?.title ?? "Discard your changes?"} body={leaveWords()?.body ?? "Your edits are not saved yet."}
        confirm="Discard changes" cancel="Keep editing" danger onClose={() => setAskSection(null)}
        onConfirm={() => { setLeaveGuard(null); setSection(askSection); setAskSection(null); }} />}
      {section === "memory" && <MemorySettings openPeople={() => setSection("people")} />}
      {section === "orch-feedback" && isOwner && <OrchFeedbackSettings />}
      {section === "people" && isOwner && <People />}
      {section === "account" && <>
        <AppearanceCard />
        <YourName key={displayName ?? ""} name={displayName ?? ""} onRenamed={onRenamed} />
        {!isOwner && <MyVenturesCard outsideHosted={outsideHosted} />}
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
