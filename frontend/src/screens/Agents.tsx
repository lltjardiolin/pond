// The "What's happening" board (release 3.1, spec 15.2; Figma 63:7757, 64:8051): one card per main agent with its
// three separate indicators (Online / Can send / Authorized, each with its reasons on tap), then Working on, Today's
// plan, Stuck, Last update and Done this week. Built by the server from the tracker, no model; refreshed every 15 s.
// "Reports done" stays until the owner taps Confirm done; no model can confirm anything.
// Release 3.9: an agent that lives in Pond has a small "Pond" badge and its status; tapping its name opens its page
// (#agents?pond=<id>). Archived ones leave the board; an owner finds them under "Archived (N)", each with Restore.
// Task 10: an owner's "New agent" opens the one-box sheet (the orchestrator drafts; Create, Change something, Edit myself).
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  api, errorText, mainProfiles, pondApi, type Board, type BoardAgent, type Integration, type PondAgent as PondRow,
  type Profile, type Proposal,
} from "../api";
import {
  dayTime, doneWeekLine, findItem, planHeading, reportsDone, type BoardItemRef,
} from "../board";
import { localDate } from "../localtime";
import { Empty, MineNote, MineToggle, NotInVentures, TrustChip } from "../components";
import { isDenied, useMyVentures } from "../mine";
import { mineLine } from "../peopleText";
import { Icon } from "../icons";
import { boardActions, type ItemActions } from "../boardActions";
import { ConnectionTest, IndicatorRow, ItemCard, ItemSheet, RefusedBox } from "./BoardParts";
import { testRunning } from "../webhookTest";
import { emptyAgents } from "../pondText";
import { ADD_STUDIO, ADDING_STUDIO, addStudioHint } from "../studioText";
import { Overlay } from "./Channels";
import PondAgent, { StatusChip } from "./PondAgent";
import NewAgentSheet, { NewAgentEditor } from "../NewAgentSheet";

const POLL_MS = 15_000;
/** While a webhook agent's Test connection has a round out, each passed round shows within seconds. */
const TEST_POLL_MS = 5_000;

export interface BoardFocus { task: string; n: number | null; at: number }

/** The role line under an agent's name (Release 3.3: the planner is a normal agent; their card says what they add). */
const ROLE_LINE: Record<string, string> = { planner: "Writes the Friday plan" };

