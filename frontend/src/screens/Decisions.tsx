// Decisions (spec 14.2): every open card in one list (approvals, Send cards, playbooks, the morning plan), oldest
// first, with age. Snoozed cards leave the list until their time; cards snoozed past their 24 hours come back as
// "Expired: ask again". On desktop it is in the sidebar after Chat; on a phone under More, with a count badge.
import { useCallback, useEffect, useRef, useState } from "react";
import { agentOf, api, errorText, type Board, type Decisions as DecisionsData, type Integration, type Proposal } from "../api";
import {
  cantSendLong, cantSendShort, dayTime, findItem, nudgedWords, reportedDoneItems, spanWords, stuckItems, type BoardItemRef,
} from "../board";
import { askAgainText, cardSummary, kindOf, KIND_LABEL } from "../cardText";
import { Empty, TrustChip } from "../components";
import { Icon } from "../icons";
import { ageOf, localClock, localDayWord, untilLabel } from "../localtime";
import ProposalCard from "../ProposalCard";
import { boardActions, type ItemActions } from "../boardActions";
import { ItemCard, ItemStages } from "./BoardParts";
import { orchName } from "../orchestrator.ts";

/** Where a decision sends the owner in the orchestrator: the card's conversation, with a question to ask, a draft to type, or a card to
 * clear once the question is asked. */
export interface DecisionLink { thread?: string; card?: string; task?: string; ask?: string; draft?: string; clear?: string }

const isWide = () => typeof window !== "undefined" && window.matchMedia("(min-width: 901px)").matches;
const left = (p: Proposal) => p.expires_in_s ?? Math.max(0, (new Date(p.expires_at).getTime() - Date.now()) / 1000);
const ageS = (p: Proposal) => p.age_s ?? Math.max(0, (Date.now() - new Date(p.created_at).getTime()) / 1000);

function Row({ p, integrations, active, onOpen }: { p: Proposal; integrations: Integration[]; active: boolean; onOpen: () => void }) {
  const s = cardSummary(p, integrations);
  const urgent = left(p) < 4 * 3600;
  // Release 3.1: a card whose agent cannot be sent to right now says so (send_state, the same as the board's chip).
  const cant = cantSendShort(agentOf(p, integrations).agent, p.can_send);
  return (
    <li>
      <button className={`dec-row${active ? " active" : ""}${urgent && !p.snoozed ? " urgent" : ""}`} onClick={onOpen} aria-current={active}>
        <span className="grow dec-main">
          <span className="eyebrow">{s.eyebrow}</span>
          <span className="dec-title">{s.title}</span>
          <span className={`small ${cant && !p.snoozed ? "warn" : "muted"}`}>{p.snoozed && p.snoozed_until ? `Snoozed until ${untilLabel(p.snoozed_until, Date.now())}` : cant ?? s.sub}</span>
        </span>
        <span className={`dec-age${urgent ? " warn" : ""}`}>{ageOf(ageS(p))}</span>
        <Icon name="chevRight" size={16} />
      </button>
    </li>
  );
}

/** A board item in the list: stuck, or an agent's "reports done" waiting for the owner's Confirm done (Figma 67:8940). */
function BoardRow({ r, now, active, onOpen }: { r: BoardItemRef; now: number; active: boolean; onOpen: () => void }) {
  const stuck = r.stuck;
  const at = stuck?.since ?? r.item?.at ?? r.inst?.replied_at ?? null;
  const ageS = at ? (now - Date.parse(at)) / 1000 : 0;
  return (
    <li>
      <button className={`dec-row${active ? " active" : ""}`} onClick={onOpen} aria-current={active}>
        <span className="grow dec-main">
          <span className="eyebrow">{stuck ? "Stuck" : "Reports done"} · {r.agent.name} · {r.agent.company}</span>
          <span className="dec-title">{r.title}</span>
          <span className="small muted">{stuck ? `Stuck ${spanWords(stuck.since, now)} · ${nudgedWords(stuck.nudges)}`
            : `${r.agent.name} reports done · only you can confirm`}</span>
        </span>
        {at && <span className={`dec-age${stuck ? " warn" : ""}`}>{ageOf(ageS)}</span>}
        <Icon name="chevRight" size={16} />
      </button>
    </li>
  );
}

