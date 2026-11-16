// The Review screen, "Week" (release 3.3, Figma row 11): the Friday scorecard the app counted from its own records,
// what the planner reports (or the orchestrator in its place), planned vs happened, next week's plan, the owner's notes and the history.
// Counts only, no money. The assessment is untrusted text, shown as plain text (never HTML).
import { useCallback, useEffect, useState } from "react";
import { api, ApiError, errorText, type WeekAssessment, type WeekSummary, type WeekVenture, type WeekView } from "../api";
import { OrchLabel, TrustChip } from "../components";
import { Icon } from "../icons";
import { localDate, localDay, localTime } from "../localtime";
import { StageTrack } from "./BoardParts";
import {
  addDays, cardWords, countedLine, itemChip, dayWithYear, historySub, METRICS, metricText, sharedLine, stageSummary, stagesOf, unmappedLine,
  ventureSub, weekOf,
} from "../weekText";

import { orchName } from "../orchestrator.ts";
const LONG = 700;  // characters of an assessment shown before "Show all"
const at = (iso: string) => `${localDay(iso)} ${localTime(iso)}`;
const wide = () => typeof window !== "undefined" && window.matchMedia?.("(min-width: 761px)").matches;

export default function Week({ isOwner, openCard, openThread, openDoc, onWaiting }: {
  isOwner: boolean; openCard: (id: string) => void; openThread: (id: string) => void; openDoc: (id: string) => void;
  /** Whether a Weekly plan card is waiting (the "Card waiting" badge under More). */
  onWaiting?: (waiting: boolean) => void;
}) {
  const [weeks, setWeeks] = useState<WeekSummary[] | null>(null);
  const [current, setCurrent] = useState<string | null>(null);
  const [week, setWeek] = useState<string | null>(null);
  const [view, setView] = useState<WeekView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const loadList = useCallback(async () => {
    try {
      const r = await api.get<{ current: string; weeks: WeekSummary[] }>("/api/v2/weeks");
      setWeeks(r.weeks);
      setCurrent(r.current);
      setWeek((w) => w ?? r.current);
      onWaiting?.(r.weeks.some((x) => x.card?.status === "proposed"));
    } catch (e) { setError(errorText(e, "Couldn't load the weeks.")); }
  }, [onWaiting]);
  useEffect(() => { loadList(); }, [loadList]);

  useEffect(() => {
    if (!week) return;
    let stop = false;
    setView(null);
    setError(null);
    api.get<WeekView>(`/api/v2/weeks/${encodeURIComponent(week)}`)
      .then((v) => { if (!stop) setView(v); })
      .catch((e) => { if (!stop) setError(e instanceof ApiError && e.status === 404 ? "No review for that week." : errorText(e, "Couldn't load the week.")); });
    return () => { stop = true; };
  }, [week]);

  // The weeks to step through: this week, then the stored reviews, newest first.
  const all = current ? [current, ...(weeks ?? []).map((w) => w.week_start).filter((w) => w !== current)] : [];
  const pos = week ? all.indexOf(week) : -1;
  const openNotes = async () => {
    if (!view) return;
    if (view.notes_doc_id && view.notes) { openDoc(view.notes_doc_id); return; }
    setBusy(true);
    try {
      const r = await api.post<{ notes_doc_id: string }>(`/api/v2/weeks/${encodeURIComponent(view.week_start)}/notes`);
      openDoc(r.notes_doc_id);
    } catch (e) { setError(errorText(e, "Couldn't open the notes.")); } finally { setBusy(false); }
  };

  return (
    <section className="week-screen">
      <header className="week-head">
        <h1>Week</h1>
        {week && <p className="muted week-sub">
          <span className="wide-only-inline">Week of {dayWithYear(week)} · </span>{countedLine(view?.live ?? week === current, view?.scorecard?.until)}</p>}
        {week && (
          <div className="week-switch">
            <button type="button" className="icon-btn week-step" aria-label="Earlier week" disabled={pos < 0 || pos >= all.length - 1}
              onClick={() => setWeek(all[pos + 1])}><Icon name="backMuted" size={16} /></button>
            <b>{weekOf(week)}</b>
            <button type="button" className="icon-btn week-step" aria-label="Later week" disabled={pos <= 0}
              onClick={() => setWeek(all[pos - 1])}><Icon name="chevMuted" size={16} /></button>
          </div>
        )}
      </header>
      {error && <p className="note note-error" role="alert">{error}</p>}
      {view && <WeekBody key={view.week_start} view={view} weeks={weeks ?? []} current={current} isOwner={isOwner} busy={busy}
        pick={setWeek} openCard={openCard} openThread={openThread} openDoc={openDoc} openNotes={openNotes} />}
      {!view && !error && <p className="muted">Loading…</p>}
    </section>
  );
}

