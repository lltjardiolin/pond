import { useCallback, useEffect, useState } from "react";
import { api, isUuid, setUnauthorizedHandler, type AuthStatus, type Integration } from "./api";
import { setConnectorUrl } from "./connectorText";
import { setLocalZone } from "./localtime";
import { setVoiceLang } from "./voice";
import { setOrchestrator } from "./orchestrator.ts";
import { ConfirmDialog } from "./ConfirmDialog";
import { hasUnsaved, setLeaveGuard } from "./leaveGuard";
import { localTime } from "./localtime";
import { clearPersonal, setPerson } from "./personal";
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
import SignIn from "./screens/SignIn";
import { orchName } from "./orchestrator.ts";

type Tab = "mission" | "agents" | "sessions" | "orchestrator" | "documents" | "chat" | "decisions" | "mail" | "tasks" | "inbox" | "settings";
/** `wideOnly`: the phone tab bar is full, so that screen is reached from More (Settings) there. */
const TABS: { id: Tab; label: string; short?: string; icon: string; wideOnly?: boolean }[] = [
  { id: "mission", label: "Overview", short: "Home", icon: "◎" },
  { id: "agents", label: "Agents", icon: "◇" },
  { id: "sessions", label: "Sessions", short: "Sessions", icon: "☰" },
  { id: "orchestrator", get label() { return orchName(); }, get short() { return orchName(); }, icon: "✦" },
  { id: "documents", label: "Documents", short: "Docs", icon: "▤", wideOnly: true },
  { id: "chat", label: "Chat", icon: "❝", wideOnly: true },
  { id: "decisions", label: "Decisions", icon: "☑", wideOnly: true },
  { id: "mail", label: "Mail", icon: "@", wideOnly: true },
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
const SECTIONS: SettingsSection[] = ["account", "devices", "private", "connections", "chat", "notifications", "email", "automations", "memory"];
/** Mail thread keys are 32 hex characters (opaque, from the server). */
const isThreadKey = (s: string | null | undefined): s is string => typeof s === "string" && /^[0-9a-f]{32}$/.test(s);
// The consent page Claude or ChatGPT's waiting page points to: /connect?req=<id>.
const CONNECT_REQ = location.pathname === "/connect"
  ? (r => (isUuid(r) ? r : null))(new URLSearchParams(location.search).get("req")) : undefined;

export default function App() {
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [tab, setTab] = useState<Tab>(() => readHash().tab);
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
  const [invite, setInvite] = useState<string | null>(INVITE);
  const [openDoc, setOpenDoc] = useState<string | null>(null);
  const [openChat, setOpenChat] = useState<string | null>(null);
  const [openMail, setOpenMail] = useState<string | null>(null);
  const [orchLink, setOrchLink] = useState<OrchLink | null>(null);
  const [boardFocus, setBoardFocus] = useState<BoardFocus | null>(null);
  const [section, setSection] = useState<SettingsSection>("account");
  // A tab switch or a hash navigation waiting on "discard your changes?".
  const [leaving, setLeaving] = useState<{ tab?: Tab; hash?: string } | null>(null);

  const refreshAuth = useCallback(async () => {
    try {
      const a = await api.get<AuthStatus>("/api/v2/auth/status");
      if (!a.authenticated) clearPersonal();
      setPerson(a.authenticated ? (a.user_id ?? null) : null);  // per-person browser storage (personal.ts)
      if (a.instance) {
        setLocalZone(a.instance.utc_offset_minutes); setConnectorUrl(a.instance.connector_url); setVoiceLang(a.instance.voice_lang);
        setOrchestrator(a.instance.orchestrator_name, a.instance.orchestrator_tag);
      }
      setAuth(a);
    }
    catch { setAuth((a) => a ?? { authenticated: false, has_owner: true, device_id: null }); }
  }, []);

  const loadIntegrations = useCallback(async () => {
    try {
      setIntegrations((await api.get<{ data: Integration[] }>("/api/v2/integrations")).data);
      setUnread((await api.get<{ unread: number }>("/api/v2/notifications")).unread);
      api.get<{ count: number }>("/api/v2/decisions/count").then((r) => setDecisions(r.count)).catch(() => { /* keeps the last count */ });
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
      if (t === "orchestrator" && (p("thread") || p("card") || p("task") || p("memory") || params.get("panel") === "reminders")) {
        setOrchLink({ thread: p("thread"), card: p("card"), task: p("task"), memory: p("memory"),
          reminders: params.get("panel") === "reminders" || undefined, n: Date.now() });
      }
      if (t === "agents" && p("session")) { setFocus(p("session")!); next = "sessions"; }
      // #agents?item=<task>&n=<n>: the board opens that item's stages (catch me up, Overview, the orchestrator's note).
      if (t === "agents" && p("item")) {
        const n = Number(params.get("n"));
        setBoardFocus({ task: p("item")!, n: Number.isInteger(n) && n >= 1 && n <= 20 ? n : null, at: Date.now() });
      }
      const sec = (params.get("section") || undefined) as SettingsSection | undefined;
      if (t === "settings" && sec && SECTIONS.includes(sec)) setSection(sec);
      if ([...params.keys()].length || next !== t) history.replaceState(null, "", `${location.pathname}${location.search}#${next}`);
      setTab(next);
    };
    onHash();
    const net = () => setOnline(navigator.onLine);
    addEventListener("hashchange", onHash);
    addEventListener("online", net);
    addEventListener("offline", net);
    return () => { removeEventListener("hashchange", onHash); removeEventListener("online", net); removeEventListener("offline", net); };
  }, [refreshAuth]);

  useEffect(() => {
    if (!auth?.authenticated) return;
    loadIntegrations();
    const t = setInterval(loadIntegrations, 30000);
    return () => clearInterval(t);
  }, [auth?.authenticated, loadIntegrations]);

  const go = (t: Tab, force = false) => {
    if (!force && t !== tab && hasUnsaved()) { setLeaving({ tab: t }); return; }
    location.hash = t; setTab(t);
  };
  const clearOpenDoc = useCallback(() => setOpenDoc(null), []);
  const clearOpenChat = useCallback(() => setOpenChat(null), []);
  const clearOpenMail = useCallback(() => setOpenMail(null), []);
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

  return (
    <div className="shell">
      <nav className="nav" aria-label="Main">
        <div className="brand"><img className="brand-logo" src="/icons/icon-192.png" alt="Pond" width={72} height={72} /></div>
        {TABS.map((t) => (
          <button key={t.id} className={`nav-item${tab === t.id ? " active" : ""}${t.wideOnly ? " nav-wide-only" : ""}${t.id === "settings" && (tab === "documents" || tab === "chat" || tab === "decisions" || tab === "mail") ? " active-narrow" : ""}`} aria-current={tab === t.id}
            onClick={() => go(t.id)}>
            <span className="nav-icon" aria-hidden>{t.icon}{t.id === "inbox" && unread > 0 && <b className="badge">{unread > 99 ? "99+" : unread}</b>}
              {t.id === "decisions" && decisions > 0 && <b className="badge">{decisions > 99 ? "99+" : decisions}</b>}
              {t.id === "settings" && decisions > 0 && <b className="badge more-badge" aria-label={`${decisions} decisions waiting`}>{decisions > 99 ? "99+" : decisions}</b>}</span><span className="nav-label">{t.label}</span><span className="nav-short">{t.short ?? t.label}</span>
          </button>
        ))}
      </nav>
      <main className="content">
        {invite && (
          <div className="banner" role="status">You opened an invite link while signed in as {auth.display_name ?? "an owner"}.
            Invites are for the new person: open the link on their own phone or computer.{" "}
            <button className="link" onClick={() => setInvite(null)}>Dismiss</button></div>
        )}
        {!online && (
          <div className="banner" role="status">Disconnected. Showing the last data from {observedAt ? localTime(observedAt) : "earlier"}.
            Changes are blocked until you're back online.</div>
        )}
        {tab === "mission" && <MissionControl integrations={integrations} reload={loadIntegrations} openBoard={openBoard} />}
        {tab === "agents" && <Agents integrations={integrations} reload={loadIntegrations} focus={boardFocus} clearFocus={clearBoardFocus}
          openSession={openSession} openThread={openThread}
          openSessions={(p) => { setScope({ integrationId: p.integration_id, profileKey: p.profile_key }); go("sessions"); }} />}
        {tab === "sessions" && <Sessions integrations={integrations} scope={scope} setScope={setScope}
          focus={focus} clearFocus={() => setFocus(null)}
          askAbout={(s) => { setAskFocus(s); go("orchestrator"); }} />}
        {tab === "decisions" && <Decisions integrations={integrations} onCount={setDecisions} openOrch={openOrchFrom}
          openSession={openSession} openBoard={openBoard} />}
        {tab === "mail" && <Mail openOrch={openOrchFrom} focusThread={openMail} clearFocus={clearOpenMail}
          openVips={() => { setSection("email"); go("settings"); }} openMore={() => go("settings")} />}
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
        {tab === "inbox" && <Inbox onRead={loadIntegrations}
          onOpen={(link) => {
            if (link.mail_thread && isThreadKey(link.mail_thread)) { setOpenMail(link.mail_thread); go("mail"); }
            else if (link.card_id || link.thread_id) { setOrchLink({ card: link.card_id, thread: link.thread_id, n: Date.now() }); go("orchestrator"); }
            else if (link.task_id) go("tasks");
            else if (link.session_id) { setFocus(link.session_id); go("sessions"); }
          }} />}
        {tab === "documents" && <Documents openDoc={openDoc} clearOpenDoc={clearOpenDoc} />}
        {tab === "chat" && <Chat openId={openChat} clearOpen={clearOpenChat} ownerName={auth.display_name} integrations={integrations}
          openSettings={() => { location.hash = "settings?section=chat"; }} />}
        {tab === "settings" && <Settings onSignedOut={refreshAuth} onRenamed={refreshAuth} section={section} setSection={setSection}
          openDocuments={() => go("documents")} openChat={() => go("chat")} openDecisions={() => go("decisions")} decisions={decisions}
          openMail={() => go("mail")} integrations={integrations}
          openCard={(id) => { setOrchLink({ card: id, n: Date.now() }); go("orchestrator"); }} />}
      </main>
      {leaving && (
        <ConfirmDialog title="Discard your changes?" body="Your edits to this document are not saved yet. Leaving now drops them."
          confirm="Discard changes" cancel="Keep editing" danger onClose={() => setLeaving(null)}
          onConfirm={() => {
            const l = leaving;
            setLeaving(null);
            setLeaveGuard(null);
            if (l.tab) go(l.tab, true);
            else if (l.hash !== undefined) location.hash = l.hash;  // fires hashchange again, now with nothing unsaved
          }} />
      )}
    </div>
  );
}
