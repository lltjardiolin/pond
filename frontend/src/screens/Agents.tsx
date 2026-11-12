// The "What's happening" board (release 3.1, spec 15.2; Figma 63:7757, 64:8051): one card per main agent with its
// three separate indicators (Online / Can send / Authorized, each with its reasons on tap), then Working on, Today's
// plan, Stuck, Last update and Done this week. Built by the server from the tracker, no model; refreshed every 15 s.
// "Reports done" stays until the owner taps Confirm done; no model can confirm anything.
import { useCallback, useEffect, useMemo, useState } from "react";
import { api, errorText, mainProfiles, type Board, type BoardAgent, type Integration, type Profile } from "../api";
import {
  dayTime, doneWeekLine, findItem, planHeading, reportsDone, type BoardItemRef,
} from "../board";
import { localDate } from "../localtime";
import { Empty, TrustChip } from "../components";
import { Icon } from "../icons";
import { boardActions, type ItemActions } from "../boardActions";
import { IndicatorRow, ItemCard, ItemSheet } from "./BoardParts";

const POLL_MS = 15_000;

export interface BoardFocus { task: string; n: number | null; at: number }

function AgentCard({ a, now, actions, openItem, openSessions, checkNow }: {
  a: BoardAgent; now: number; actions: ItemActions; openItem: (r: BoardItemRef) => void;
  openSessions: (() => void) | null; checkNow: () => Promise<void>;
}) {
  const [weekOpen, setWeekOpen] = useState(false);
  const working = a.working_on ?? [];
  const stuck = a.stuck ?? [];
  const plan = a.plan_today ?? null;
  const last = a.last_update;
  const week = a.done_week ?? [];
  const ref = (x: Omit<BoardItemRef, "agent">): BoardItemRef => ({ agent: a, ...x });
  const stuckSec = (
      <section className="b-sec">
        <p className={`b-sec-head${stuck.length ? " warn" : ""}`}>Stuck <b>{stuck.length}</b></p>
        {stuck.length === 0 ? <p className="small muted b-none">Nothing stuck.</p>
          : stuck.map((s) => <ItemCard key={s.task_id} now={now} actions={actions} onOpen={openItem}
            r={ref({ task_id: s.task_id, n: null, title: s.title, label: s.label, stages: s.stages, stuck: s })} />)}
      </section>
  );
  return (
    <article className="b-agent" aria-label={a.name}>
      <header className="b-agent-head">
        <span className="avatar" aria-hidden>{a.name.slice(0, 1)}</span>
        <div className="grow">
          <h2>{a.name}</h2>
          <p className="small muted">{a.company}{a.runtime_kind ? ` · ${a.runtime_kind === "openclaw" ? "OpenClaw" : a.runtime_kind === "hermes" ? "Hermes" : a.runtime_kind}` : ""}</p>
        </div>
        {openSessions && <button type="button" className="link strong b-sessions" onClick={openSessions}>Sessions ›</button>}
      </header>
      <IndicatorRow agent={a} now={now} onCheckNow={checkNow} />

      {working.length > 0 && <section className="b-sec">
        <p className="b-sec-head">Working on <b>{working.length}</b></p>
        {working.map((i) => <ItemCard key={i.task_id} now={now} actions={actions} onOpen={openItem}
          r={ref({ task_id: i.task_id, n: null, title: i.title, label: i.label, stages: i.stages, inst: i })} />)}
      </section>}

      {/* Stuck comes first when something is stuck (Figma 63:7757, Juno); "Nothing stuck" sits after the plan. */}
      {stuck.length > 0 && stuckSec}
      {plan && <section className="b-sec">
        <p className="b-sec-head">Today's plan <span>{planHeading(plan)}</span></p>
        {plan.items.map((it) => <ItemCard key={it.n} now={now} actions={actions} onOpen={openItem}
          r={ref({ task_id: plan.task_id, n: it.n, title: it.text, label: it.label, stages: it.stages, plan, item: it })} />)}
      </section>}

      {(a.plans_open ?? []).map((op) => <section key={op.task_id} className="b-sec">
        <p className="b-sec-head">{op.date ? `Plan for ${localDate(op.date)}` : "Earlier plan"}
          <span>{op.reported_done} waiting for Confirm</span></p>
        {op.items.filter(reportsDone).map((it) => <ItemCard key={it.n} now={now} actions={actions} onOpen={openItem}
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
    </article>
  );
}

export default function Agents({ integrations, openSessions, openSession, openThread, focus, clearFocus, reload }: {
  integrations: Integration[]; openSessions: (p: Profile) => void; openSession: (id: string) => void;
  openThread: (id: string) => void; focus: BoardFocus | null; clearFocus: () => void; reload: () => void;
}) {
  const [board, setBoard] = useState<Board | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [open, setOpen] = useState<{ task: string; n: number | null } | null>(null);
  const [gone, setGone] = useState(false);

  const load = useCallback(async () => {
    try {
      setBoard(await api.get<Board>("/api/v2/board"));
      setNow(Date.now());
      setError(null);
    } catch (e) { setError(errorText(e, "Couldn't load the board.")); }
  }, []);
  useEffect(() => {
    load();
    const t = window.setInterval(() => { if (!document.hidden) load(); }, POLL_MS);
    return () => window.clearInterval(t);
  }, [load]);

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

  return (
    <section className="board">
      <header className="page-head board-head">
        <div className="grow">
          <h1>Agents</h1>
          <p className="muted small">What each agent is on, what is stuck, and when it last moved<span className="wide-only-inline">.
            Built from the tracker, no model.</span>{board && <span className="narrow-only-inline"> · {dayTime(board.now, now)}</span>}</p>
          <p className="board-legend wide-only-flex small muted">Labels: <TrustChip label="VERIFIED" /><TrustChip label="OWNER-CONFIRMED" />
            <TrustChip label="AGENT-REPORTED" /><TrustChip label="UNKNOWN" />
            <span>“Reports done” stays until you tap Confirm done.</span></p>
        </div>
        {board && <p className="small muted wide-only-inline board-updated">Updated {dayTime(board.now, now)} · every 15 s</p>}
      </header>
      {error && <p className="note note-error" role="alert">{error}</p>}
      {gone && <p className="note small" role="status">That item is no longer on the board: it was confirmed or is older than a week.{" "}
        <button type="button" className="link" onClick={() => setGone(false)}>Dismiss</button></p>}
      {board && board.agents.length === 0 && <Empty>No main agent is connected yet.</Empty>}
      <div className="b-grid">
        {board?.agents.map((a) => {
          const p = profileOf(a);
          return <AgentCard key={`${a.integration_id}:${a.profile_key}`} a={a} now={now} actions={actions}
            openItem={(r) => setOpen({ task: r.task_id, n: r.n })} checkNow={checkNow(a)}
            openSessions={p ? () => openSessions(p) : null} />;
        })}
      </div>
      {current && <ItemSheet r={current} now={now} actions={actions} onClose={() => setOpen(null)} />}
    </section>
  );
}