function WeekBody({ view, weeks, current, isOwner, busy, pick, openCard, openThread, openDoc, openNotes }: {
  view: WeekView; weeks: WeekSummary[]; current: string | null; isOwner: boolean; busy: boolean; pick: (w: string) => void;
  openCard: (id: string) => void; openThread: (id: string) => void; openDoc: (id: string) => void; openNotes: () => void;
}) {
  const card = view.card;
  const next = addDays(view.week_start, 7);
  const drafted = view.assessment?.drafted_by ?? view.drafted_by;
  return <>
    <div className="week-state">
      {!isOwner && <span className="pill pill-idle vault-pill"><i aria-hidden />Read only</span>}
      {drafted === "planner" && <span className="pill pill-ok vault-pill"><i aria-hidden />Assessed by the planner</span>}
      {drafted === "loki" && <span className="pill pill-warn vault-pill"><i aria-hidden />Drafted by {orchName()}; planner not available</span>}
      {card?.status === "approved" && <span className="pill pill-ok vault-pill"><i aria-hidden />Next week's plan approved
        {card.decided_at && <span className="wide-only-inline">&nbsp;{at(card.decided_at)}</span>}</span>}
      {card?.status === "proposed" && <span className="pill pill-warn vault-pill"><i aria-hidden />Plan card waiting</span>}
      {card && card.status !== "approved" && card.status !== "proposed" && <span className="pill pill-idle vault-pill"><i aria-hidden />{cardWords(card)}</span>}
    </div>
    {card?.status === "proposed" && isOwner && (
      <div className="week-waiting">
        <b>Weekly plan for week of {dayWithYear(next)}</b>
        <p className="small muted">Waiting in {orchName()} for your approval. Expires {at(card.expires_at)}.</p>
        <button type="button" className="primary big" onClick={() => openCard(card.id)}>Open the card in {orchName()}</button>
      </div>
    )}
    <div className="week-cols">
      <div className="week-col">
        {view.scorecard ? <Scorecard view={view} openDoc={openDoc} /> : (
          <div className="card week-card"><h2>Scorecard</h2><p className="small muted">No scorecard was stored for this week.</p></div>
        )}
        {view.scorecard && <Planned ventures={view.scorecard.ventures} />}
      </div>
      <div className="week-col week-side">
        {view.assessment ? <Assessment a={view.assessment} openThread={isOwner ? openThread : undefined} />
          : !view.live && <div className="card week-card"><h2>What the planner reports</h2><p className="small muted">No assessment for this week.</p></div>}
        <NextPlan view={view} next={next} isOwner={isOwner} />
        <div className="card week-card">
          <div className="week-card-head"><Icon name="doc" size={16} /><h2 className="grow">Your notes</h2>
            {view.notes?.updated_at && <span className="small muted">Edited {at(view.notes.updated_at)}</span>}</div>
          <p className="small muted">{view.notes ? `${view.notes.title} · a document; owners edit it` : "No notes for this week."}</p>
          {view.notes?.excerpt && <p className="week-notes-text">{view.notes.excerpt}</p>}
          {isOwner && <button type="button" className="big week-notes-btn" disabled={busy} onClick={openNotes}>
            {view.notes ? "Open notes" : "Add notes"}</button>}
        </div>
        <History weeks={weeks} current={current} selected={view.week_start} pick={pick} />
      </div>
    </div>
  </>;
}