function AgentCard({ a, now, actions, openItem, openSessions, checkNow, isOwner, reload, openPond }: {
  a: BoardAgent; now: number; actions: ItemActions; openItem: (r: BoardItemRef) => void;
  openSessions: (() => void) | null; checkNow: () => Promise<void>; isOwner: boolean; reload: () => Promise<void>;
  /** Release 3.9: opens a Pond agent's page. */
  openPond: (id: string) => void;
}) {
  const ro = !isOwner;  // Release 3.4: a member's card is read only (no Confirm done, Ask for status, Snooze or Check now)
  const [weekOpen, setWeekOpen] = useState(false);
  const working = a.working_on ?? [];
  const stuck = a.stuck ?? [];
  const plan = a.plan_today ?? null;
  const last = a.last_update;
  const week = a.done_week ?? [];
  const ref = (x: Omit<BoardItemRef, "agent">): BoardItemRef => ({ agent: a, ...x });
  const wh = a.runtime_kind === "webhook" ? a.webhook ?? null : null;
  // The address check was refused: the Online chip says so in the design's words (its sheet keeps the details).
  const shown = wh?.refused ? { ...a, online: { ...a.online, label: "Check refused" } } : a;
  const roleLine = a.role ? ROLE_LINE[a.role] : undefined;
  const stuckSec = (
      <section className="b-sec">
        <p className={`b-sec-head${stuck.length ? " warn" : ""}`}>Stuck <b>{stuck.length}</b></p>
        {stuck.length === 0 ? <p className="small muted b-none">Nothing stuck.</p>
          : stuck.map((s) => <ItemCard key={s.task_id} now={now} actions={actions} onOpen={openItem} readOnly={ro}
            r={ref({ task_id: s.task_id, n: null, title: s.title, label: s.label, stages: s.stages, stuck: s })} />)}
      </section>
  );
  return (
    <article className="b-agent" aria-label={a.name}>
      <header className="b-agent-head">
        <span className="avatar" aria-hidden>{a.name.slice(0, 1)}</span>
        {a.pond ? <>
          <div className="grow">
            <h2><button type="button" className="link b-pond-open" onClick={() => openPond(a.pond!.agent_id)}>{a.name}</button></h2>
            <p className="small muted b-pond-line"><span className="pill pill-accent">Pond</span>
              {a.pond.status !== "active" && <StatusChip status={a.pond.status} />}</p>
          </div>
          <button type="button" className="link strong b-sessions" onClick={() => openPond(a.pond!.agent_id)}>Open ›</button>
        </> : <>
          <div className="grow">
            <h2>{a.name}</h2>
            <p className="small muted">{a.company}{a.runtime_kind ? ` · ${a.runtime_kind === "openclaw" ? "OpenClaw" : a.runtime_kind === "hermes" ? "Hermes" : a.runtime_kind}` : ""}</p>
          </div>
          {openSessions && !wh && <button type="button" className="link strong b-sessions" onClick={openSessions}>Sessions ›</button>}
        </>}
      </header>
      {roleLine && <p className="small muted b-role">{roleLine}</p>}
      <IndicatorRow agent={shown} now={now} onCheckNow={ro ? undefined : checkNow} />
      {wh?.refused && <RefusedBox refused={wh.refused} />}
      {wh && <ConnectionTest agent={a} webhook={wh} now={now} isOwner={isOwner} onStarted={reload} />}

      {working.length > 0 && <section className="b-sec">
        <p className="b-sec-head">Working on <b>{working.length}</b></p>
        {working.map((i) => <ItemCard key={i.task_id} now={now} actions={actions} onOpen={openItem} readOnly={ro}
          r={ref({ task_id: i.task_id, n: null, title: i.title, label: i.label, stages: i.stages, inst: i })} />)}
      </section>}

      {/* Stuck comes first when something is stuck (Figma 63:7757, Juno); "Nothing stuck" sits after the plan. */}
      {stuck.length > 0 && stuckSec}
      {plan && <section className="b-sec">
        <p className="b-sec-head">Today's plan <span>{planHeading(plan)}</span></p>
        {plan.items.map((it) => <ItemCard key={it.n} now={now} actions={actions} onOpen={openItem} readOnly={ro}
          r={ref({ task_id: plan.task_id, n: it.n, title: it.text, label: it.label, stages: it.stages, plan, item: it })} />)}
      </section>}

      {(a.plans_open ?? []).map((op) => <section key={op.task_id} className="b-sec">
        <p className="b-sec-head">{op.date ? `Plan for ${localDate(op.date)}` : "Earlier plan"}
          <span>{op.reported_done} waiting for Confirm</span></p>
        {op.items.filter(reportsDone).map((it) => <ItemCard key={it.n} now={now} actions={actions} onOpen={openItem} readOnly={ro}
          r={ref({ task_id: op.task_id, n: it.n, title: it.text, label: it.label, stages: it.stages, plan: op, item: it })} />)}
      </section>)}

      {stuck.length === 0 && stuckSec}
      <section className="b-sec">
        <p className="b-sec-head">Last update</p>
        {last?.at && last.excerpt_untrusted ? (
          <div className="b-last">
            <p className="b-last-head"><span className="grow small muted">{dayTime(last.at, now)} · {last.status_check ? "reply to the status check" : "reply"}</span>
              <TrustChip label={last.label} /></p>
            {/* The agent's own words: plain text, never parsed. */}
            <p className="b-quote">“{last.excerpt_untrusted}”</p>
            {last.waiting_since && <p className="small muted">No reply yet since {dayTime(last.waiting_since, now)}</p>}
          </div>
        ) : <p className="small muted b-none">{last?.waiting_since ? `No reply yet since ${dayTime(last.waiting_since, now)}` : "No reply yet."}</p>}
      </section>

      {week.length > 0 && <section className="b-sec">
        <p className="b-sec-head">Done this week</p>
        <button type="button" className="b-week" aria-expanded={weekOpen} onClick={() => setWeekOpen((v) => !v)}>
          <span className="grow">{doneWeekLine(week, now)}</span><Icon name={weekOpen ? "chev" : "chevRight"} size={16} />
        </button>
        {weekOpen && <ul className="b-week-list">{week.map((d) => (
          <li key={`${d.task_id}:${d.n ?? ""}`}><span className="grow">{d.title}<span className="small muted"> · {d.line ?? "done"}{d.at ? ` · ${dayTime(d.at, now)}` : ""}</span></span>
            <TrustChip label={d.label} /></li>
        ))}</ul>}
      </section>}
      {wh && <p className="small muted">No Sessions link: a webhook agent has no sessions. Its replies come back on a
        one-time link per message.</p>}
    </article>
  );
}

