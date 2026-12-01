import { useCallback, useEffect, useRef, useState } from "react";
import { api, isUuid, setUnauthorizedHandler, type AuthStatus, type Integration } from "./api";
import { setConnectorUrl } from "./connectorText";
import { setLocalZone } from "./localtime";
import { setVoiceLang } from "./voice";
import { setOrchestrator } from "./orchestrator.ts";
import { createVersionCheck, ownBuild, updateLabel } from "./appVersion";
import type { CurrentRun } from "./orchStream";
import { ConfirmDialog } from "./ConfirmDialog";
import { hasUnsaved, leaveWords, setLeaveGuard } from "./leaveGuard";
import { localTime } from "./localtime";
import { clearPersonal, setPerson } from "./personal";
import { sectionAllowed, tabAllowed } from "./peopleText";
import Agents, { type BoardFocus } from "./screens/Agents";
import MissionControl from "./screens/MissionControl";
import Sessions, { type Scope } from "./screens/Sessions";
import Inbox from "./screens/Inbox";
import Orchestrator, { type OrchLink } from "./screens/Orchestrator";
import Settings, { type SettingsSection } from "./screens/Settings";
import Connect from "./screens/Connect";
import Chat from "./screens/Chat";
import Documents from "./screens/Documents";
import Tasks from "./screens/Tasks";
import Decisions, { type DecisionLink } from "./screens/Decisions";
import Mail from "./screens/Mail";
import Leads, { type LeadsFocus } from "./screens/Leads";
import Ideas from "./screens/Ideas";
import Week from "./screens/Week";
import SignIn from "./screens/SignIn";
import { orchName } from "./orchestrator.ts";
import Calendar, { type CalendarNotice } from "./screens/Calendar";
import { connectErrorText } from "./calendarText";
import { connectedText } from "./studioText";
import { TextIcon } from "./icons";

type Tab = "mission" | "calendar" | "week" | "agents" | "sessions" | "orchestrator" | "documents" | "chat" | "decisions" | "mail" | "leads" | "ideas" | "tasks" | "inbox" | "settings";
/** `wideOnly`: the phone tab bar is full, so that screen is reached from More (Settings) there. `sub`: no nav item of its
 * own (Ideas is a Documents sub-tab on the desktop and a More row on a phone); the named item shows as current. */
const TABS: { id: Tab; label: string; short?: string; icon: React.ReactNode; wideOnly?: boolean; sub?: Tab }[] = [
  { id: "mission", label: "Overview", short: "Home", icon: "◎" },
  { id: "calendar", label: "Calendar", icon: <TextIcon name="calendar" size={18} />, wideOnly: true },
  { id: "week", label: "Week", icon: "▦", wideOnly: true },
  { id: "agents", label: "Agents", icon: "◇" },
  { id: "sessions", label: "Sessions", short: "Sessions", icon: "☰" },
  { id: "orchestrator", get label() { return orchName(); }, get short() { return orchName(); }, icon: "✦" },
  { id: "documents", label: "Documents", short: "Docs", icon: "▤", wideOnly: true },
  { id: "chat", label: "Chat", icon: "❝", wideOnly: true },
  { id: "decisions", label: "Decisions", icon: "☑", wideOnly: true },
  { id: "mail", label: "Mail", icon: "@", wideOnly: true },
  { id: "leads", label: "Leads", icon: "☺", wideOnly: true },
  { id: "ideas", label: "Ideas", icon: "✦", wideOnly: true, sub: "documents" },
  { id: "tasks", label: "Tasks", icon: "✓" },
  { id: "inbox", label: "Inbox", icon: "✉" },
  { id: "settings", label: "Settings", short: "More", icon: "⚙" },
];

// An invite link is /?invite=<code>. It is read once and removed from the address bar.
const takeInvite = (): string | null => {
  const url = new URL(location.href);
  const code = url.searchParams.get("invite");
  if (code) { url.searchParams.delete("invite"); history.replaceState(null, "", url.pathname + url.search + url.hash); }
  return code;
};
const INVITE = takeInvite();