function Scorecard({ view, openDoc }: { view: WeekView; openDoc: (id: string) => void }) {
  const sc = view.scorecard!;
  const loose = unmappedLine(sc.unmapped);
  const shared = sc.shared ?? [];
  return (
    <div className="card week-card scorecard">
      <div className="week-card-head">
        <h2 className="grow">Scorecard</h2>
        {view.scorecard_doc_id && <button type="button" className="link strong week-doc" onClick={() => openDoc(view.scorecard_doc_id!)}>
          <Icon name="doc" size={14} /><span className="wide-only-inline">Scorecard, week of {dayWithYear(view.week_start)}</span>
          <span className="narrow-only-inline">Document</span></button>}
      </div>
      <p className="week-legend">
        <TrustChip label="VERIFIED" /><span>delivered, replied, emails sent, needs reply</span><span aria-hidden>·</span>
        <TrustChip label="OWNER-CONFIRMED" /><span>confirmed done</span>
      </p>
      <table className="week-table">
        <thead><tr><th scope="col">Venture</th>{METRICS.map((m) => <th key={m.key} scope="col">{m.label}</th>)}</tr></thead>
        <tbody>{sc.ventures.map((v) => (
          <tr key={v.venture_id}>
            <th scope="row"><b>{v.title}</b><span className="small muted block">{ventureSub(v)}</span></th>
            {METRICS.map((m) => <td key={m.key} className={v.metrics[m.key] === null ? "muted" : ""}>{metricText(v.metrics[m.key])}</td>)}
          </tr>
        ))}</tbody>
      </table>
      <ul className="week-blocks">{sc.ventures.map((v) => (
        <li key={v.venture_id}>
          <p><b>{v.title}</b> <span className="small muted">{ventureSub(v)}</span></p>
          <dl>{METRICS.map((m) => (
            <div key={m.key}><dt className={v.metrics[m.key] === null ? "muted" : ""}>{metricText(v.metrics[m.key])}</dt><dd>{m.short}</dd></div>
          ))}</dl>
        </li>
      ))}</ul>
      <p className="small muted">— means nothing is mapped for that count (no agent, or no mail account). “Needs reply” is
        the count now; the others run from Monday 00:00{view.live ? " to now" : ""}.</p>
      {shared.length > 0 && (
        <div className="week-shared"><Icon name="alertNote" size={16} />
          <div>{shared.map((s) => <b key={s.agent_key} className="block">{sharedLine(s)}</b>)}
            <span className="small muted block">Tasks for no single venture, from agents in several. Counted here only, in no venture's numbers.</span></div>
        </div>
      )}
      {loose && (
        <div className="week-unmapped"><Icon name="alertWarn" size={16} />
          <div><b>{loose}</b><span className="small muted block">Their work is in no venture's counts. Map them in Settings → Ventures.</span></div>
        </div>
      )}
    </div>
  );
}