/** The right-hand pane for a stuck item (Figma 67:9026): the item, what the app recorded, and what else waits for that agent. */
function StuckDetail({ r, now, actions, cards, integrations, change }: {
  r: BoardItemRef; now: number; actions: ItemActions; cards: Proposal[]; integrations: Integration[]; change: (p: Proposal) => void;
}) {
  const s = r.stuck!;
  const a = r.agent;
  const last = a.last_update;
  const also = cards.filter((p) => p.integration_id === a.integration_id && p.profile_key === a.profile_key);
  return (
    <div className="stuck-detail">
      <div className="dec-detail-head">
        <p className="dec-detail-title">Stuck · {a.name} · {a.company}</p>
        <p className="small warn">Stuck {spanWords(s.since, now)} · {nudgedWords(s.nudges)} · reason recorded by the {s.by === "owner" ? "app when you marked it" : "sweep"}</p>
      </div>
      <ItemCard r={r} now={now} actions={actions} onOpen={() => {}} company />
      <ul className="evidence">
        {s.delivered && s.sent_at && <li><TrustChip label="VERIFIED" /><span>Delivered to {a.name} {dayTime(s.sent_at, now)} (app record).</span></li>}
        {s.delivered === false && <li><TrustChip label="VERIFIED" /><span>Never delivered to {a.name} (app record).</span></li>}
        {/* The agent's own words: plain text. */}
        {last?.at && last.excerpt_untrusted && <li><TrustChip label="AGENT-REPORTED" /><span>Last reply {dayTime(last.at, now)}: “{last.excerpt_untrusted}”</span></li>}
        {s.nudges > 0 && <li><TrustChip label="VERIFIED" /><span>Status check sent {nudgedWords(s.nudges).replace("nudged ", "")}.{last?.waiting_since ? ` No reply since ${dayTime(last.waiting_since, now)}.` : ""}</span></li>}
      </ul>
      {also.length > 0 && <>
        <p className="move-label">Also waiting for {a.name}</p>
        {also.map((p) => <ProposalCard key={p.id} p={p} integrations={integrations} onChange={change}
          note={cantSendLong(a.name, p.can_send) && <p className="note note-warn small cant-note"><Icon name="alert" size={14} />{cantSendLong(a.name, p.can_send)}</p>} />)}
      </>}
    </div>
  );
}