/** "#documents?doc=<id>" -> the tab and its parameters. #ask is the old link to the orchestrator. */
const readHash = (): { tab: Tab; params: URLSearchParams } => {
  const raw = location.hash.slice(1);
  const q = raw.indexOf("?");
  const name = q < 0 ? raw : raw.slice(0, q);
  const h = (name === "ask" ? "orchestrator" : name) as Tab;
  return { tab: TABS.some((t) => t.id === h) ? h : "mission", params: new URLSearchParams(q < 0 ? "" : raw.slice(q + 1)) };
};
const SECTIONS: SettingsSection[] = ["account", "people", "devices", "private", "connections", "chat", "notifications", "email", "automations", "ventures", "memory", "orch-feedback", "calendar", "skills"];
/** Mail thread keys are 32 hex characters (opaque, from the server). */
const isThreadKey = (s: string | null | undefined): s is string => typeof s === "string" && /^[0-9a-f]{32}$/.test(s);
// The consent page Claude or ChatGPT's waiting page points to: /connect?req=<id>.
const CONNECT_REQ = location.pathname === "/connect"
  ? (r => (isUuid(r) ? r : null))(new URLSearchParams(location.search).get("req")) : undefined;

export default function App() {
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [rawTab, setTab] = useState<Tab>(() => readHash().tab);
  const [integrations, setIntegrations] = useState<Integration[]>([]);
  const [observedAt, setObservedAt] = useState<Date | null>(null);
  const [online, setOnline] = useState(navigator.onLine);
  const [scope, setScope] = useState<Scope | null>(null);
  const [focus, setFocus] = useState<string | null>(null);
  const [askFocus, setAskFocus] = useState<{ id: string; title: string } | null>(null);
  const [activeThread, setActiveThread] = useState<string | null>(null);
  const [unread, setUnread] = useState(0);
  // Open cards waiting for the owner (the Decisions badge; on a phone also on More).
  const [decisions, setDecisions] = useState(0);
  // A Weekly plan card is waiting (release 3.3: "Card waiting" on Week under More).
  const [weekWaiting, setWeekWaiting] = useState(false);
  const [invite, setInvite] = useState<string | null>(INVITE);
  const [openDoc, setOpenDoc] = useState<string | null>(null);
  const [openChat, setOpenChat] = useState<string | null>(null);
  const [openMail, setOpenMail] = useState<string | null>(null);
  // Release 3.4: a link into Leads (the stale filter from Catch me up, one lead from Mail) and the stale count (More).
  const [leadsFocus, setLeadsFocus] = useState<LeadsFocus | null>(null);
  const [staleLeads, setStaleLeads] = useState(0);
  const [orchLink, setOrchLink] = useState<OrchLink | null>(null);
  const [boardFocus, setBoardFocus] = useState<BoardFocus | null>(null);
  // Release 3.9: the Pond agent page open on the Agents tab (#agents?pond=<id>; Back closes it).
  const [pondOpen, setPondOpen] = useState<string | null>(null);
  // Release 3.10 Task 12: a file notice opens the page on its Files tab at that delivery (#agents?pond=<id>&tab=files).
  const [pondFiles, setPondFiles] = useState<{ delivery: string | null; n: number } | null>(null);
  // Whether the open page was opened from the board in this tab: "‹ Agents" then goes back instead of adding an entry.
  const pondFromBoard = useRef(false);
  const [section, setSection] = useState<SettingsSection>("account");
  // Release 3.8: Google's redirect back (#calendar?connected=1 or ?calendar_error=<code>), read once. Release 3.10:
  // `drive_scope` is a Drive refusal (the calendar was granted), `scope` a calendar one, so the words never mix them up.
  const [calNotice, setCalNotice] = useState<CalendarNotice | null>(null);
  // A tab switch or a hash navigation waiting on "discard your changes?".
  // Release 3.6.2: `reload` is the update bar's Update (iOS home-screen apps never fire beforeunload, so it asks here).
  const [leaving, setLeaving] = useState<{ tab?: Tab; hash?: string; reload?: boolean } | null>(null);

  // Release 3.4: whether the signed-in person is an owner, for the polls that only owners may make (Decisions).
  const owner = useRef(false);
  const refreshAuth = useCallback(async () => {
    try {
      const a = await api.get<AuthStatus>("/api/v2/auth/status");
      if (!a.authenticated) clearPersonal();
      setPerson(a.authenticated ? (a.user_id ?? null) : null);  // per-person browser storage (personal.ts)
      if (a.instance) {
        setLocalZone(a.instance.utc_offset_minutes); setConnectorUrl(a.instance.connector_url); setVoiceLang(a.instance.voice_lang);
        setOrchestrator(a.instance.orchestrator_name, a.instance.orchestrator_tag);
      }
      owner.current = a.authenticated && a.role === "owner";
      setAuth(a);
    }
    catch { setAuth((a) => a ?? { authenticated: false, has_owner: true, device_id: null }); }
  }, []);

  const loadIntegrations = useCallback(async () => {
    try {
      setIntegrations((await api.get<{ data: Integration[] }>("/api/v2/integrations")).data);
      setUnread((await api.get<{ unread: number }>("/api/v2/notifications")).unread);
      if (owner.current) api.get<{ count: number }>("/api/v2/decisions/count").then((r) => setDecisions(r.count)).catch(() => { /* keeps the last count */ });
      api.get<{ weeks: { card: { status: string } | null }[] }>("/api/v2/weeks")
        .then((r) => setWeekWaiting(r.weeks.some((w) => w.card?.status === "proposed"))).catch(() => { /* keeps the last state */ });
      setObservedAt(new Date());
    } catch { /* 401 is handled globally; offline keeps last data with a banner */ }
  }, []);

  useEffect(() => {
    // The session ended: the next person in this tab must find nothing of this one's left in the browser.
    setUnauthorizedHandler(() => { clearPersonal(); setPerson(null); setAuth((a) => (a ? { ...a, authenticated: false } : a)); });
    refreshAuth();
    // A deep link opens the item it names, then the address bar keeps only the tab.
    const onHash = (e?: HashChangeEvent) => {
      // Browser Back/Forward or a pasted link while a document draft is unsaved: put the address back and ask first.
      if (e && hasUnsaved()) {
        const target = location.hash;
        // A new entry (not a replace): the entry Back landed on keeps its own address, so pressing Back again
        // asks again instead of skipping past it.
        history.pushState(null, "", `${location.pathname}${location.search}${new URL(e.oldURL).hash}`);
        setLeaving({ hash: target });
        return;
      }
      const { tab: t, params } = readHash();
      // Ids from the address bar must be UUIDs; anything else is ignored before it reaches state or an API path.
      const p = (k: string) => { const v = params.get(k); return isUuid(v) ? v : undefined; };
      let next = t;
      if (t === "documents" && p("doc")) setOpenDoc(p("doc")!);
      if (t === "chat" && p("c")) setOpenChat(p("c")!);
      if (t === "mail" && isThreadKey(params.get("thread"))) setOpenMail(params.get("thread"));
      if (t === "leads" && (params.get("stale") || p("lead"))) {
        setLeadsFocus({ stale: /^\d{1,3}$/.test(params.get("stale") ?? "") || undefined, fromCatchup: params.get("from") === "catchup" || undefined,
          lead: p("lead"), n: Date.now() });
      }
      if (t === "orchestrator" && (p("thread") || p("card") || p("task") || p("memory") || params.get("panel") === "reminders")) {
        setOrchLink({ thread: p("thread"), card: p("card"), task: p("task"), memory: p("memory"),
          reminders: params.get("panel") === "reminders" || undefined, n: Date.now() });
      }
      if (t === "calendar" && params.get("connected") === "1") setCalNotice({ text: connectedText(params.get("drive") === "1") });
      else if (t === "calendar" && params.get("calendar_error")) {
        const code = params.get("calendar_error") ?? "";
        // Release 3.10 Task 12: a Drive refusal lands here, where there is no Drive button: it offers Settings → Google
        setCalNotice({ text: connectErrorText(code), error: true, settings: code === "drive_scope" || undefined });
      }
      if (t === "agents" && p("session")) { setFocus(p("session")!); next = "sessions"; }
      // #agents?item=<task>&n=<n>: the board opens that item's stages (catch me up, Overview, the orchestrator's note).
      if (t === "agents" && p("item")) {
        const n = Number(params.get("n"));
        setBoardFocus({ task: p("item")!, n: Number.isInteger(n) && n >= 1 && n <= 20 ? n : null, at: Date.now() });
      }
      // #agents?pond=<id> opens that Pond agent's page; the address keeps it, so Back (Android too) returns to the board.
      const pond = t === "agents" ? p("pond") ?? null : null;
      if (t === "agents") setPondOpen(pond);
      if (pond === null) pondFromBoard.current = false;
      const files = pond !== null && params.get("tab") === "files";
      setPondFiles(files ? { delivery: p("delivery") ?? null, n: Date.now() } : null);
      const keep = pond !== null && [...params.keys()].every((k) => k === "pond" || (files && (k === "tab" || k === "delivery")));
      const sec = (params.get("section") || undefined) as SettingsSection | undefined;
      if (t === "settings" && sec && SECTIONS.includes(sec)) setSection(sec);
      if (!keep && ([...params.keys()].length || next !== t)) history.replaceState(null, "", `${location.pathname}${location.search}#${next}`);
      setTab(next);
    };
    onHash();
    const net = () => setOnline(navigator.onLine);
    addEventListener("hashchange", onHash);
    addEventListener("online", net);
    addEventListener("offline", net);
    return () => { removeEventListener("hashchange", onHash); removeEventListener("online", net); removeEventListener("offline", net); };
  }, [refreshAuth]);

  // Who is signed in on this tab: the polls and counts below start over when it changes.
  const person = auth?.authenticated ? (auth.user_id ?? "signed-in") : null;
  useEffect(() => {
    if (!person) return;
    loadIntegrations();
    const t = setInterval(loadIntegrations, 30000);
    return () => clearInterval(t);
  }, [person, loadIntegrations]);

  // The counts belong to the person signed in: a sign-out or another person signing in on this tab starts them
  // from zero, so a shared browser never shows the next person this one's counts (Decisions, stale leads).
  useEffect(() => {
    setDecisions(0); setStaleLeads(0); setWeekWaiting(false); setUnread(0);
  }, [person]);
  // A tab this person does not get (a member on #orchestrator, the webhook agent on #leads): Overview, and the address says so.
  useEffect(() => {
    if (auth?.authenticated && !tabAllowed(rawTab, auth)) {
      history.replaceState(null, "", `${location.pathname}${location.search}#mission`);
      setTab("mission");
    }
  }, [auth, rawTab]);

  // Release 3.6.2: "A new version of Pond is ready." iOS keeps a home-screen app's old page alive after a deploy, so
  // coming back to the front (visibilitychange → visible, focus; at most once a minute) asks which build the server
  // serves. Update reloads; nothing reloads by itself (the owner may be typing), and there is no dismiss: the next visit asks.
  const [updateReady, setUpdateReady] = useState(false);
  const [orchLive, setOrchLive] = useState(false);
  useEffect(() => {
    if (!person) return;
    const check = createVersionCheck({ own: ownBuild(), now: () => Date.now(),
      fetchBuild: () => api.get<unknown>("/api/v2/version") });
    let gone = false;
    const run = async () => {
      const ready = await check();
      if (ready === null || gone) return;  // not asked (throttled), or no answer: the bar stays as it was
      setUpdateReady(ready);
      // An orchestrator run survives a reload (Release 3.6): the button says so. Only owners run the orchestrator (runs/current is theirs).
      if (!ready || !owner.current) { setOrchLive(false); return; }
      api.get<CurrentRun>("/api/v2/orchestrator/runs/current")
        .then((c) => { if (!gone) setOrchLive(!!c.turn_id && !c.done); })
        .catch(() => { /* keeps the last label */ });
    };
    const onVisible = () => { if (document.visibilityState === "visible") void run(); };
    const onFocus = () => { void run(); };
    document.addEventListener("visibilitychange", onVisible);
    addEventListener("focus", onFocus);
    return () => { gone = true; document.removeEventListener("visibilitychange", onVisible); removeEventListener("focus", onFocus); };
  }, [person]);

  // Owners: the "n no contact 5+" pill on More → Leads (the catch-me-up line is owners-only too).
  const isOwnerRole = auth?.authenticated && auth.role === "owner";
  useEffect(() => {
    if (!isOwnerRole) return;
    const get = () => api.get<{ leads: unknown[] }>("/api/v2/leads?stale_days=5").then((r) => setStaleLeads(r.leads.length)).catch(() => { /* keeps the last count */ });
    get();
    const t = setInterval(get, 60000);
    return () => clearInterval(t);
  }, [isOwnerRole, person]);

  const go = (t: Tab, force = false) => {
    if (!force && t !== rawTab && hasUnsaved()) { setLeaving({ tab: t }); return; }
    location.hash = t; setTab(t);
  };
  const clearOpenDoc = useCallback(() => setOpenDoc(null), []);
  const clearOpenChat = useCallback(() => setOpenChat(null), []);
  const clearOpenMail = useCallback(() => setOpenMail(null), []);
  const clearLeadsFocus = useCallback(() => setLeadsFocus(null), []);
  const openOrchFrom = (l: DecisionLink) => { setOrchLink({ ...l, n: Date.now() }); go("orchestrator"); };
  const clearBoardFocus = useCallback(() => setBoardFocus(null), []);
  const openSession = (id: string) => { setFocus(id); go("sessions"); };
  const openThread = (id: string) => { setOrchLink({ thread: id, n: Date.now() }); go("orchestrator"); };
  /** A board link the app made itself (`#agents?item=…`); anything else just opens the board. */
  const openBoard = (link?: string | null) => { if (link && /^#agents\?item=[0-9a-f-]{36}(&n=\d+)?$/i.test(link)) location.hash = link; else go("agents"); };

  if (!auth) return <div className="boot" />;
  if (!auth.authenticated) return <SignIn hasOwner={auth.has_owner} invite={invite}
    onSignedIn={() => { setInvite(null); refreshAuth(); }} />;
  if (CONNECT_REQ !== undefined) return <Connect reqId={CONNECT_REQ} />;
  // Release 3.4: a member never gets an owner's tab (a link to one opens Overview), and an outside-hosted member no
  // Sessions, Documents, Leads or Ideas. The server refuses them anyway; this keeps the app from offering them.
  const tab = tabAllowed(rawTab, auth) ? rawTab : "mission";
  const ownerView = auth.role === "owner";
  const shownSection = sectionAllowed(section, auth) ? section : "account";

  return (
    <div className="shell">
      <nav className="nav" aria-label="Main">
        <div className="brand"><img className="brand-logo" src="/icons/icon-192.png" alt="Pond" width={72} height={72} /></div>
        {TABS.filter((t) => !t.sub && tabAllowed(t.id, auth)).map((t) => (
          <button key={t.id} className={`nav-item${tab === t.id || TABS.find((x) => x.id === tab)?.sub === t.id ? " active" : ""}${t.wideOnly ? " nav-wide-only" : ""}${t.id === "settings" && (tab === "documents" || tab === "chat" || tab === "decisions" || tab === "mail" || tab === "leads" || tab === "ideas" || tab === "week" || tab === "calendar") ? " active-narrow" : ""}`} aria-current={tab === t.id}
            onClick={() => go(t.id)}>
            <span className="nav-icon" aria-hidden>{t.icon}{t.id === "inbox" && unread > 0 && <b className="badge">{unread > 99 ? "99+" : unread}</b>}
              {t.id === "decisions" && ownerView && decisions > 0 && <b className="badge">{decisions > 99 ? "99+" : decisions}</b>}
              {t.id === "settings" && ownerView && decisions > 0 && <b className="badge more-badge" aria-label={`${decisions} decisions waiting`}>{decisions > 99 ? "99+" : decisions}</b>}</span><span className="nav-label">{t.label}</span><span className="nav-short">{t.short ?? t.label}</span>
          </button>
        ))}
      </nav>
      <main className="content">
        {/* The status region is always mounted (empty until a new build is found): VoiceOver on iOS announces text put
            into a live region, not a region that appears already holding it. */}
        <div role="status" aria-live="polite" className="update-status">
          {updateReady && (
            <div className="update-bar"><span>A new version of Pond is ready.</span>
              <button className="primary" onClick={() => { if (hasUnsaved()) setLeaving({ reload: true }); else location.reload(); }}>{updateLabel(orchLive)}</button></div>
          )}
        </div>
        {invite && (
          <div className="banner" role="status">You opened an invite link while signed in as {auth.display_name ?? "an owner"}.
            Invites are for the new person: open the link on their own phone or computer.{" "}
            <button className="link" onClick={() => setInvite(null)}>Dismiss</button></div>
        )}
        {!online && (
          <div className="banner" role="status">Disconnected. Showing the last data from {observedAt ? localTime(observedAt) : "earlier"}.
            Changes are blocked until you're back online.</div>
        )}
        {tab === "mission" && <MissionControl integrations={integrations} reload={loadIntegrations} openBoard={openBoard} isOwner={ownerView}
          outsideHosted={!!auth.outside_hosted} openCalendar={tabAllowed("calendar", auth) ? () => go("calendar") : undefined} />}
        {tab === "calendar" && <Calendar notice={calNotice} clearNotice={() => setCalNotice(null)}
          openSettings={() => { setSection("calendar"); go("settings"); }} />}
        {tab === "week" && <Week isOwner={auth.role === "owner"} onWaiting={setWeekWaiting}
          openCard={(id) => { setOrchLink({ card: id, n: Date.now() }); go("orchestrator"); }}
          openThread={openThread} openDoc={(id) => { location.hash = `documents?doc=${id}`; }} />}
        {tab === "agents" && <Agents integrations={integrations} reload={loadIntegrations} isOwner={ownerView} outsideHosted={!!auth.outside_hosted} focus={boardFocus} clearFocus={clearBoardFocus}
          pondOpen={pondOpen} pondFiles={pondFiles} openPond={(id) => {
            if (id) { pondFromBoard.current = true; location.hash = `agents?pond=${id}`; }
            else if (pondFromBoard.current) history.back();  // the board is the entry before: no new entry
            else location.hash = "agents";
          }}
          openSession={openSession} openThread={openThread}
          openSessions={(p) => { setScope({ integrationId: p.integration_id, profileKey: p.profile_key }); go("sessions"); }} />}
        {tab === "sessions" && <Sessions integrations={integrations} scope={scope} setScope={setScope} isOwner={ownerView}
          focus={focus} clearFocus={() => setFocus(null)}
          askAbout={(s) => { setAskFocus(s); go("orchestrator"); }} />}
        {tab === "decisions" && <Decisions integrations={integrations} onCount={setDecisions} openOrch={openOrchFrom}
          openSession={openSession} openBoard={openBoard} />}
        {tab === "mail" && <Mail openOrch={openOrchFrom} focusThread={openMail} clearFocus={clearOpenMail}
          openVips={() => { setSection("email"); go("settings"); }} openMore={() => go("settings")} />}
        {tab === "leads" && <Leads isOwner={auth.role === "owner"} focus={leadsFocus} clearFocus={clearLeadsFocus}
          openOrch={openOrchFrom} openMore={() => go("settings")} openCatchup={() => go("orchestrator")} />}
        {tab === "orchestrator" && <Orchestrator integrations={integrations} ownerName={auth.display_name} focusSession={askFocus} clearFocus={() => setAskFocus(null)}
          decisions={decisions} openDecisions={() => go("decisions")} onDecisionsChanged={loadIntegrations}
          activeThread={activeThread} setActiveThread={setActiveThread} link={orchLink} clearLink={() => setOrchLink(null)}
          openBoard={openBoard}
          openLink={(c) => {
            if (c.session_id) { setFocus(c.session_id); go("sessions"); }
            else if (c.task_id) go("tasks");
            else if (isUuid(c.document_id)) location.hash = `documents?doc=${c.document_id}`;
          }} />}
        {tab === "tasks" && <Tasks integrations={integrations} openSession={(id) => { setFocus(id); go("sessions"); }} />}
        {tab === "inbox" && <Inbox onRead={loadIntegrations} isOwner={ownerView}
          onOpen={(link) => {
            // Release 3.10 Task 12: a file notice opens the agent's Files tab at that delivery
            if (link.pond && isUuid(link.pond)) {
              location.hash = `agents?pond=${link.pond}&tab=files${isUuid(link.delivery) ? `&delivery=${link.delivery}` : ""}`;
            }
            else if (link.mail_thread && isThreadKey(link.mail_thread)) { setOpenMail(link.mail_thread); go("mail"); }
            else if (link.card_id || link.thread_id) { setOrchLink({ card: link.card_id, thread: link.thread_id, n: Date.now() }); go("orchestrator"); }
            else if (link.task_id) go("tasks");
            else if (link.session_id) { setFocus(link.session_id); go("sessions"); }
          }} />}
        {tab === "documents" && <Documents openDoc={openDoc} clearOpenDoc={clearOpenDoc}
          openIdeas={tabAllowed("ideas", auth) ? () => go("ideas") : undefined} isOwner={ownerView} />}
        {tab === "ideas" && <Ideas isOwner={auth.role === "owner"} openMore={() => go("settings")} openDocuments={() => go("documents")}
          openDoc={(id) => { location.hash = `documents?doc=${id}`; }} />}
        {tab === "chat" && <Chat openId={openChat} clearOpen={clearOpenChat} ownerName={auth.display_name} integrations={integrations}
          openSettings={() => { location.hash = "settings?section=chat"; }} />}
        {tab === "settings" && <Settings onSignedOut={refreshAuth} onRenamed={refreshAuth} section={shownSection} setSection={setSection}
          isOwner={ownerView} outsideHosted={!!auth.outside_hosted} displayName={auth.display_name}
          openDocuments={tabAllowed("documents", auth) ? () => go("documents") : undefined}
          openChat={ownerView ? () => go("chat") : undefined} openDecisions={ownerView ? () => go("decisions") : undefined} decisions={ownerView ? decisions : 0}
          openMail={ownerView ? () => go("mail") : undefined} integrations={integrations} openWeek={() => go("week")} weekWaiting={weekWaiting}
          openLeads={tabAllowed("leads", auth) ? () => go("leads") : undefined} staleLeads={ownerView ? staleLeads : 0}
          openIdeas={tabAllowed("ideas", auth) ? () => go("ideas") : undefined}
          openCalendar={tabAllowed("calendar", auth) ? () => go("calendar") : undefined}
          openCard={(id) => { setOrchLink({ card: id, n: Date.now() }); go("orchestrator"); }} />}
      </main>
      {leaving && (
        <ConfirmDialog title={leaveWords()?.title ?? "Discard your changes?"}
          body={leaveWords()?.body ?? "Your edits to this document are not saved yet. Leaving now drops them."}
          confirm="Discard changes" cancel="Keep editing" danger onClose={() => setLeaving(null)}
          onConfirm={() => {
            const l = leaving;
            setLeaving(null);
            setLeaveGuard(null);
            if (l.reload) location.reload();  // the document's beforeunload asks hasUnsaved(), now false
            else if (l.tab) go(l.tab, true);
            else if (l.hash !== undefined) location.hash = l.hash;  // fires hashchange again, now with nothing unsaved
          }} />
      )}
    </div>
  );
}