/** Release 3.9 (R13): the owner's archived Pond agents, each with Open and Restore. */
function ArchivedSheet({ agents, onOpen, onRestored, onClose }: {
  agents: PondRow[]; onOpen: (id: string) => void; onRestored: () => void; onClose: () => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const restore = async (a: PondRow) => {
    setBusy(a.id);
    setError(null);
    try { await pondApi.setStatus(a.id, "active"); onRestored(); }
    catch (e) { setError(errorText(e, `Couldn't bring ${a.name} back.`)); }
    finally { setBusy(null); }
  };
  return (
    <Overlay label="Archived agents" onClose={onClose} className="pond-archived">
      <h2>Archived agents</h2>
      <p className="small muted">They take no new work. Restore brings one back to the board with its history and files.</p>
      {agents.length === 0 ? <p className="small muted">Nothing archived.</p> : (
        <ul className="pond-list">
          {agents.map((a) => (
            <li key={a.id} className="pond-row">
              <div className="grow pond-row-text"><b>{a.name}</b><span className="small muted">{a.description}</span></div>
              <button type="button" className="link" onClick={() => onOpen(a.id)}>Open</button>
              <button type="button" disabled={busy !== null} onClick={() => restore(a)}>{busy === a.id ? "Restoring…" : "Restore"}</button>
            </li>
          ))}
        </ul>
      )}
      {error && <p className="note note-error small" role="alert">{error}</p>}
      <button type="button" className="sheet-close" onClick={onClose}>Close</button>
    </Overlay>
  );
}

export default function Agents({ integrations, openSessions, openSession, openThread, focus, clearFocus, reload, isOwner, outsideHosted = false,
  pondOpen = null, pondFiles = null, openPond = () => {} }: {
  integrations: Integration[]; openSessions: (p: Profile) => void; openSession: (id: string) => void;
  openThread: (id: string) => void; focus: BoardFocus | null; clearFocus: () => void; reload: () => void; isOwner: boolean;
  /** Release 3.4: the webhook agent's sign-in gets no Sessions links. */
  outsideHosted?: boolean;
  /** Release 3.9: the Pond agent whose page is open (#agents?pond=<id>), and how to open or close one. */
  pondOpen?: string | null; openPond?: (id: string | null) => void;
  /** Release 3.10 Task 12: the open page starts on its Files tab at this delivery (a file notice's link). */
  pondFiles?: { delivery: string | null; n: number } | null;
}) {
  const [board, setBoard] = useState<Board | null>(null);
  // Release 3.4: an owner's "My ventures" (mine=1 only hides agents); a member's board is their ventures only.
  const [mine, setMine] = useState(false);
  const [denied, setDenied] = useState(false);
  const { titles, total } = useMyVentures(isOwner);
  const [error, setError] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [open, setOpen] = useState<{ task: string; n: number | null } | null>(null);
  const [gone, setGone] = useState(false);
  const [archived, setArchived] = useState<PondRow[]>([]);
  // Release 3.10 Task 12: Add Studio (owners only), when the Studio is set up and no agent has it
  const [studio, setStudio] = useState<{ can_add: boolean; words: string | null } | null>(null);
  const [addingStudio, setAddingStudio] = useState(false);
  const [studioError, setStudioError] = useState<string | null>(null);
  const [showArchived, setShowArchived] = useState(false);
  // Task 10: the New agent sheet, the editor on the orchestrator's draft (Edit myself), and the agent just made (its
  // page says so)
  const [newOpen, setNewOpen] = useState(false);
  const [editing, setEditing] = useState<Proposal | null>(null);
  const [created, setCreated] = useState<{ id: string; text: string } | null>(null);
  useEffect(() => { if (!pondOpen) setCreated(null); }, [pondOpen]);  // said once, on the page the owner lands on

  const load = useCallback(async () => {
    try {
      setBoard(await api.get<Board>(`/api/v2/board${mine ? "?mine=true" : ""}`));
      setNow(Date.now());
      setError(null);
      setDenied(false);
    } catch (e) {
      if (isDenied(e)) setDenied(true);
      else setError(errorText(e, "Couldn't load the board."));
    }
  }, [mine]);
  // Release 3.9: the owner's archived Pond agents (they are not on the board).
  const loadArchived = useCallback(async () => {
    if (!isOwner) return;
    try {
      const r = await pondApi.list();
      setArchived(r.agents.filter((a) => a.status === "archived"));
      setStudio(r.studio ? { can_add: r.studio.can_add, words: r.studio.words } : null);
    }
    catch { /* the entry stays as it was */ }
  }, [isOwner]);
  useEffect(() => { if (!pondOpen) void loadArchived(); }, [loadArchived, pondOpen]);
  const testing = Boolean(board?.agents.some((a) => testRunning(a.webhook, now)));
  // While a Pond agent's page is open the board is not shown: no polling; closing the page reads it again at once.
  useEffect(() => {
    if (!pondOpen) load();
  }, [load, pondOpen]);
  useEffect(() => {
    if (pondOpen) return;
    const t = window.setInterval(() => { if (!document.hidden) load(); }, testing ? TEST_POLL_MS : POLL_MS);
    return () => window.clearInterval(t);
  }, [load, testing, pondOpen]);

  // A deep link (#agents?item=<task>&n=<n>, from catch me up or a push) opens that item's stages once the board is in.
  useEffect(() => {
    if (!focus || !board) return;
    if (findItem(board, focus.task, focus.n)) { setOpen({ task: focus.task, n: focus.n }); setGone(false); }
    else setGone(true);  // a push or catch-up link to an item that has left the board (review M-11)
    clearFocus();
  }, [focus, board, clearFocus]);

  const actions = useMemo(() => boardActions(load, (r) => {
    const s = r.inst?.session_id ?? r.stuck?.session_id ?? r.plan?.session_id;
    const th = r.inst?.thread_id ?? r.stuck?.thread_id ?? r.plan?.thread_id;
    if (s) openSession(s); else if (th) openThread(th);
  }), [load, openSession, openThread]);

  const profileOf = (a: BoardAgent): Profile | null => {
    if (a.pond) return null;  // a Pond agent has no native sessions: its conversations are on its page
    const i = integrations.find((x) => x.id === a.integration_id);
    if (!i || (i.status_only && i.runtime_kind !== "openclaw")) return null;
    return mainProfiles(i).find((p) => p.profile_key === a.profile_key) ?? null;
  };
  const checkNow = (a: BoardAgent) => async () => {
    await api.post(`/api/v2/integrations/${encodeURIComponent(a.integration_id)}/probe`);
    reload();
    await load();
  };
  const current = open && board ? findItem(board, open.task, open.n) : null;

  const madeOne = (id: string, name: string) => {
    setNewOpen(false);
    setEditing(null);
    setCreated({ id, text: `Created ${name || "the agent"} as version 1.` });
    reload();
    openPond(id);
  };

  const addStudio = async () => {
    setAddingStudio(true);
    setStudioError(null);
    try {
      const { agent } = await pondApi.addStudio();
      setStudio(null);
      madeOne(agent.id, agent.name);
    } catch (e) {
      setStudioError(errorText(e, "Couldn't add the Studio. Try again."));
      void loadArchived();
    } finally {
      setAddingStudio(false);
    }
  };

  if (pondOpen) return <PondAgent id={pondOpen} isOwner={isOwner} integrations={integrations} onBack={() => openPond(null)}
    tab={pondFiles ? "files" : null} focus={pondFiles?.delivery ?? null} tabKey={pondFiles?.n ?? 0}
    created={created?.id === pondOpen ? created.text : null}
    onChanged={() => { void load(); void loadArchived(); reload(); }} />;
  if (editing && isOwner) return <NewAgentEditor key={editing.id} card={editing} integrations={integrations}
    onBack={() => setEditing(null)} onCreated={(a) => madeOne(a.id, a.name)} />;

  return (
    <section className="board">
      <header className="page-head board-head">
        <div className="grow">
          <h1>Agents</h1>
          <p className="muted small">{!isOwner && `Read only · your ventures: ${titles.join(", ") || "none yet"}. `}What each agent is on, what is stuck, and when it last moved<span className="wide-only-inline">.
            Built from the tracker, no model.</span>{board && <span className="narrow-only-inline"> · {dayTime(board.now, now)}</span>}</p>
          <p className="board-legend wide-only-flex small muted">Labels: <TrustChip label="VERIFIED" /><TrustChip label="OWNER-CONFIRMED" />
            <TrustChip label="AGENT-REPORTED" /><TrustChip label="UNKNOWN" />
            <span>{isOwner ? "“Reports done” stays until you tap Confirm done." : "“Reports done” waits for an owner."}</span></p>
        </div>
        {isOwner && <button type="button" className="primary b-new-agent" onClick={() => setNewOpen(true)}>
          <Icon name="plus" size={16} />New agent</button>}
        {isOwner && archived.length > 0 && <button type="button" className="link strong b-archived" onClick={() => setShowArchived(true)}>
          Archived ({archived.length})</button>}
        {isOwner ? <MineToggle mine={mine} setMine={setMine} /> : <span className="pill pill-idle vault-pill"><i aria-hidden />Read only</span>}
        {board && <p className="small muted wide-only-inline board-updated">Updated {dayTime(board.now, now)} · every 15 s</p>}
      </header>
      {mine && <MineNote line={mineLine(titles, total)} hint={board?.mine_hint} />}
      {denied && <NotInVentures />}
      {error && <p className="note note-error" role="alert">{error}</p>}
      {gone && <p className="note small" role="status">That item is no longer on the board: it was confirmed or is older than a week.{" "}
        <button type="button" className="link" onClick={() => setGone(false)}>Dismiss</button></p>}
      {isOwner && studio?.can_add && <div className="studio-add">
        <span className="avatar" aria-hidden>S</span>
        <div className="grow"><b>{ADD_STUDIO}</b><p className="small muted">{addStudioHint()}</p></div>
        <button type="button" className="primary" disabled={addingStudio} onClick={() => void addStudio()}>
          <Icon name="plus" size={16} />{addingStudio ? ADDING_STUDIO : ADD_STUDIO}</button>
        {studioError && <p className="note note-error small" role="alert">{studioError}</p>}
      </div>}
      {isOwner && studio && !studio.can_add && studio.words && <p className="note small">{studio.words}</p>}
      {board && board.agents.length === 0 && <Empty>{isOwner ? emptyAgents() : "No main agent is connected yet."}</Empty>}
      <div className="b-grid">
        {board?.agents.map((a) => {
          const p = profileOf(a);
          return <AgentCard key={`${a.integration_id}:${a.profile_key}`} a={a} now={now} actions={actions}
            openItem={(r) => setOpen({ task: r.task_id, n: r.n })} checkNow={checkNow(a)}
            openSessions={p && !outsideHosted ? () => openSessions(p) : null} isOwner={isOwner} reload={load} openPond={openPond} />;
        })}
      </div>
      {showArchived && <ArchivedSheet agents={archived} onClose={() => setShowArchived(false)}
        onOpen={(id) => { setShowArchived(false); openPond(id); }}
        onRestored={() => { void loadArchived(); void load(); reload(); }} />}
      {newOpen && <NewAgentSheet onClose={() => setNewOpen(false)} onCreated={madeOne}
        onEditMyself={(c) => { setNewOpen(false); setEditing(c); window.scrollTo(0, 0); }} />}
      {current && <ItemSheet r={current} now={now} actions={actions} onClose={() => setOpen(null)} readOnly={!isOwner} />}
    </section>
  );
}