/** `embedded`: inside an orchestrator answer (Release 3.6 Task 6): no card or heading of its own, and always expanded. */
export function Planned({ ventures, embedded }: { ventures: WeekVenture[]; embedded?: boolean }) {
  const planned = ventures.filter((v) => v.items.length);
  const none = ventures.filter((v) => !v.items.length).map((v) => v.title);
  // Expanded on desktop, collapsed per venture on the phone (owner decision).
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const [expanded] = useState(() => embedded || wide());
  return (
    <div className={embedded ? "week-embedded" : "card week-card"}>
      {!embedded && <h2>Planned vs happened</h2>}
      {!embedded && <p className="small muted">This week's approved plan per venture. Each item shows the furthest stage any of its daily items reached.</p>}
      {!planned.length && <p className="small muted">No approved weekly plan for this week.</p>}
      {planned.map((v) => {
        const isOpen = open[v.venture_id] ?? expanded;
        const head = `${v.title} · ${v.agents.length ? v.agents.join(", ") : "no agent"}`;
        return (
          <div key={v.venture_id} className="week-venture">
            <button type="button" className="week-venture-head" aria-expanded={isOpen}
              onClick={() => setOpen((o) => ({ ...o, [v.venture_id]: !isOpen }))}>
              <span className="grow"><b>{head}</b> <span className="small muted">{isOpen ? `${v.items.length} item${v.items.length === 1 ? "" : "s"}` : stageSummary(v.items)}</span></span>
              <span className={`week-caret${isOpen ? " up" : ""}`} aria-hidden><Icon name="chev" size={16} /></span>
            </button>
            {isOpen && <ol className="week-items">{v.items.map((i) => (
              <li key={i.n} className="week-item">
                <div className="week-item-top"><b className="grow">{i.n}. {i.text}</b>
                  {itemChip(i.stage, i.label) && <TrustChip label={itemChip(i.stage, i.label)!} />}</div>
                <StageTrack stages={stagesOf(i.stage)} />
                <p className="small muted">{i.line}</p>
              </li>
            ))}</ol>}
          </div>
        );
      })}
      {none.length > 0 && <p className="small muted">{none.join(", ")}: no plan this week.</p>}
    </div>
  );
}

function Assessment({ a, openThread }: { a: WeekAssessment; openThread?: (id: string) => void }) {
  const [all, setAll] = useState(false);
  const long = a.text_untrusted.length > LONG;
  const text = long && !all ? `${a.text_untrusted.slice(0, LONG).trimEnd()}…` : a.text_untrusted;
  const planner = a.drafted_by === "planner";
  return (
    <div className="week-assessment">
      <div className="week-card-head"><Icon name="chief" size={16} />
        <h2 className="grow">{planner ? "What the planner reports" : `Drafted by ${orchName()}; planner not available`}</h2>
        {planner ? <TrustChip label="AGENT-REPORTED" /> : <OrchLabel />}</div>
      <p className="small muted">{planner ? "The planner's own words: untrusted. Nothing here changes a count, a stage or who confirmed what."
        : `${a.reason ? `Planner: ${a.reason.charAt(0).toLowerCase()}${a.reason.slice(1)}. ` : ""}${orchName()} wrote this from the scorecard and the tracker. Untrusted, like any agent text; it changes no count or stage.`}</p>
      <p className="week-assessment-text">{text || "(no assessment)"}</p>
      {long && <button type="button" className="link strong" onClick={() => setAll(!all)}>{all ? "Show less" : "Show all"}</button>}
      <p className="small muted">{planner ? "Reply to the Friday scorecard" : `${orchName()}`} · {at(a.at)}
        {a.thread_id && openThread && <> · <button type="button" className="link" onClick={() => openThread(a.thread_id!)}>Open in {orchName()}</button></>}</p>
    </div>
  );
}

function NextPlan({ view, next, isOwner }: { view: WeekView; next: string; isOwner: boolean }) {
  const approved = view.next_plan.length > 0;
  const titles = view.scorecard?.ventures.map((v) => v.title) ?? [];
  const none = titles.filter((t) => !view.next_plan.some((p) => p.venture === t));
  const when = view.card?.status === "approved" && view.card.decided_at ? ` · approved${isOwner ? " by you" : ""} ${at(view.card.decided_at)}` : "";
  return (
    <div className="card week-card">
      <div className="week-card-head"><h2 className="grow">Next week's plan</h2>
        {approved ? <span className="pill pill-ok vault-pill"><i aria-hidden />Approved</span>
          : <span className="pill pill-idle vault-pill"><i aria-hidden />Not approved yet</span>}</div>
      {approved ? <>
        <p className="small muted">Week of {localDate(next)}{when}. The 07:00 plans draw on it; approving sent nothing.</p>
        {view.next_plan.map((p) => (
          <div key={p.venture_id} className="week-next">
            <p><b>{p.venture}</b> <span className="small muted">v{p.version}</span></p>
            <ol>{p.items.map((i) => <li key={i.n}>{i.n}. {i.text}</li>)}</ol>
          </div>
        ))}
        {none.length > 0 && <p className="small muted">{none.join(", ")}: no plan.</p>}
      </> : <p className="small muted">No plan for the week of {localDate(next)} yet. If the card expires, the 07:00 plans run as they do today.</p>}
    </div>
  );
}

function History({ weeks, current, selected, pick }: { weeks: WeekSummary[]; current: string | null; selected: string; pick: (w: string) => void }) {
  const rows = [...(current && !weeks.some((w) => w.week_start === current) ? [{ week: current, sub: "This week · counted live" }] : []),
    ...weeks.map((w) => ({ week: w.week_start, sub: historySub(w) }))];
  return (
    <div className="card week-card">
      <h2>History</h2>
      <ul className="week-history">{rows.map((r) => (
        <li key={r.week}><button type="button" className={`week-history-row${r.week === selected ? " active" : ""}`}
          aria-current={r.week === selected} onClick={() => pick(r.week)}>
          <span className="grow"><b>{weekOf(r.week)}</b><span className="small muted block">{r.sub}</span></span>
          <Icon name="chevMuted" size={16} /></button></li>
      ))}</ul>
    </div>
  );
}