export default function Decisions({ integrations, onCount, openOrch, openSession, openBoard }: {
  integrations: Integration[]; onCount: (n: number) => void; openOrch: (link: DecisionLink) => void;
  openSession?: (id: string) => void; openBoard?: (link?: string | null) => void;
}) {
  const [board, setBoard] = useState<Board | null>(null);
  const [pick, setPick] = useState<{ task: string; n: number | null } | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [notice, setNotice] = useState<string | null>(null);
  const [data, setData] = useState<DecisionsData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sel, setSel] = useState<Proposal | null>(null);
  const selRef = useRef<Proposal | null>(null);
  useEffect(() => { selRef.current = sel; });
  const [showSnoozed, setShowSnoozed] = useState(false);

  const loadBoard = useCallback(() => {
    api.get<Board>("/api/v2/board").then((b) => { setBoard(b); setNow(Date.now()); }).catch(() => { /* cards still show */ });
  }, []);
  const load = useCallback(async () => {
    loadBoard();
    try {
      const r = await api.get<DecisionsData>("/api/v2/decisions");
      setData(r);
      onCount(r.count);
      // The card on the right follows the server: decided or expired elsewhere, it stops offering Approve.
      const cur = selRef.current;
      if (cur) {
        const now = [...r.data, ...(r.snoozed ?? []), ...r.ask_again].find((c) => c.id === cur.id);
        if (now) setSel(now);
        else if (cur.status === "proposed") {
          // Gone from the lists: decided elsewhere (another device) or expired. Show what it is now.
          api.get<Proposal>(`/api/v2/proposals/${encodeURIComponent(cur.id)}`)
            .then((c) => setSel((s) => (s?.id === c.id ? { ...s, ...c } : s)))
            .catch(() => setSel((s) => (s?.id === cur.id ? { ...s, status: "expired", nonce: null } : s)));
        }
      }
      setError(null);
      return r;
    } catch (e) {
      setError(errorText(e, "Couldn't load your decisions."));
      return null;
    }
  }, [onCount, loadBoard]);

  useEffect(() => {
    load().then((r) => { if (r && isWide()) setSel((s) => s ?? r.data[0] ?? r.ask_again[0] ?? null); });
    const t = window.setInterval(() => { if (!document.hidden) load(); }, 30000);
    return () => window.clearInterval(t);
  }, [load]);

  const snoozed = data?.snoozed ?? [];
  const change = (p: Proposal) => { setSel(p); load(); };
  const open = (p: Proposal) => { setPick(null); setSel(p); };
  const openItem = (r: BoardItemRef) => { setSel(null); setPick({ task: r.task_id, n: r.n }); };
  const stuck = stuckItems(board, now);
  const reported = reportedDoneItems(board, now);
  const picked = pick ? findItem(board, pick.task, pick.n) : null;
  // Board taps also reload the cards, so the server's count (the badge) moves with the list; the last result stays
  // visible above the list after its item leaves (review M-7).
  const base = boardActions(() => { load(); }, (r) => {
    const s = r.inst?.session_id ?? r.stuck?.session_id ?? r.plan?.session_id;
    const th = r.inst?.thread_id ?? r.stuck?.thread_id ?? r.plan?.thread_id;
    if (s && openSession) openSession(s); else if (th) openOrch({ thread: th });
  });
  const actions: ItemActions = { ...base,
    confirm: async (r, done) => { const t = await base.confirm(r, done); setNotice(`${r.title}: ${t}`); return t; } };
  // One server count (catchup.decision_count): cards + unsnoozed stuck + unsnoozed "reports done" (review I-1).
  const total = data?.count ?? 0;
  // Stuck first; cards and "reports done" rows merged oldest first (review M-5).
  const atOf = (r: BoardItemRef) => r.item?.at ?? r.inst?.replied_at ?? r.inst?.created_at ?? null;
  const merged = [...(data?.data ?? []).map((p) => ({ at: p.created_at, p, r: null as BoardItemRef | null })),
    ...reported.map((r) => ({ at: atOf(r) ?? "", p: null as Proposal | null, r }))]
    .sort((x, y) => (Date.parse(x.at) || Infinity) - (Date.parse(y.at) || Infinity));
  const go = (link: DecisionLink) => openOrch(link);
  const whens = [...new Set(snoozed.filter((p) => p.snoozed_until).map((p) => untilLabel(p.snoozed_until!, Date.now())))];

  const boardDetail = picked && (
    <div className="dec-detail">
      <button className="link back dec-back" onClick={() => setPick(null)}>← Decisions</button>
      {picked.stuck
        ? <StuckDetail r={picked} now={now} actions={actions} cards={data?.data ?? []} integrations={integrations} change={change} />
        : <ItemStages r={picked} now={now} actions={actions} />}
      {openBoard && <button className="link strong dec-open" onClick={() => openBoard(`#agents?item=${picked.task_id}${picked.n ? `&n=${picked.n}` : ""}`)}>
        Open on the board</button>}
    </div>
  );

  const detail = sel && (
    <div className="dec-detail">
      <button className="link back dec-back" onClick={() => setSel(null)}>← Decisions</button>
      <div className="dec-detail-head">
        <p className="dec-detail-title">{KIND_LABEL[kindOf(sel)] ?? "Card"} · made {localDayWord(sel.created_at, Date.now())}, {localClock(sel.created_at)}</p>
        {sel.status === "proposed" && <p className="small warn">{ageOf(ageS(sel))} old · expires in {ageOf(left(sel))}</p>}
      </div>
      {/* keyed by the card: switching cards resets every card-local state (plan edits, confirm arm, errors) */}
      <ProposalCard key={sel.id} p={sel} integrations={integrations} onChange={change}
        note={sel.status === "proposed" && cantSendLong(agentOf(sel, integrations).agent, sel.can_send)
          ? <p className="note note-warn small cant-note"><Icon name="alert" size={14} />{cantSendLong(agentOf(sel, integrations).agent, sel.can_send)}</p> : undefined}
        onTrack={(task) => go({ task })}
        onAskAgain={(p) => go({ thread: p.thread_id ?? undefined, ask: askAgainText(p), clear: p.id })}
        onEdit={(text, p) => go({ thread: p.thread_id ?? undefined, draft: text })} />
      {sel.thread_id && <button className="link strong dec-open" onClick={() => go({ thread: sel.thread_id!, card: sel.id })}>
        Open in {orchName()}</button>}
    </div>
  );

  return (
    <section className="decisions">
      <header className="dec-head">
        <div className="grow">
          <h1>Decisions</h1>
          <p className="muted small"><span className="narrow-only-inline">{data ? `${total} open · oldest first` : "Loading…"}</span>
            <span className="wide-only">Every card waiting for you, oldest first. Snoozed cards stay hidden until their time.</span></p>
        </div>
        {snoozed.length > 0 && <button className="dec-snoozed-btn wide-only-flex" aria-pressed={showSnoozed}
          onClick={() => setShowSnoozed((v) => !v)}>{showSnoozed ? "Hide snoozed" : `Show snoozed (${snoozed.length})`}</button>}
      </header>
      {error && <p className="note note-error" role="alert">{error}</p>}
      <div className={`split dec-split${sel || picked ? " has-detail" : ""}`}>
        <div className="split-list dec-list">
          <div className="dec-list-head wide-only-flex"><span className="move-label">Open · {total}</span>
            <span className="small muted">Oldest first</span></div>
          {stuck.length > 0 && <>
            {/* Phone: the stuck item in full, with Confirm done and Ask for status (Figma 67:8940); desktop: a row. */}
            <div className="narrow-only dec-stuck">
              <p className="move-label warn">Stuck {stuck.length}</p>
              {stuck.map((r) => <ItemCard key={r.task_id} r={r} now={now} actions={actions} onOpen={openItem} company />)}
            </div>
            <ul className="dec-rows wide-only">{stuck.map((r) => (
              <BoardRow key={r.task_id} r={r} now={now} active={pick?.task === r.task_id} onOpen={() => openItem(r)} />
            ))}</ul>
          </>}
          {notice && <p className="small b-done dec-notice" role="status">{notice}
            <button type="button" className="link" onClick={() => setNotice(null)}>Dismiss</button></p>}
          {data && <ul className="dec-rows">{merged.map(({ p, r }) => p
            ? <Row key={p.id} p={p} integrations={integrations} active={sel?.id === p.id} onOpen={() => open(p)} />
            : <BoardRow key={`${r!.task_id}:${r!.n ?? ""}`} r={r!} now={now} active={pick?.task === r!.task_id && pick.n === r!.n} onOpen={() => openItem(r!)} />
          )}</ul>}
          {data && !total && <Empty>Nothing waiting for you. New cards from {orchName()} show up here.</Empty>}
          {snoozed.length > 0 && (
            <p className="dec-snoozed small muted"><Icon name="alarmMuted" size={16} />
              <span className="grow">{snoozed.length} snoozed, hidden until {whens.join(" and ")}</span>
              <button className="link strong" onClick={() => setShowSnoozed((v) => !v)}>{showSnoozed ? "Hide" : "Show"}</button></p>
          )}
          {showSnoozed && <ul className="dec-rows dec-snoozed-rows">{snoozed.map((p) => (
            <Row key={p.id} p={p} integrations={integrations} active={sel?.id === p.id} onOpen={() => open(p)} />
          ))}</ul>}
          {data && data.ask_again.length > 0 && <>
            <p className="move-label dec-again-head">Snoozed past its 24 hours</p>
            <div className="dec-again">{data.ask_again.map((p) => (
              <ProposalCard key={p.id} p={p} integrations={integrations} onChange={change}
                onAskAgain={(c) => go({ thread: c.thread_id ?? undefined, ask: askAgainText(c), clear: c.id })} />
            ))}</div>
          </>}
        </div>
        <div className="split-detail dec-detail-pane">
          {boardDetail || detail || <Empty>Pick a card to see it in full.</Empty>}
        </div>
      </div>
    </section>
  );
}
