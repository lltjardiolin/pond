import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { ANSWER_POLL_MS, backToBox, channelsGate, doneSending, elapsedLabel, failedThreadId, hasPendingWork, PENDING_POLL_MS,
  savedAs, sendingShown, spokenToBox, type SendingAsk } from "./orchPending";
import {
  api, ApiError, errorText, modelName, type Board, type Catchup, type Channel, type ChannelRef, type Citation, type Instruction, type Integration,
  type MemoryNote, type Proposal, type Reminder, type Step, type TrustLabel, type Turn,
} from "../api";
import { REPORT_SECTIONS, reportedDoneItems, reportParts, reportRows, TRUST_CHIP } from "../board";
import { askAgainText } from "../cardText";
import { CITE, citedIds, prefixLabel, recordKind } from "../citations";
import { ended, newRun, reconnectDelay, reduce, refusedAfterStop, resumeElsewhere, stoppedShows, type CurrentRun, type LiveRun,
  type RunErrorInfo } from "../orchStream.ts";
import { automationOf, localDay } from "../localtime";
import { agentReport, PLANNER_REPORT } from "../weekText";
import { useVoice } from "../voice";
import { MicButton, PendingBubble, UndoBar, VoiceHint, VoiceStatus } from "../VoiceParts";
import { readKey, writeKey } from "../personal";
import { CATCHUP_AWAY_MS, CatchUpBlock } from "./CatchUp";
import { ReminderCard, RemindersPanel } from "./Reminders";
import { ChannelList, ChannelMenu, ConvHeader, FiledLine, MoveDialog, Overlay } from "./Channels";
import { Empty, OrchLabel, TrustChip, When } from "../components";
import { age, clock, dayLabel } from "../format";
import { Icon, type IconName } from "../icons";
import { ApolloPurged, ApolloResults } from "../ApolloResults";
import OrchRating from "../OrchRating";
import { OrchLinks, OrchPanels } from "../OrchViews";
import { canRate } from "../orchFeedback.ts";
import ProposalCard from "../ProposalCard";
import { chatgptCard, engineName, fallbackBanner, headerLine, type ChatgptStatus } from "../orchEngine";
import { orchName } from "../orchestrator.ts";

interface Preset { kind: string; label: string; needs_key: boolean; models: string[] }
export interface Provider {
  id: string; kind: string; label: string; model: string; key_last4: string | null; is_default: boolean;
  signed_in?: boolean;  // the subscriptions only: Claude's stored token, ChatGPT's sign-in from Chat
  /** Release 3.5 Task 5: answers an orchestrator turn when the main model fails and the failed attempt changed nothing. */
  is_backup?: boolean;
}
/** Which provider the orchestrator's next turn runs on (the Claude fallback while a chosen ChatGPT is unavailable). */
interface OrchEngine { provider_id: string | null; notice: string | null }
interface Thread { id: string; title: string; updated_at: string; turns: number; topic?: string | null; channel?: ChannelRef }
type Panel = "none" | "tracker" | "models" | "memory" | "reminders";
interface Filing { channel: ChannelRef | null; topic: string | null }
type Sheet = null | { kind: "list" } | { kind: "move" } | { kind: "menu"; channel: Channel; anchor: DOMRect | null; move: boolean; fromList?: boolean };
const NO_FILING: Filing = { channel: null, topic: null };
const FILED = /^Filed in\s+/;
/** The successful filing step of a turn, if the orchestrator filed the conversation in that turn. */
const filingStep = (t: Turn) => (t.steps ?? []).find((s) => s.tool === "file_conversation" && s.ok && FILED.test(s.summary));

const SUGGESTIONS = [
  "What's waiting for my review?",
  "What did my main agents work on today?",
  "Is anything stuck, failed or uncertain?",
  "What should each main agent focus on next?",
];
const LAST_THREAD = "uacc-last-thread";

// --- trust chips -------------------------------------------------------------------------------------------

/** Plain text with **bold** spans (models often mark a company or agent name that way). */
const rich = (text: string, key: number) => text.split(/\*\*([^*\n]+)\*\*/g).map((t, k) =>
  k % 2 ? <b key={`${key}-${k}`}>{t}</b> : <Fragment key={`${key}-${k}`}>{t}</Fragment>);

/** Citations stored before trust labels existed have none: derive one from the id prefix. */
function labelOf(c: { id: string; label?: TrustLabel | null }): TrustLabel {
  if (c.label && c.label in TRUST_CHIP) return c.label;
  return prefixLabel(c.id);
}

export function Answer({ turn, open }: { turn: Pick<Turn, "answer" | "citations">; open: (c: Citation) => void }) {
  const [shown, setShown] = useState<string | null>(null);
  const byId = new Map((turn.citations ?? []).map((c) => [c.id, { ...c, label: labelOf(c) }]));
  const parts = (turn.answer ?? "").split(CITE);
  const current = shown ? byId.get(shown) : undefined;
  return (
    <>
      <div className="answer-body">
        {parts.map((part, n) => {
          if (n % 2 === 0) return <Fragment key={n}>{rich(part, n)}</Fragment>;
          const c = byId.get(part);
          return <TrustChip key={n} label={c?.label ?? "UNKNOWN"} pressed={shown === part}
            onClick={() => setShown(shown === part ? null : part)} />;
        })}
      </div>
      {shown && (
        <div className="cite-pop" role="status">
          {current ? <>
            <span><b>{current.label}</b> · {TRUST_CHIP[current.label].hint}. Record: {recordKind(current)} <code>{current.id}</code></span>
            {(current.session_id || current.task_id || current.document_id) && <button className="link" onClick={() => open(current)}>Open</button>}
          </> : <span><b>UNKNOWN</b> · <code>{shown}</code> isn't in the records {orchName()} was given, so it is unverified.</span>}
          <button className="link" onClick={() => setShown(null)}>Close</button>
        </div>
      )}
    </>
  );
}

// --- what the planner reports (release 3.3): the app's turn holding their reply to the Friday scorecard ---------------------

/** the planner's words as untrusted agent text: plain text (the wrapper's tags and escapes undone, never parsed as HTML). */
function AgentReport({ agent, text, at }: { agent: string; text: string; at: string }) {
  const [all, setAll] = useState(false);
  const long = text.length > 320;
  return (
    <div className="agent-report">
      <div className="agent-report-head">
        <span className="avatar small" aria-hidden>{agent.slice(0, 1).toUpperCase()}</span>
        <div className="grow"><b>What {agent} reports</b><span className="small muted block">{agent} · reply to the Friday scorecard · {clock(at)}</span></div>
        <TrustChip label="AGENT-REPORTED" />
      </div>
      <p className="agent-report-text">{long && !all ? `${text.slice(0, 320).trimEnd()}…` : text || "(no assessment)"}</p>
      {long && <button type="button" className="link strong" onClick={() => setAll(!all)}>{all ? "Show less" : "Show all"}</button>}
      <p className="small muted">Untrusted: {agent}'s own words. They change no count or stage.</p>
    </div>
  );
}

// --- the evening report (spec 15.3): its five sections, plus "Reported, not cited" from the post-check ----------

function ReportAnswer({ turn, open, agents }: { turn: Pick<Turn, "answer" | "citations">; open: (c: Citation) => void; agents: string[] }) {
  const parts = reportParts(turn.answer ?? "");
  if (parts.length <= 1) return <Answer turn={turn} open={open} />;
  const labelOf = (id: string) => turn.citations?.find((c) => c.id === id)?.label;
  return (
    <div className="report">
      {parts.map((p, n) => {
        const sec = REPORT_SECTIONS.find((s) => s.key === p.key);
        // The heading's label only stands when every cited line under it carries the same label (review M-3): a
        // cited agent-done line the model put under Confirmed never sits under an OWNER-CONFIRMED heading.
        const cited = citedIds(p.body).map((id) => labelOf(id) ?? "UNKNOWN");
        const headLabel = sec?.label && cited.every((l) => l === sec.label) ? sec.label : null;
        return (
          <section key={n} className={`report-sec${p.key ? ` report-${p.key}` : ""}`}>
            {p.head && <p className="report-head"><span>{p.head}</span>{p.count && <b>{p.count}</b>}
              {headLabel && <TrustChip label={headLabel} />}</p>}
            {reportRows(p.body, agents).map((row, k) => row.agent
              ? <div key={k} className="report-row"><b>{row.agent}</b><Answer turn={{ answer: row.text, citations: turn.citations }} open={open} /></div>
              : <Answer key={k} turn={{ answer: row.text, citations: turn.citations }} open={open} />)}
          </section>
        );
      })}
    </div>
  );
}

// --- what the orchestrator did without asking ----------------------------------------------------------------------------

const arg = (s: Step, k: string) => (typeof s.args?.[k] === "string" ? (s.args[k] as string) : "");
const SENDS = new Set(["message_agent", "request_from_agent"]);
// Tools whose text the hard rules check: a "blocked:" result means nothing was made or sent.
const CHECKED = new Set([...SENDS, "draft_reply", "draft_email", "send_email", "propose_playbook", "propose_morning_plan"]);
const EMAIL_WRITE = new Set(["draft_reply", "draft_email", "send_email"]);
const isBlocked = (s: Step) => CHECKED.has(s.tool) && !s.ok && s.summary.startsWith("blocked:");

// request_from_agent: the app's fixed requests (task 14), the only messages sent without a tap.
function requestLine(s: Step): string {
  const agent = arg(s, "agent") || "the agent";
  const lead = arg(s, "lead");
  switch (arg(s, "kind")) {
    case "status": return `Asked ${agent} for a status check`;
    case "today": return `Asked ${agent} what was done today`;
    case "open_items": return `Asked ${agent} for open items`;
    case "draft_followup": return `Asked ${agent} for a draft follow-up${lead ? ` to ${lead}` : ""}`;
    case "draft_lead_email": return `Asked ${agent} for a draft first email${lead ? ` to ${lead}` : ""}`;
    default: return `Asked ${agent} a fixed request`;
  }
}

function stepLine(s: Step): { icon: IconName; text: string } | null {
  if (isBlocked(s)) return null;
  if (refusedAfterStop(s)) return null;  // a call refused after Stop: no failure of the orchestrator's, never shown live either
  if (s.ok && (s.summary.startsWith("card ") || s.summary.startsWith("morning plan card "))) return null;  // shown as a card
  if (s.tool === "file_conversation" && s.ok) return null;  // shown as the "Filed in" line
  // Release 3.6 Task 6: a button or panel shows with the answer itself; a refused one is the orchestrator's own slip, kept quiet
  if (s.tool === "show_link" || s.tool === "show_panel") return null;
  if (!s.ok) return { icon: "alert", text: `Couldn't ${SENDS.has(s.tool) ? `send to ${arg(s, "agent") || "the agent"}`
    : `run ${s.tool.replace(/_/g, " ")}`}: ${s.summary.replace(/^error: /, "")}` };
  switch (s.tool) {
    case "agents_status": return { icon: "search", text: "Checked agent status" };
    case "recent_sessions": return { icon: "search", text: `Looked at ${arg(s, "agent") || "an agent"}'s recent conversations` };
    case "read_session": return { icon: "search", text: "Read a conversation" };
    case "tracker": return { icon: "search", text: "Checked the tracker" };
    case "list_channels": return { icon: "search", text: "Checked your channels" };
    case "message_agent": return { icon: "out", text: `Sent to ${arg(s, "agent")}: ${arg(s, "title")}` };
    case "request_from_agent": return { icon: "out", text: requestLine(s) };
    case "mark_instruction": return { icon: "out", text: `Marked an instruction ${arg(s, "state")}` };
    case "mark_instructions": return { icon: "out", text: s.summary.replace(/^marked/, "Marked") || "Marked instructions" };
    case "remember": return { icon: "out", text: "Suggested a note to remember" };
    case "create_reminder": return { icon: "bell", text: s.summary || "Set a reminder" };
    case "search_email": return { icon: "search", text: "Searched your email" };
    case "read_email": return { icon: "search", text: "Read an email" };
    case "draft_reply": case "draft_email": return { icon: "mail", text: "Drafted an email (nothing sent)" };
    case "read_weekly_plan": return { icon: "search", text: `Read ${arg(s, "agent") || "an agent"}'s weekly plan` };
    case "list_leads": return { icon: "search", text: "Checked the leads" };
    case "read_playbook": return { icon: "search", text: `Read ${arg(s, "agent") || "an agent"}'s playbook` };
    case "propose_morning_plan": return { icon: "search", text: "No changes to the plan today" };
    default: return { icon: "search", text: s.tool.replace(/_/g, " ") };
  }
}

/** The step running now, as a line ending in "…" (only its name is known until it finishes). */
function runningLine(name: string): { icon: IconName; text: string } {
  if (SENDS.has(name)) return { icon: "out", text: "Writing to an agent…" };
  const l = stepLine({ tool: name, ok: true, summary: "" });
  return { icon: l?.icon ?? "search", text: `${(l?.text || "Working").replace(/[:\s]+$/, "")}…` };
}

function Activity({ steps, at }: { steps: Step[]; at: string }) {
  const lines = steps.map((s) => {
    const l = stepLine(s);
    return l && s.preloaded ? { ...l, text: `${l.text} (read by the app)` } : l;
  }).filter((l): l is NonNullable<typeof l> => l !== null);
  if (!lines.length) return null;
  const allRead = steps.length > 0 && steps.every((s) => s.preloaded);
  return (
    <div className="activity">
      <p className="activity-head">{allRead ? "Read by the app for this run" : "Done without asking"}</p>
      {lines.map((l, n) => (
        <p key={n} className="activity-line"><Icon name={l.icon} size={14} /><span className="grow">{l.text}</span>
          <time dateTime={at}>{clock(at)}</time></p>
      ))}
    </div>
  );
}

function BlockedNotice({ step }: { step: Step }) {
  const codes = step.summary.replace(/^blocked:\s*/, "").split(",").map((c) => c.trim());
  const money = codes.some((c) => c === "card_number" || c === "bank_details");
  const agent = arg(step, "agent");
  const what = EMAIL_WRITE.has(step.tool) ? "The email" : step.tool === "propose_playbook" ? "The playbook"
    : step.tool === "propose_morning_plan" ? "A plan item" : `The note${agent ? ` to ${agent}` : ""}`;
  return (
    <div className="notice-blocked" role="status">
      <Icon name="ban" size={18} />
      <div>
        <p className="notice-blocked-head">Not sent: contained {money ? "card or bank details" : "personal details"}</p>
        <p className="small muted">{what} included {money ? "card or bank details" : "private personal details"}.
          Nothing left Pond. Ask again without them.</p>
      </div>
    </div>
  );
}

// --- agent replies -------------------------------------------------------------------------------------------

const STATE_LABEL: Record<string, string> = {
  queued: "queued", sent: "sent", replied: "replied", done: "done", stuck: "stuck", failed: "failed", declined: "declined",
};
const stateOf = (i: Instruction) => i.tracker_state ?? "queued";

function StatePill({ state }: { state: string }) {
  return <span className={`state-pill state-${state}`}><i aria-hidden />{STATE_LABEL[state] ?? state}</span>;
}

function AgentReply({ ins, integrations }: { ins: Instruction; integrations: Integration[] }) {
  const company = integrations.find((i) => i.id === ins.integration_id)?.display_name ?? ins.integration_id;
  return (
    <div className="agent-reply">
      <span className="avatar" aria-hidden>{ins.agent.slice(0, 1).toUpperCase()}</span>
      <div className="agent-bubble">
        <div className="agent-meta">
          <span className="row tight"><b>{ins.agent}</b><span className="tag co">{company}</span>
            <time className="muted" dateTime={ins.updated_at}>{clock(ins.updated_at)}</time></span>
          <StatePill state={stateOf(ins)} />
        </div>
        {ins.title && <p className="small muted">Re: {ins.title}</p>}
        <p className="agent-text">{ins.result_excerpt}</p>
      </div>
    </div>
  );
}

// --- cards ---------------------------------------------------------------------------------------------------

function Cards({ cards, integrations, onChange, onBatchDone, onTrack, onAskAgain, onEdit }: {
  cards: Proposal[]; integrations: Integration[]; onChange: (p: Proposal) => void; onBatchDone: () => void;
  onTrack: () => void; onAskAgain: (p: Proposal) => void; onEdit: (text: string, p: Proposal) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  if (!cards.length) return null;
  const open = cards.filter((c) => c.status === "proposed" && c.nonce);
  const batchId = open.find((c) => c.batch_id)?.batch_id;
  const batch = batchId ? open.filter((c) => c.batch_id === batchId) : [];

  async function approveAll() {
    setBusy(true);
    setNote(null);
    try {
      const r = await api.post<{ approved: string[]; skipped: { id: string; reason: string }[] }>(
        `/api/v2/proposals/batch/${encodeURIComponent(String(batchId))}/approve`, { nonces: Object.fromEntries(batch.map((c) => [c.id, c.nonce])) });
      for (const c of batch) if (r.approved.includes(c.id)) onChange({ ...c, status: "approved", nonce: null });
      if (r.skipped.length) {
        setNote(r.skipped.map((s) => `${cards.find((c) => c.id === s.id)?.title ?? "A card"}: ${s.reason}`).join(" · "));
      }
      onBatchDone();
    } catch (e) {
      setNote(errorText(e, "Couldn't approve. Nothing was sent."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="cards-block">
      {batch.length >= 2 && (
        <div className="batch-head">
          <div>
            <p className="batch-title">{batch.length} instructions need your OK</p>
            <p className="small muted">From this answer · nothing is sent until you approve</p>
          </div>
          <button className="primary big batch-all" disabled={busy} onClick={approveAll}>
            {busy ? "Sending…" : `Approve all (${batch.length})`}</button>
        </div>
      )}
      {note && <p className="note note-warn small" role="alert">{note}</p>}
      {cards.map((p) => (
        <div key={p.id} id={`card-${p.id}`} className="card-anchor">
          <ProposalCard p={p} integrations={integrations} onChange={onChange} onTrack={onTrack} onAskAgain={onAskAgain} onEdit={onEdit} />
        </div>
      ))}
    </div>
  );
}

// --- tracker -------------------------------------------------------------------------------------------------

const GROUPS: { id: string; label: string; states: string[] }[] = [
  { id: "sent", label: "Sent", states: ["queued", "sent"] },
  { id: "replied", label: "Replied", states: ["replied"] },
  { id: "stuck", label: "Stuck", states: ["stuck"] },
  { id: "done", label: "Done", states: ["done"] },
  { id: "failed", label: "Failed", states: ["failed", "declined"] },
];

function TrackerRow({ ins, company, act }: {
  ins: Instruction; company: string; act: (kind: "check" | "ask" | "retry", ins: Instruction) => void;
}) {
  const state = stateOf(ins);
  return (
    <li className={`track-row track-${state}`}>
      <div className="track-top">
        <span className="row tight"><span className="avatar small" aria-hidden>{ins.agent.slice(0, 1).toUpperCase()}</span>
          <b>{ins.agent}</b><span className="tag co">{company}</span></span>
        <span className="row tight"><StatePill state={state} /><time className="muted small" dateTime={ins.created_at}
          title={new Date(ins.created_at).toLocaleString()}>{age(ins.created_at)}</time></span>
      </div>
      <p className="track-title">{ins.title ?? "(untitled instruction)"}</p>
      {(state === "sent" || state === "queued") && (
        <p className="small muted">{state === "queued" ? "Waiting its turn: the agent is busy." : "No reply yet."} Sent {clock(ins.created_at)}.</p>
      )}
      {(state === "replied" || state === "done") && ins.result_excerpt && <p className="track-quote">“{ins.result_excerpt}”</p>}
      {state === "stuck" && <>
        <p className="card-suggested bare"><Icon name="alert" size={14} /><span>No reply after a status check</span></p>
        {ins.result_excerpt && <p className="small muted">Last heard <When iso={ins.updated_at} prefix="" />: “{ins.result_excerpt}”</p>}
        <div className="card-actions">
          <button className="grow" onClick={() => act("check", ins)}>Check again</button>
          <button className="link strong" onClick={() => act("ask", ins)}>Ask {orchName()}</button>
        </div>
      </>}
      {(state === "failed" || state === "declined") && <>
        <p className="small bad">{ins.result_excerpt ?? (state === "declined" ? "The agent declined it." : "Could not deliver.")}</p>
        <div className="card-actions"><button onClick={() => act("retry", ins)}>Retry</button></div>
      </>}
    </li>
  );
}

function TrackerView({ items, integrations, act }: {
  items: Instruction[] | null; integrations: Integration[]; act: (kind: "check" | "ask" | "retry", ins: Instruction) => void;
}) {
  const [filter, setFilter] = useState<string>("all");
  if (!items) return <p className="muted">Loading…</p>;
  const groups = GROUPS.map((g) => ({ ...g, rows: items.filter((i) => g.states.includes(stateOf(i))) }));
  const shown = groups.filter((g) => (filter === "all" ? g.rows.length > 0 : g.id === filter));
  const company = (id: string) => integrations.find((i) => i.id === id)?.display_name ?? id;
  return (
    <>
      <div className="filter-chips" role="tablist" aria-label="Filter by state">
        <button role="tab" aria-selected={filter === "all"} className={filter === "all" ? "active" : ""}
          onClick={() => setFilter("all")}>All <span className="count">{items.length}</span></button>
        {groups.map((g) => (
          <button key={g.id} role="tab" aria-selected={filter === g.id}
            className={`${filter === g.id ? "active" : ""}${g.id === "stuck" && g.rows.length ? " warn" : ""}`}
            onClick={() => setFilter(g.id)}>{g.label} <span className="count">{g.rows.length}</span></button>
        ))}
      </div>
      {!items.length && <Empty>Nothing yet. When {orchName()} sends an agent an instruction, it shows up here until it's done.</Empty>}
      <div className="track-groups">
        {shown.map((g) => (
          <section key={g.id} className={`track-group group-${g.id}`}>
            <h2 className="track-group-head"><i className={`dot-state state-${g.id}`} aria-hidden />{g.label}
              <span className="count">{g.rows.length}</span></h2>
            <ul>{g.rows.map((i) => <TrackerRow key={i.id} ins={i} company={company(i.integration_id)} act={act} />)}</ul>
            {!g.rows.length && <p className="small muted">None.</p>}
          </section>
        ))}
      </div>
      <p className="small muted">Tip: ask {orchName()} “nudge my agent about the quote” and it sends the status check for you.</p>
    </>
  );
}

function PanelSwitches({ panel, setPanel, stuck, due, open }: {
  panel: Panel; setPanel: (p: Panel) => void; stuck: number; due: number; open: number;
}) {
  // `compact`: on a phone only the icon shows (Models, Memory), so all four fit in one row.
  const item = (id: Panel, label: string, icon: IconName, extra?: React.ReactNode, compact?: boolean) => (
    <button className={`${panel === id ? "active" : ""}${compact ? " ps-compact" : ""}`} aria-pressed={panel === id}
      aria-label={compact ? label : undefined} title={compact ? label : undefined}
      onClick={() => setPanel(panel === id ? "none" : id)}><Icon name={icon} size={16} /><span className="ps-label">{label}</span>{extra}</button>
  );
  return (
    <div className="panel-switches">
      {item("tracker", "Tracker", "tracker", stuck > 0 && <span className="stuck-badge">{stuck} stuck</span>)}
      {item("reminders", "Reminders", "bell", due > 0 ? <span className="stuck-badge">{due} due</span>
        : open > 0 ? <span className="count-pill">{open}</span> : null)}
      {item("models", "Models", "models", undefined, true)}
      {item("memory", "Memory", "memory", undefined, true)}
    </div>
  );
}

function MemorySuggestion({ note, onDone }: { note: MemoryNote; onDone: (status: string) => void }) {
  const [err, setErr] = useState<string | null>(null);
  const act = async (action: "confirm" | "discard", status: string) => {
    setErr(null);
    try {
      await api.post(`/api/v2/orchestrator/memory/${encodeURIComponent(note.id)}/${encodeURIComponent(action)}`);
      onDone(status);
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) onDone("decided");  // already handled elsewhere
      else setErr(e instanceof ApiError ? String(e.detail) : "Couldn't update memory.");
    }
  };
  if (note.status !== "pending") {
    return <p className="small muted">{note.status === "active" ? "Saved to memory"
      : note.status === "decided" ? "Already handled in Memory" : "Not saved"}: “{note.content}”</p>;
  }
  return (
    <div className="memory-suggest">
      <span className="eyebrow">Remember this?</span>
      <p>{note.content}</p>
      <div className="row">
        <button className="primary" onClick={() => act("confirm", "active")}>Save to memory</button>
        <button onClick={() => act("discard", "discarded")}>Don't save</button>
      </div>
      {err && <p className="note note-error small">{err}</p>}
    </div>
  );
}

function MemoryPanel() {
  const [notes, setNotes] = useState<MemoryNote[]>([]);
  const [text, setText] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const load = async () => setNotes((await api.get<{ data: MemoryNote[] }>("/api/v2/orchestrator/memory")).data);
  useEffect(() => { load(); }, []);
  const [filter, setFilter] = useState("");
  const active = notes.filter((n) => n.status === "active");
  const pending = notes.filter((n) => n.status === "pending");
  const shown = active.filter((n) => !filter.trim() || n.content.toLowerCase().includes(filter.trim().toLowerCase()));
  const act = async (fn: () => Promise<unknown>) => {
    setErr(null);
    try { await fn(); load(); } catch (ex) { setErr(ex instanceof ApiError ? String(ex.detail) : "Couldn't update memory."); }
  };
  return (
    <div className="card">
      <h2>Memory <span className="muted small">{active.length} notes</span></h2>
      <p className="muted small">Keep as many notes as you like. With each question the orchestrator gets your pinned notes,
        then the ones that match the question, then the newest, up to about 6,000 characters. Each answer shows which
        notes it was given. It can suggest notes, but only what you save here is remembered.</p>
      {active.length > 8 && <input className="memory-filter" value={filter} onChange={(e) => setFilter(e.target.value)}
        placeholder="Search notes" />}
      <ul className="device-list">
        {shown.map((n) => (
          <li key={n.id}><span>{n.pinned && <span className="pill" title="Sent with every question">Pinned</span>} {n.content}</span>
            <span className="row">
              <button onClick={() => act(() => api.post(`/api/v2/orchestrator/memory/${encodeURIComponent(n.id)}/pin`, { pinned: !n.pinned }))}>
                {n.pinned ? "Unpin" : "Pin"}</button>
              <button className="danger" onClick={() => act(() => api.del(`/api/v2/orchestrator/memory/${encodeURIComponent(n.id)}`))}>Forget</button>
            </span></li>
        ))}
        {!active.length && <Empty>Nothing remembered yet.</Empty>}
        {active.length > 0 && !shown.length && <Empty>No note matches.</Empty>}
      </ul>
      {pending.length > 0 && <h3>Waiting for your OK</h3>}
      {pending.map((n) => <MemorySuggestion key={n.id} note={n} onDone={() => load()} />)}
      <form className="row" onSubmit={async (e) => {
        e.preventDefault();
        if (!text.trim()) return;
        setErr(null);
        try {
          await api.post("/api/v2/orchestrator/memory", { content: text.trim() });
          setText("");
          load();
        } catch (ex) {
          setErr(ex instanceof ApiError ? String(ex.detail) : "Couldn't save the note.");
        }
      }}>
        <input value={text} maxLength={500} onChange={(e) => setText(e.target.value)}
          placeholder="e.g. Agent A handles tenders; keep answers short" />
        <button className="primary" disabled={!text.trim()}>Remember</button>
      </form>
      {err && <p className="note note-error small">{err}</p>}
    </div>
  );
}

/** Change the model a connected provider runs. `free`: any model ID, the listed ones only suggested. */
function ModelPicker({ provider, models, free, reload }: {
  provider: Provider; models: string[]; free: boolean; reload: () => void;
}) {
  const [value, setValue] = useState(provider.model);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => { setValue(provider.model); }, [provider.model]);
  const listId = `models-${provider.id}`;
  const next = value.trim();
  const options = models.includes(provider.model) ? models : [provider.model, ...models];
  async function save() {
    setErr(null);
    setBusy(true);
    try {
      await api.patch(`/api/v2/orchestrator/providers/${encodeURIComponent(provider.id)}`, { model: next });
      reload();
    } catch (e) {
      setErr(errorText(e, "Could not change the model. Try again."));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <span className="row">
        {free ? (
          <>
            <input aria-label={`Model for ${provider.label}`} list={listId} value={value} maxLength={120}
              onChange={(e) => setValue(e.target.value)} placeholder="Model ID" />
            <datalist id={listId}>{models.map((m) => <option key={m} value={m} />)}</datalist>
          </>
        ) : (
          <select aria-label={`Model for ${provider.label}`} value={value} onChange={(e) => setValue(e.target.value)}>
            {options.map((m) => <option key={m} value={m}>{modelName(m)}</option>)}
          </select>
        )}
        <button disabled={busy || !next || next === provider.model} onClick={save}>{busy ? "Saving…" : "Save model"}</button>
      </span>
      {err && <p className="note note-error small" role="alert">{err}</p>}
    </>
  );
}

export function ClaudeSignIn({ provider, reload, models, inUse }: {
  provider: Provider | undefined; reload: () => void;
  models?: string[];  // given: the card also offers changing the subscription's model (the orchestrator's Models panel)
  inUse?: boolean;  // given (the orchestrator's Models panel): whether the orchestrator runs on it now; the card offers "Use Claude for the orchestrator"
}) {
  const [login, setLogin] = useState<{ login_id: string; url: string } | null>(null);
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function run(fn: () => Promise<void>) {
    setErr(null);
    setBusy(true);
    try { await fn(); } catch (e) { setErr(errorText(e, "Something went wrong. Try again.")); } finally { setBusy(false); }
  }
  const start = () => run(async () => {
    setLogin(await api.post<{ login_id: string; url: string }>("/api/v2/orchestrator/claude-login/start"));
    setCode("");
  });
  const finish = () => {
    const value = code.trim();
    if (/\s/.test(value)) {
      setErr("That does not look like a sign-in code. Copy the whole code and try again.");
      return;
    }
    return run(async () => {
      if (!login) return;
      try {
        await api.post("/api/v2/orchestrator/claude-login/finish", { login_id: login.login_id, code: value });
      } finally {
        // The server ends the login on any finish attempt, so a retry needs a new sign-in link.
        setLogin(null);
        setCode("");
      }
      reload();
    });
  };
  const error = err && <p className="note note-error small" role="alert">{err}</p>;

  if (provider && !login) {
    const loki = inUse !== undefined;
    return (
      <div className={`card claude-card${inUse ? " engine-in-use" : ""}`}>
        {loki ? <span className={`state-pill ${inUse ? "state-replied" : "state-done"}`}><i />{inUse ? "In use" : "Ready"}</span>
          : <span className="state-pill state-replied"><i />signed in</span>}
        <p className="claude-title">Claude subscription · …{provider.key_last4}
          {provider.is_default && <span className="tag">default</span>}{backupTag(provider)}</p>
        <p className="muted claude-line"><code>{provider.model}</code> · uses your subscription, no API key.</p>
        {models && models.length > 0 && <ModelPicker provider={provider} models={models} free={false} reload={reload} />}
        <div className="card-actions">
          {/* In use only as the stand-in for an unavailable ChatGPT: the owner can still choose Claude for good. */}
          {!provider.is_default && <button className="big grow" disabled={busy} onClick={() => run(async () => {
            await api.post(`/api/v2/orchestrator/providers/${encodeURIComponent(provider.id)}/default`); reload(); })}>
            {!loki ? "Make default" : inUse ? `Keep ${orchName()} on Claude` : `Use Claude for ${orchName()}`}</button>}
          <BackupToggle provider={provider} reload={reload} big />
          <button className="big danger" disabled={busy} onClick={() => {
            if (window.confirm(`Remove your Claude subscription? ${orchName()} stops using it until you sign in again.`))
              run(async () => { await api.del(`/api/v2/orchestrator/providers/${encodeURIComponent(provider.id)}`); reload(); });
          }}>Remove</button>
        </div>
        {error}
      </div>
    );
  }
  if (login) {
    return (
      <div className="card claude-card">
        <div className="card-head">
          <p className="claude-title">Claude subscription</p>
          <span className="state-pill state-stuck"><i />waiting for code</span>
        </div>
        <div className="claude-step">
          <p className="step-label">STEP 1</p>
          <a className="ext-link" href={login.url} target="_blank" rel="noopener noreferrer">
            Open Claude sign-in<Icon name="ext" size={16} /></a>
          <p className="muted claude-line">Opens Claude in a new tab. Sign in, approve, then copy the code it shows.</p>
        </div>
        <form className="claude-step" onSubmit={(e) => { e.preventDefault(); if (code.trim()) finish(); }}>
          <label htmlFor="claude-code" className="step-label">STEP 2 · PASTE THE CODE</label>
          <input id="claude-code" className="code-input" value={code} onChange={(e) => setCode(e.target.value)}
            autoComplete="off" autoCapitalize="off" spellCheck={false} maxLength={1000} placeholder="Paste the code" />
          <p className="muted small">The code works once and expires in 10 minutes.</p>
          {error}
          <div className="card-actions">
            <button className="primary big grow" disabled={busy || !code.trim()}>{busy ? "Finishing…" : "Finish"}</button>
            <button type="button" className="link strong" disabled={busy}
              onClick={() => { setLogin(null); setCode(""); setErr(null); }}>Cancel</button>
          </div>
        </form>
      </div>
    );
  }
  return (
    <div className="card claude-card">
      <p className="claude-title">Claude subscription</p>
      <p className="muted claude-text">Use your Claude Pro or Max plan for {orchName()}. No API key and no per-message charge.</p>
      <button className="primary big" disabled={busy} onClick={start}>{busy ? "Starting…" : "Sign in with Claude"}</button>
      {error}
    </div>
  );
}

/** the orchestrator on the owner's ChatGPT sign-in from Chat (spec 15.5): offered only after the safety check passed for this Codex. */
/** Release 3.5 Task 5: "Use as backup" on a model that is not the orchestrator's main one; the backup answers a turn when the
 * main model fails before it changed anything. One backup at a time: choosing another replaces it. */
function BackupToggle({ provider, reload, big }: { provider: Provider; reload: () => void; big?: boolean }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  if (provider.is_default) return null;
  async function toggle() {
    setErr(null);
    setBusy(true);
    try {
      await api.put(`/api/v2/orchestrator/providers/${encodeURIComponent(provider.id)}/backup`, { backup: !provider.is_backup });
      reload();
    } catch (e) {
      setErr(errorText(e, "Could not change the backup model. Try again."));
    } finally {
      setBusy(false);
    }
  }
  return <>
    <button className={big ? "big" : undefined} disabled={busy} aria-pressed={Boolean(provider.is_backup)} onClick={toggle}
      title={`If ${orchName()}'s main model fails before it did anything, this model answers instead.`}>
      {provider.is_backup ? "Stop using as backup" : "Use as backup"}</button>
    {err && <p className="note note-error small" role="alert">{err}</p>}
  </>;
}

const backupTag = (p: Provider | undefined) => p?.is_backup && <span className="tag tag-backup">Backup</span>;

function ChatgptCard({ status, provider, inUse, reload }: {
  status: ChatgptStatus; provider: Provider | undefined; inUse: boolean; reload: () => void;
}) {
  const card = chatgptCard(status, inUse);
  const [model, setModel] = useState(provider?.model ?? status.models[0] ?? "");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => { setModel((m) => (status.models.includes(m) ? m : provider?.model ?? status.models[0] ?? "")); },
    [status.models, provider?.model]);
  async function use() {
    setErr(null);
    setBusy(true);
    try {
      const r = await api.post<{ provider: Provider }>("/api/v2/orchestrator/providers", { kind: "chatgpt_subscription", model });
      await api.post(`/api/v2/orchestrator/providers/${encodeURIComponent(r.provider.id)}/default`);
      reload();
    } catch (e) {
      setErr(errorText(e, `Could not switch ${orchName()} to ChatGPT. Try again.`));
    } finally {
      setBusy(false);
    }
  }
  const tone = { ok: "state-replied", warn: "state-stuck", idle: "state-done" }[card.tone];
  return (
    <div className={`card claude-card chatgpt-loki${inUse ? " engine-in-use" : ""}`}>
      <div className="chat-engine-head">
        <span className="chat-mark chat-chatgpt" aria-hidden>G</span>
        <div className="grow"><b>ChatGPT</b>{backupTag(provider)}<p className="meta">Your ChatGPT sign-in from Chat · runs through Codex</p></div>
        <span className={`state-pill ${tone}`}><i />{card.pill}</span>
      </div>
      {card.passed && <p className="engine-passed"><Icon name="checkGreen" size={14} />{card.passed}</p>}
      {card.box && (
        <div className="engine-box" role="status">
          <p className="engine-box-title">{card.box.title}</p>
          <p>{card.box.body}</p>
          {card.box.foot && <p className="engine-box-foot">{card.box.foot}</p>}
        </div>
      )}
      <label className="step-label" htmlFor="chatgpt-loki-model">Model</label>
      {inUse && provider && card.usable ? (
        <ModelPicker provider={provider} models={status.models} free={false} reload={reload} />
      ) : <>
        <select id="chatgpt-loki-model" aria-label={`ChatGPT model for ${orchName()}`} value={model} disabled={!card.usable || busy}
          onChange={(e) => setModel(e.target.value)}>
          {(status.models.length ? status.models : [model]).filter(Boolean).map((m) => <option key={m} value={m}>{modelName(m)}</option>)}
        </select>
        {!inUse && <button className="big" disabled={!card.usable || busy || !model} onClick={use}>
          {busy ? "Switching…" : `Use ChatGPT for ${orchName()}`}</button>}
      </>}
      {provider && !inUse && <div className="card-actions"><BackupToggle provider={provider} reload={reload} big /></div>}
      {err && <p className="note note-error small" role="alert">{err}</p>}
    </div>
  );
}

function ModelSettings({ providers, presets, reload, chatgpt, loki }: {
  providers: Provider[]; presets: Preset[]; reload: () => void; chatgpt: ChatgptStatus | null; loki: OrchEngine | null;
}) {
  const [kind, setKind] = useState("claude_subscription");
  const [model, setModel] = useState("claude-opus-5-5");
  const [key, setKey] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const preset = presets.find((p) => p.kind === kind);
  // The owner's own signed-in subscriptions get their own cards; everything else stays in the provider list.
  const subscription = providers.find((p) => p.kind === "claude_subscription" && p.signed_in);
  const gpt = providers.find((p) => p.kind === "chatgpt_subscription");
  const others = providers.filter((p) => p !== subscription && p !== gpt);
  const gptInUse = Boolean(gpt && loki?.provider_id === gpt.id);
  const claudeInUse = Boolean(subscription && loki?.provider_id === subscription.id);
  const banner = fallbackBanner(chatgpt, chatgpt?.fallback?.model ? modelName(chatgpt.fallback.model) : "");
  const claudeCard = <ClaudeSignIn key="claude" provider={subscription} reload={reload} inUse={subscription ? claudeInUse : undefined}
    models={presets.find((p) => p.kind === "claude_subscription")?.models} />;
  const gptCard = chatgpt && <ChatgptCard key="chatgpt" status={chatgpt} provider={gpt} inUse={gptInUse} reload={reload} />;

  async function add() {
    setMsg(null);
    try {
      await api.post("/api/v2/orchestrator/providers", { kind, model, api_key: key || undefined });
      setKey("");
      setMsg(preset?.needs_key ? "Connected. Your key is stored encrypted on the server and never shown again."
        : "Connected. It runs on the server's signed-in Claude Code, using your subscription.");
      reload();
    } catch (e) {
      setMsg(e instanceof ApiError ? JSON.stringify(e.detail) : "Failed");
    }
  }
  async function test(p: Provider) {
    setMsg("Testing…");
    const r = await api.post<{ ok: boolean; error?: string; reply?: string }>(`/api/v2/orchestrator/providers/${encodeURIComponent(p.id)}/test`);
    setMsg(r.ok ? `${p.label}: replied "${r.reply}"` : `${p.label}: ${r.error}`);
  }

  return (
    <div className="models-panel">
      {banner && (
        <div className="engine-banner" role="status">
          <Icon name="ban" size={18} />
          <div><p className="engine-banner-title">{banner.title}</p><p>{banner.body}</p></div>
        </div>
      )}
      <div>
        <p className="eyebrow">Model ({orchName()})</p>
        <p className="muted small">Pick who {orchName()} thinks with, on either subscription. Switching changes nothing else: same
          tools, same cards, same rules.</p>
      </div>
      {/* The one orchestrator runs on comes first (on a phone it is the only one in view). */}
      <div className="engine-cards">{gptInUse ? <>{gptCard}{claudeCard}</> : <>{claudeCard}{gptCard}</>}</div>
      <div className="card">
        <div className="provider-head">
          <h2>API-key providers</h2>
          <p className="muted small">Keys are stored encrypted on the server and never shown again.</p>
        </div>
        <ul className="device-list provider-list">
          {others.map((p) => (
            <li key={p.id}>
              <div><b>{p.label}</b> · <code>{p.model}</code>{p.is_default && <span className="tag">default</span>}{backupTag(p)}
                <p className="muted small">{p.kind === "claude_subscription" ? "the server's Claude Code login (no API key)"
                  : p.key_last4 ? `key ••••${p.key_last4}` : "no key (local)"}</p>
                <ModelPicker provider={p} models={presets.find((x) => x.kind === p.kind)?.models ?? []}
                  free={p.kind !== "claude_subscription"} reload={reload} /></div>
              <span className="row">
                <button onClick={() => test(p)}>Test</button>
                {!p.is_default && <button onClick={async () => { await api.post(`/api/v2/orchestrator/providers/${encodeURIComponent(p.id)}/default`); reload(); }}>Make default</button>}
                <BackupToggle provider={p} reload={reload} />
                <button className="danger" onClick={async () => {
                  if (window.confirm(`Remove ${p.label}?`)) { await api.del(`/api/v2/orchestrator/providers/${encodeURIComponent(p.id)}`); reload(); }
                }}>Remove</button>
              </span>
            </li>
          ))}
          {!others.length && <Empty>No API-key provider connected.</Empty>}
        </ul>
        <div className="add-model">
          <select aria-label="Provider" value={kind} onChange={(e) => {
            setKind(e.target.value);
            setModel(presets.find((p) => p.kind === e.target.value)?.models[0] ?? "");
          }}>
            {presets.filter((p) => p.kind !== "chatgpt_subscription")  // ChatGPT has its own card above
              .map((p) => <option key={p.kind} value={p.kind}>{p.label}</option>)}
          </select>
          <input aria-label="Model" list="model-options" value={model} onChange={(e) => setModel(e.target.value)} placeholder="Model ID" />
          <datalist id="model-options">{preset?.models.map((m) => <option key={m} value={m} />)}</datalist>
          {preset?.needs_key && <input aria-label="API key" type="password" autoComplete="off" value={key}
            onChange={(e) => setKey(e.target.value)} placeholder="API key" />}
          <button className="primary" disabled={!model || (preset?.needs_key && key.length < 8)} onClick={add}>Connect</button>
        </div>
        {msg && <p className="note">{msg}</p>}
      </div>
    </div>
  );
}

/** Merge cards by id, the later list winning (it carries the newer status). */
function mergeCards(a: Proposal[], b: Proposal[]): Proposal[] {
  const byId = new Map(a.map((c) => [c.id, c]));
  for (const c of b) byId.set(c.id, { ...byId.get(c.id), ...c });
  return [...byId.values()].sort((x, y) => x.created_at.localeCompare(y.created_at));
}

/** A deep link into the orchestrator (#orchestrator?thread=… / card=… / task=… / memory=… / panel=reminders); `n` makes each
 * link a new one. From Decisions: `ask` asks the orchestrator in that conversation (then `clear`s that expired card), `draft`
 * puts a starter in the text box. */
export interface OrchLink {
  thread?: string; card?: string; task?: string; memory?: string; reminders?: boolean;
  ask?: string; draft?: string; clear?: string; n: number;
}

/** The in-app 429 while another question holds the orchestrator ({message, reason}). The connector's ask tool queues behind
 * the same gate; only then is the refusal worded as a Claude or ChatGPT question. */
const BUSY_TEXT = () => `${orchName()} is answering a question from Claude or ChatGPT. Try again in a moment.`;
/** The 429 while the unattended 07:00 plan or 18:00 report holds the orchestrator. */
const AUTOMATION_BUSY = () => `${orchName()} is busy with the 07:00 plan or the 18:00 report; your question will run next.`;
const RETRY_MS = 10_000;     // how often a question held back by the 07:00/18:00 run is tried again
const RETRY_FOR_MS = 25 * 60_000;  // the 18:00 run may wait up to 20 minutes for the agents' answers
const REMINDER_POLL_MS = 60_000;
// Release 3.6: a run's live view. When the stream cannot be reached again, the conversation is polled this often.
const RUN_POLL_MS = 3_000;
const STOPPED_TEXT = () => `Stopped. Anything ${orchName()} already did is shown above.`;
const STOPPED_EMPTY = () => `Stopped before ${orchName()} did anything. Your words are back in the box.`;
/** How a followed run ended: its saved turn, a RUN_ERROR, "settled" (no longer live or seen saved by polling: the
 * conversation holds the outcome), or "left" (the screen closed; the run goes on). */
type Outcome = { kind: "finished"; turn: Turn } | { kind: "error"; error: RunErrorInfo } | { kind: "settled" } | { kind: "left" };
/** Waits `ms`; false if `signal` aborted meanwhile. */
const pause = (ms: number, signal: AbortSignal) => new Promise<boolean>((resolve) => {
  if (signal.aborted) { resolve(false); return; }
  const t = window.setTimeout(() => { signal.removeEventListener("abort", stop); resolve(true); }, ms);
  const stop = () => { window.clearTimeout(t); resolve(false); };
  signal.addEventListener("abort", stop, { once: true });
});
// Per person (keyed by the signed-in user id, cleared on sign-out; see personal.ts): in localStorage when this device
// last showed the orchestrator (catch me up's "away"); in sessionStorage a question waiting for the 07:00/18:00 run and words a
// closed screen left unsent, both put back into the text box when the orchestrator opens again.
const LAST_VISIBLE = "uacc-loki-last-visible";
const HELD = "uacc-loki-held";
const RESTORE = "uacc-loki-restore";
interface Held { q: string; thread: string | null; until: number; composed?: boolean }
const store = {
  get: (base: string) => readKey("session", base),
  set: (base: string, v: string | null) => writeKey("session", base, v),
};

const NEAR_BOTTOM_PX = 120;
/** The element that scrolls `el`: its nearest scrollable ancestor, else the page. */
function scroller(el: HTMLElement): HTMLElement {
  for (let p = el.parentElement; p; p = p.parentElement) {
    const y = getComputedStyle(p).overflowY;
    if ((y === "auto" || y === "scroll") && p.scrollHeight > p.clientHeight) return p;
  }
  return (document.scrollingElement as HTMLElement | null) ?? document.documentElement;
}

/** A running turn's live view (Release 3.6): "the orchestrator is working…" (the only announced line), a backup-switch notice,
 * the steps done so far and the one running, then the provisional answer text, muted under "Writing…" and never read
 * out (the saved answer replaces it). With no live run (polling only), just "the orchestrator is working…". */
function LiveWork({ run, since }: { run: LiveRun | null; since: number }) {
  const lines = (run?.steps ?? []).map(stepLine).filter((l): l is NonNullable<typeof l> => l !== null);
  const now = run?.running != null ? runningLine(run.running) : null;
  // citations become chips only in the saved answer: the provisional text leaves them out
  const text = (run?.text ?? "").split(CITE).filter((_, n) => n % 2 === 0).join("").replace(/ +([.,;:!?])/g, "$1").trim();
  const shown = lines.length + (now ? 1 : 0) + (text ? 1 : 0);
  const end = useRef<HTMLDivElement>(null);
  const endAt = useRef<number | null>(null);  // where the end of the live view was in the page at the last line
  // A new line keeps the view at the bottom only when the owner was already there (within 120 px); scrolled up to reread,
  // their place stays put.
  useEffect(() => {
    const el = end.current;
    if (!el || !shown) return;
    const box = scroller(el);
    const top = el.getBoundingClientRect().top + box.scrollTop;
    const grew = endAt.current === null ? 0 : Math.max(0, top - endAt.current);
    endAt.current = top;
    if (box.scrollHeight - box.scrollTop - box.clientHeight - grew <= NEAR_BOTTOM_PX) {
      box.scrollTo?.({ top: box.scrollHeight, behavior: "smooth" });
    }
  }, [shown]);
  return (
    <>
      <WorkingLine since={since} />
      {run?.notice && <p className="small warn engine-notice live-notice">{run.notice}</p>}
      {(lines.length > 0 || now) && (
        <div className="activity live-steps">
          {lines.map((l, n) => <p key={n} className="activity-line"><Icon name={l.icon} size={14} /><span className="grow">{l.text}</span></p>)}
          {now && <p className="activity-line live-running"><Icon name={now.icon} size={14} /><span className="grow">{now.text}</span></p>}
        </div>
      )}
      {text && (
        <div className="live-text">
          <p className="live-label">Writing…</p>
          <div className="answer-body" aria-live="off">{rich(text, 0)}</div>
        </div>
      )}
      <div ref={end} aria-hidden="true" />
    </>
  );
}

/** "the orchestrator is working…" with the seconds since the question was sent. Only the start is announced: the live region
 * holds the static words only, and the counter beside it (outside it, hidden from screen readers) is never read out. */
function WorkingLine({ since }: { since: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, []);
  return (
    <p className="muted loki-working"><span role="status" aria-live="polite">{orchName()} is working…</span>
      <span className="loki-working-time" aria-hidden="true"> {elapsedLabel(since, now)}</span></p>
  );
}

export default function Orchestrator({ focusSession, clearFocus, openLink, integrations, activeThread, setActiveThread, ownerName, link, clearLink,
  decisions = 0, openDecisions, onDecisionsChanged, openBoard }: {
  focusSession: { id: string; title: string } | null; clearFocus: () => void;
  /** Opens the board (Agents), at an item when given its `#agents?item=…` link. */
  openBoard?: (link?: string | null) => void;
  decisions?: number; openDecisions?: () => void; onDecisionsChanged?: () => void;
  link?: OrchLink | null; clearLink?: () => void;
  openLink: (c: { session_id?: string | null; task_id?: string | null; document_id?: string | null }) => void;
  integrations: Integration[];
  activeThread: string | null; setActiveThread: (id: string | null) => void;
  ownerName?: string | null;
}) {
  const [providers, setProviders] = useState<Provider[]>([]);
  const [presets, setPresets] = useState<Preset[]>([]);
  const [chatgpt, setChatgpt] = useState<ChatgptStatus | null>(null);
  const [loki, setOrch] = useState<OrchEngine | null>(null);
  const [providerId, setProviderId] = useState<string>("");
  const [threads, setThreads] = useState<Thread[]>([]);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [cards, setCards] = useState<Proposal[]>([]);
  const [instructions, setInstructions] = useState<Instruction[]>([]);
  // The open conversation's answer is still being written (Send to the orchestrator from Chat runs in the background).
  const [answering, setAnswering] = useState(false);
  const answeringRef = useRef(false);
  const [tracker, setTracker] = useState<Instruction[] | null>(null);
  // How many items an agent reports done that the owner has not confirmed (the board), for the note under an answer.
  const [toConfirm, setToConfirm] = useState(0);
  const [agentNames, setAgentNames] = useState<string[]>([]);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  // Release 3.5: how many ask() calls are running. The box unlocks only when the last one ends, not the first.
  const inFlight = useRef(0);
  const [error, setError] = useState<string | null>(null);
  // Release 3.6: the orchestrator run followed live (its events; `askId` is the pending bubble of the ask that started it, 0
  // for a run picked up on opening its conversation). One at a time: the server runs one orchestrator turn per person.
  const [live, setLive] = useState<{ run: LiveRun; askId: number } | null>(null);
  const follower = useRef<{ turnId: string; ctrl: AbortController } | null>(null);
  const [stopping, setStopping] = useState(false);
  const [stopNote, setStopNote] = useState<string | null>(null);
  const [announce, setAnnounce] = useState("");  // a polite status line for screen readers ("the orchestrator stopped.")
  const [wantFocus, setWantFocus] = useState(false);
  const [panel, setPanel] = useState<Panel>("none");
  const [composing, setComposing] = useState(false);
  const [channels, setChannels] = useState<Channel[] | null>(null);
  const [archived, setArchived] = useState<Channel[]>([]);
  const [filing, setFiling] = useState<Filing>(NO_FILING);
  const [sheet, setSheet] = useState<Sheet>(null);
  // The channel a new conversation (no thread yet) starts in; null starts it in #general. Mirrored in a ref so an
  // ask() that runs right after openThread() sees the cleared value.
  const [newIn, setNewInState] = useState<ChannelRef | null>(null);
  const newInRef = useRef<ChannelRef | null>(null);
  const setNewIn = (c: ChannelRef | null) => { newInRef.current = c; setNewInState(c); };
  const viewing = useRef<string | null>(activeThread);  // the thread on screen right now
  // Release 3.4: the question on its way to the orchestrator, shown at once (see SendingAsk). `view` counts conversation
  // switches (a ref for ask() right after openThread(), mirrored in state for the screen).
  const [sending, setSending] = useState<SendingAsk[]>([]);  // more than one when an app button asks meanwhile
  const sendingId = useRef(0);
  const viewRef = useRef(0);
  const [view, setView] = useState(0);
  const nextView = () => { viewRef.current += 1; setView(viewRef.current); };
  // A long conversation: the question just sent scrolls into sight (centred: the composer and tab bar cover the
  // bottom of the window on a phone).
  const sendingRow = useCallback((el: HTMLLIElement | null) => { el?.scrollIntoView?.({ block: "center", behavior: "smooth" }); }, []);
  const input = useRef<HTMLTextAreaElement>(null);
  const me = ownerName || "You";
  // Release 3: reminders, catch me up, a question waiting for the unattended run, voice.
  const [reminders, setReminders] = useState<Reminder[] | null>(null);
  const [doneReminders, setDoneReminders] = useState<Reminder[]>([]);
  const [catchup, setCatchup] = useState<Catchup | null>(null);
  const [held, setHeldState] = useState<Held | null>(null);
  const heldRef = useRef<Held | null>(null);
  const retry = useRef<number | undefined>(undefined);
  const retryUntil = useRef<{ q: string; until: number } | null>(null);
  const retryInFlight = useRef(false);
  const retryCancelled = useRef(false);
  const [ranIn, setRanIn] = useState<string | null>(null);  // the waiting question ran in another conversation
  const setHeld = (h: Held | null) => {
    heldRef.current = h;
    setHeldState(h);
    store.set(HELD, h ? JSON.stringify(h) : null);
  };
  /** Words back into the text box (after what is there, never twice). */
  // Release 3.4: whether the box holds words the app put there (card Edit, tracker Send again / About, a draft link,
  // a held app question). A question sent from it is marked composed: the server then never takes it as the owner's own
  // words (save_lead's own-words check). Cleared when the box is emptied or its question is sent.
  const prefilled = useRef(false);
  const toBox = (t: string, composed = false) => {
    if (composed) prefilled.current = true;
    setQuestion((q) => (!q.trim() ? t : q.includes(t) ? q : `${q} ${t}`));
  };
  const fill = (t: string) => { prefilled.current = true; setQuestion(t); };

  const loadProviders = async () => {
    const r = await api.get<{ data: Provider[]; presets: Preset[]; chatgpt?: ChatgptStatus; loki?: OrchEngine }>(
      "/api/v2/orchestrator/providers");
    setProviders(r.data);
    setPresets(r.presets);
    setChatgpt(r.chatgpt ?? null);
    setOrch(r.loki ?? null);
    if (!r.data.length) setPanel("models");
  };
  const loadThreads = useCallback(async () => {
    setThreads((await api.get<{ data: Thread[] }>("/api/v2/orchestrator/threads")).data);
  }, []);
  const channelsOn = useRef(channelsGate());  // stops asking after the first 403 this session
  const loadChannels = useCallback(async () => {
    const gate = channelsOn.current;
    if (!gate.enabled()) return;
    const denied = (ex: unknown) => gate.failed(ex instanceof ApiError ? ex.status : undefined);
    try { setChannels((await api.get<{ data: Channel[] }>("/api/v2/orchestrator/channels")).data); } catch (ex) { denied(ex); return; /* keeps the last list */ }
    try { setArchived((await api.get<{ data: Channel[] }>("/api/v2/orchestrator/channels?archived=1")).data); } catch (ex) { denied(ex); /* keeps the last list */ }
  }, []);
  const loadReminders = useCallback(async () => {
    try {
      setReminders((await api.get<{ data: Reminder[] }>("/api/v2/reminders?status=open")).data);
      setDoneReminders((await api.get<{ data: Reminder[] }>("/api/v2/reminders?status=done")).data.slice(0, 20));
    } catch { /* keeps the last list */ }
  }, []);
  // Catch me up: on opening the orchestrator and on coming back to the app, after 30 minutes away (by the server's last look and
  // this device's last view of the orchestrator). While the orchestrator is on screen the last look moves forward every minute.
  const noteVisible = () => writeKey("local", LAST_VISIBLE, String(Date.now()));
  const loadCatchup = useCallback(async () => {
    try {
      const c = await api.get<Catchup>("/api/v2/catchup");
      let last = 0;
      last = Number(readKey("local", LAST_VISIBLE)) || 0;
      const clientAway = last ? Date.now() - last : Infinity;
      const away = new Date(c.now).getTime() - new Date(c.since).getTime();
      noteVisible();
      api.post("/api/v2/catchup/seen", { at: c.now }).catch(() => { /* moves forward next time */ });
      if (away < CATCHUP_AWAY_MS || clientAway < CATCHUP_AWAY_MS || (!c.changed.length && !c.waiting.length)) return;
      setCatchup(c);
    } catch { /* no block this time */ }
  }, []);
  const loadTracker = useCallback(async () => {
    try { setTracker((await api.get<{ data: Instruction[] }>("/api/v2/tracker")).data); } catch { /* keeps the last list */ }
  }, []);
  const resumeRef = useRef<(id: string) => void>(() => {});
  const loadThread = useCallback(async (id: string) => {
    const r = await api.get<{ turns: Turn[]; cards: Proposal[]; instructions: Instruction[]; channel?: ChannelRef;
      topic?: string | null; pending?: boolean }>(`/api/v2/orchestrator/threads/${encodeURIComponent(id)}`);
    if (viewing.current !== id) return;
    setTurns(r.turns);
    // Answered (or failed): the conversation now shows in the lists.
    if (answeringRef.current && !r.pending) { loadThreads().catch(() => {}); loadChannels(); }
    answeringRef.current = Boolean(r.pending);
    setAnswering(Boolean(r.pending));
    setFiling({ channel: r.channel ?? null, topic: r.topic ?? null });
    // Older suggestions are only in each turn's `proposals`; cards (with effect, reason, batch) replace them by id.
    setCards(mergeCards(r.turns.flatMap((t) => t.proposals ?? []), r.cards ?? []));
    setInstructions(r.instructions ?? []);
  }, [loadThreads, loadChannels]);
  const openThread = useCallback(async (id: string | null) => {
    newInRef.current = null; setNewInState(null);
    viewing.current = id;
    nextView();
    setActiveThread(id);
    setAnswering(false);
    answeringRef.current = false;
    setComposing(id === null);
    writeKey("local", LAST_THREAD, id ?? null);  // per person (personal.ts), cleared on sign-out
    if (!id) { setTurns([]); setCards([]); setInstructions([]); setFiling(NO_FILING); return; }
    try { await loadThread(id); } catch {
      if (viewing.current === id) {
        viewing.current = null; setActiveThread(null); setTurns([]); setCards([]); setInstructions([]); setFiling(NO_FILING);
      }
      return;
    }
    resumeRef.current(id);  // an orchestrator run still going in this conversation (a reload, another device): follow it
  }, [setActiveThread, loadThread]);

  // A channel row: its newest topic, or a new conversation in that channel with the composer ready.
  const pickChannel = useCallback(async (c: Channel) => {
    if (c.topics.length) { await openThread(c.topics[0].thread_id); return; }
    await openThread(null);
    const ref = { id: c.id, slug: c.slug, title: c.title };
    newInRef.current = ref; setNewInState(ref);
    setFiling({ channel: ref, topic: null });
    setTimeout(() => input.current?.focus(), 0);
  }, [openThread]);

  useEffect(() => {
    loadProviders();
    loadThreads();
    loadChannels();
    loadTracker();
    loadReminders();
    loadCatchup();
    // Words left behind when the orchestrator closed (a question waiting for the 07:00/18:00 run, an unsent voice message).
    const back = [store.get(HELD), store.get(RESTORE)];
    store.set(HELD, null);
    store.set(RESTORE, null);
    try { const h = back[0] ? (JSON.parse(back[0]) as Held) : null; if (h?.q) toBox(h.q, h.composed); } catch { /* ignore */ }
    if (back[1]) toBox(back[1]);
    let start = activeThread;
    if (!start) start = readKey("local", LAST_THREAD);
    // Final fix I1: then an orchestrator run still going in another conversation (a question that started a new one, still
    // hidden from the list, when the page reloaded) opens that conversation, which follows the run live.
    (async () => {
      if (start) await openThread(start);
      const before = viewing.current;
      let cur: CurrentRun;
      try { cur = await api.get<CurrentRun>("/api/v2/orchestrator/runs/current"); } catch { return; }
      const there = resumeElsewhere(cur, viewing.current);
      if (there && viewing.current === before && mounted.current && !follower.current) await openThread(there);
    })();
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // While this conversation still has work out (an instruction waiting for its reply, an open card), refresh it
  // and an open tracker every 15 s; stop when nothing is pending or the tab is hidden, resume when it is shown.
  // While the orchestrator is still writing the answer, every 3 s instead.
  const answered = turns.filter((t) => t.answer).length;
  useEffect(() => {
    api.get<Board>("/api/v2/board").then((b) => { setToConfirm(reportedDoneItems(b).length); setAgentNames(b.agents.map((a) => a.name)); })
      .catch(() => { /* no note */ });
  }, [answered]);
  // Release 3.6: while a run is followed live (or polled by its follower), the 3 s answer polling waits.
  const answerPoll = answering && live?.run.threadId !== activeThread;
  const pending = answerPoll || hasPendingWork(instructions, cards);
  const every = answerPoll ? ANSWER_POLL_MS : PENDING_POLL_MS;
  useEffect(() => {
    if (!activeThread || !pending) return;
    let timer: number | undefined;
    const tick = () => {
      if (viewing.current === activeThread) loadThread(activeThread).catch(() => {});
      if (panel === "tracker") loadTracker();
    };
    const start = () => { if (timer === undefined && !document.hidden) timer = window.setInterval(tick, every); };
    const stop = () => { if (timer !== undefined) { window.clearInterval(timer); timer = undefined; } };
    const onVisibility = () => { if (document.hidden) stop(); else { tick(); start(); } };
    start();
    document.addEventListener("visibilitychange", onVisibility);
    return () => { stop(); document.removeEventListener("visibilitychange", onVisibility); };
  }, [activeThread, pending, every, panel, loadThread, loadTracker]);

  // Due reminders show up on their own: look again every minute while the screen is visible. Coming back to the app
  // after 30 minutes away shows catch me up again.
  useEffect(() => {
    const t = window.setInterval(() => {
      if (document.hidden) return;
      loadReminders();
      noteVisible();
      api.post("/api/v2/catchup/seen").catch(() => { /* next minute */ });
    }, REMINDER_POLL_MS);
    const onVisibility = () => { if (!document.hidden) { loadReminders(); loadCatchup(); } else noteVisible(); };
    document.addEventListener("visibilitychange", onVisibility);
    return () => { window.clearInterval(t); document.removeEventListener("visibilitychange", onVisibility); window.clearTimeout(retry.current); };
  }, [loadReminders, loadCatchup]);

  // Deep links: open the conversation (and scroll to the card) the link names, not just this tab.
  const [focusCard, setFocusCard] = useState<string | null>(null);
  useEffect(() => {
    if (!link) return;
    clearLink?.();
    (async () => {
      setError(null);
      if (link.memory) { setPanel("memory"); setComposing(true); return; }
      if (link.reminders) { setPanel("reminders"); setComposing(true); loadReminders(); return; }
      setPanel("none");
      let thread = link.thread ?? null;
      try {
        if (link.card && !thread) {
          // An older link names only the card: the card itself says which conversation it is in.
          thread = (await api.get<Proposal>(`/api/v2/proposals/${encodeURIComponent(link.card)}`)).thread_id ?? null;
        }
        if (link.task && !thread) {
          const r = await api.get<{ data: Instruction[] }>("/api/v2/tracker");
          setTracker(r.data);
          thread = r.data.find((i) => i.id === link.task)?.thread_id ?? null;
          if (!thread) { setPanel("tracker"); return; }
        }
      } catch { /* falls through to the message below */ }
      const wants = link.ask || link.draft;
      if (!thread && !wants) { setError(link.card ? "Couldn't find that card. It may have been removed with its conversation." : "Couldn't find that conversation."); return; }
      await openThread(thread);
      if (link.card) setFocusCard(link.card);
      if (link.draft) { fill(link.draft); setTimeout(() => input.current?.focus(), 0); }
      if (link.ask) askAgain(link.ask, thread, link.clear);
    })();
  // Runs once per link only (each link carries a fresh `n`). openThread and setPanel read refs and setters, so the
  // closure from this render is safe to use; listing them would re-run the link on every render.
  }, [link]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!focusCard) return;
    const el = document.getElementById(`card-${focusCard}`);
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("card-focus");
    window.setTimeout(() => el.classList.remove("card-focus"), 2500);
    setFocusCard(null);
  }, [focusCard, cards]);

  const refresh = () => {
    if (viewing.current) loadThread(viewing.current).catch(() => {});
    loadTracker();
  };

  // --- Release 3.6: following an orchestrator run live ----------------------------------------------------------------
  // Leaving the screen aborts the stream (never the run: the turn finishes and is saved on the server).
  // `mounted` stops a follower that would start after that (a POST /runs or /runs/current still pending at unmount).
  const mounted = useRef(true);
  useEffect(() => {
    const f = follower;
    mounted.current = true;
    return () => { mounted.current = false; f.current?.ctrl.abort(); };
  }, []);
  /** The live view ends (in the same render as the saved turn or the words back in the box). */
  const endLive = (turnId: string) => {
    setLive((l) => (l?.run.turnId === turnId ? null : l));
    setStopping(false);
  };
  /** The saved turn of a run, from its conversation (null when it cannot be read). */
  const savedTurn = async (threadId: string, turnId: string): Promise<Turn | null> => {
    try {
      const r = await api.get<{ turns: Turn[] }>(`/api/v2/orchestrator/threads/${encodeURIComponent(threadId)}`);
      return r.turns.find((t) => t.id === turnId) ?? null;
    } catch {
      return null;
    }
  };
  /** After the stream could not be reached again: poll the conversation every 3 s (not while the tab is hidden)
   * until the turn is saved with an answer or an error. */
  const pollUntilSaved = async (threadId: string, turnId: string, signal: AbortSignal): Promise<Outcome> => {
    for (;;) {
      if (!(await pause(RUN_POLL_MS, signal))) return { kind: "left" };
      if (document.hidden) continue;
      try {
        const r = await api.get<{ turns: Turn[] }>(`/api/v2/orchestrator/threads/${encodeURIComponent(threadId)}`);
        const t = r.turns.find((x) => x.id === turnId);
        if (!t || t.answer || t.error) return { kind: "settled" };
      } catch (e) {
        if (e instanceof ApiError && (e.status === 404 || e.status === 401)) return { kind: "settled" };
      }
    }
  };
  /** Follow a run's events until it ends. The server ends each stream after 30 s without the terminal event: that
   * clean end reconnects at once from the last seq. A dropped stream reconnects after 1, 2, 4, 8, 16 s, then the
   * conversation is polled instead. 404: the run is no longer live, its saved turn is in the conversation. */
  const followRun = async (turnId: string, threadId: string, askId: number): Promise<Outcome> => {
    if (!mounted.current) return { kind: "left" };  // the screen already closed: nothing to follow for
    follower.current?.ctrl.abort();
    const ctrl = new AbortController();
    follower.current = { turnId, ctrl };
    let run = newRun(turnId, threadId);
    setLive({ run, askId });
    setStopping(false);
    setStopNote(null);
    let failures = 0;
    try {
      for (;;) {
        const opened = Date.now();
        let got = 0;
        try {
          for await (const ev of api.stream(`/api/v2/orchestrator/runs/${encodeURIComponent(turnId)}/events`,
            { after: run.lastSeq, signal: ctrl.signal })) {
            got += 1;
            failures = 0;
            const next = reduce(run, ev);
            if (next === run) continue;
            run = next;
            setLive({ run, askId });
            if (run.final) return { kind: "finished", turn: run.final };
            if (run.error) return { kind: "error", error: run.error };
          }
          if (got > 0 || Date.now() - opened >= 1000) continue;  // the server's 30 s end: reconnect at once
          throw new Error("the stream ended at once");  // an empty answer, again and again, is a failure
        } catch (e) {
          if (ctrl.signal.aborted) return { kind: "left" };
          if (e instanceof ApiError && e.status === 404) return { kind: "settled" };
          if (e instanceof ApiError && e.status === 401) return { kind: "left" };  // signed out
          const wait = reconnectDelay(failures);
          failures += 1;
          if (wait === null) return await pollUntilSaved(threadId, turnId, ctrl.signal);
          if (!(await pause(wait, ctrl.signal))) return { kind: "left" };
        }
      }
    } finally {
      if (follower.current?.ctrl === ctrl) follower.current = null;
    }
  };
  /** Opening a conversation (and the screen) while its orchestrator run is still going: show it live from the start. */
  resumeRef.current = (id: string) => {
    if (follower.current) return;
    (async () => {
      let cur: { turn_id?: string; thread_id?: string; done?: boolean };
      try { cur = await api.get("/api/v2/orchestrator/runs/current"); } catch { return; }
      if (!cur.turn_id || cur.thread_id !== id || cur.done || viewing.current !== id || follower.current) return;
      const turnId = cur.turn_id;
      const out = await followRun(turnId, id, 0);
      if (out.kind === "left") return;
      loadThreads().catch(() => {});
      loadChannels();
      loadTracker();
      if (viewing.current === id) await loadThread(id).catch(() => {});
      endLive(turnId);
      // a settled turn's steps are not at hand: reminders are read again in case it set one
      if (out.kind === "settled" || (out.kind === "finished" && (out.turn.steps ?? []).some((x) => x.tool === "create_reminder"))) loadReminders();
      if (out.kind !== "finished" || (out.turn.cards?.length ?? 0) > 0) onDecisionsChanged?.();
      if (out.kind === "error" && out.error.code === "stopped") stoppedHere();
    })();
  };
  /** The stopped turn landed: announced once ("the orchestrator stopped.") and the text box takes focus (the Stop button that
   * had it is gone). The focus waits for the box to unlock. */
  const stoppedHere = () => { setAnnounce(`${orchName()} stopped.`); setWantFocus(true); };
  useEffect(() => {
    if (!wantFocus || busy) return;
    input.current?.focus();
    setWantFocus(false);
  }, [wantFocus, busy]);
  /** Stop: what the orchestrator already did stays; the stream then brings the stopped turn (RUN_ERROR "stopped"). */
  const stopRun = async () => {
    if (!live || stopping) return;
    setStopping(true);
    try {
      await api.post<{ stopped: boolean }>(`/api/v2/orchestrator/runs/${encodeURIComponent(live.run.turnId)}/stop`);
    } catch (e) {
      setStopping(false);
      setError(errorText(e, `Couldn't stop ${orchName()}. Try again.`));
    }
  };

  /** Ask the orchestrator. Resolves true once the question was answered (or saved as a turn). */
  /** `composed`: the app wrote the question (a button, Ask again, the tracker's Check); by default a typed question is
   *  composed when the box was prefilled, and a spoken one is the owner's own. */
  async function ask(q: string, inThread?: string | null, fromTyping = true, isRetry = false,
    composed?: boolean): Promise<boolean> {
    if (!q.trim()) return false;
    const byApp = composed ?? (fromTyping ? prefilled.current : false);
    const wasPrefilled = prefilled.current;
    const askedIn = inThread === undefined ? viewing.current : inThread;
    // Release 3.4: the question shows at once as the owner's bubble and the box clears; every way this ask ends without
    // an answer takes the bubble away again (`done`), and a typed question goes back into the box (`restore`).
    // A retry of a held question shows no bubble of its own: the held bubble ("Waiting for the orchestrator") stays meanwhile.
    let mine = isRetry ? 0 : ++sendingId.current;
    const done = () => { if (mine) setSending(doneSending(mine)); };
    const restore = () => {
      if (!fromTyping) return;
      setQuestion((box) => backToBox(box, q));
      prefilled.current = prefilled.current || wasPrefilled;
    };
    if (mine) setSending((ps) => [...ps, { id: mine, q: q.trim(), thread: askedIn ?? null, view: viewRef.current, startedAt: Date.now() }]);
    if (fromTyping) { setQuestion(""); prefilled.current = false; }
    window.clearTimeout(retry.current);
    if (!isRetry && heldRef.current) {
      // Another question while one waits for the 07:00/18:00 run: the waiting one goes back into the text box.
      const h = heldRef.current;
      retryUntil.current = null;
      setHeld(null);
      // A try already on its way decides like Cancel: if it is refused again it does not re-arm (the words are in
      // the box); if it lands, the question was sent once.
      retryCancelled.current = retryInFlight.current;
      toBox(h.q, h.composed);
    }
    if (isRetry) retryInFlight.current = true;
    inFlight.current += 1;
    setBusy(true);
    setError(null);
    setStopNote(null);
    setAnnounce("");
    let started: string | null = null;
    let newThread: string | null = null;
    // A new conversation that stays hidden (it did nothing) is not the one to reopen after all
    const forgetNew = () => {
      if (newThread && viewing.current !== newThread && readKey("local", LAST_THREAD) === newThread) writeKey("local", LAST_THREAD, null);
    };
    try {
      // Release 3.6: the turn runs on its own; the same refusals as /ask arrive here (429, 409, 404, ...).
      const start = await api.post<{ turn_id: string; thread_id: string }>("/api/v2/orchestrator/runs", {
        question: q.trim(), provider_id: providerId || undefined, focus_session_id: focusSession?.id,
        thread_id: askedIn || undefined, channel_id: askedIn ? undefined : newInRef.current?.id,
        composed: byApp ? "app" : undefined,
      });
      started = start.turn_id;
      // Final fix I1: a new conversation is the one to reopen after a reload, before it shows in the list
      if (!askedIn && viewing.current === askedIn) { newThread = start.thread_id; writeKey("local", LAST_THREAD, newThread); }
      if (isRetry) {
        // The held question runs now: its "Waiting for the orchestrator" bubble gives way to the live one.
        setHeld(null);
        retryCancelled.current = false;
        mine = ++sendingId.current;
        setSending((ps) => [...ps, { id: mine, q: q.trim(), thread: askedIn ?? null, view: viewRef.current, startedAt: Date.now() }]);
      }
      const out = await followRun(start.turn_id, start.thread_id, mine);
      if (out.kind === "left") { done(); return false; }  // the screen closed: the run goes on, its turn is saved
      if (out.kind === "error" && (out.error.code === "failed" || out.error.code === "internal")) {
        endLive(start.turn_id);
        throw new ApiError(502, { message: out.error.message, thread_id: out.error.threadId });  // as /ask's 502
      }
      if (out.kind !== "finished") {
        // Stopped, interrupted, or no longer live: the saved turn shows in its conversation.
        if (isRetry) { setHeld(null); retryCancelled.current = false; }
        retryUntil.current = null;
        const tid = out.kind === "error" ? out.error.threadId ?? start.thread_id : start.thread_id;
        loadChannels();
        loadTracker();
        let listed: string[] = [];
        try {
          const l = (await api.get<{ data: Thread[] }>("/api/v2/orchestrator/threads")).data;
          setThreads(l);
          listed = l.map((t) => t.id);
        } catch { /* treated as not listed */ }
        const saved = out.kind === "settled" ? await savedTurn(tid, start.turn_id) : null;  // its steps and outcome
        const where = stoppedShows(tid, askedIn ?? null, listed);
        if (where === "box") {  // a new conversation that did nothing: no hidden conversation opens
          forgetNew();
          done();
          endLive(start.turn_id);
          restore();
          if (isRetry) toBox(q, byApp);
          if (out.kind === "error" && out.error.code === "stopped") { setStopNote(STOPPED_EMPTY()); setWantFocus(true); }  // the note is the announcement
          else setError(out.kind === "error" ? out.error.message : saved?.error ?? `${orchName()} could not answer.`);
          return false;
        }
        if (viewing.current === askedIn) {
          if (where === "open") {
            setNewIn(null);
            viewing.current = tid;
            setActiveThread(tid);
            writeKey("local", LAST_THREAD, tid);
          }
          await loadThread(tid).catch(() => {});
        } else if (isRetry && askedIn) setRanIn(askedIn);
        done();  // in the same render as the reloaded conversation: one bubble, never two
        endLive(start.turn_id);
        onDecisionsChanged?.();
        if ((saved?.steps ?? []).some((x) => x.tool === "create_reminder")) loadReminders();  // as RUN_FINISHED does
        if (out.kind === "error" && out.error.code === "stopped") stoppedHere();
        return Boolean(saved?.answer && !saved.error);
      }
      const r = { turn: out.turn };
      endLive(start.turn_id);
      if (isRetry) {
        setHeld(null);
        retryCancelled.current = false;
        if (viewing.current !== askedIn && askedIn) setRanIn(askedIn);
      }
      loadThreads();
      loadChannels();
      loadTracker();
      done();  // in the same render as the saved turn: one bubble, never two
      if (viewing.current !== askedIn) return true;  // the user moved on; the answer is saved in its own thread
      // A refresh while it ran may already hold this turn (saved unanswered): the answer replaces it.
      setTurns((t) => [...t.filter((x) => x.id !== r.turn.id), r.turn]);
      if (r.turn.channel) setFiling({ channel: r.turn.channel, topic: r.turn.topic ?? null });
      setCards((c) => mergeCards(c, r.turn.cards ?? r.turn.proposals ?? []));
      const tid = r.turn.thread_id ?? askedIn;
      if (r.turn.thread_id && r.turn.thread_id !== askedIn) {
        setNewIn(null);
        viewing.current = r.turn.thread_id;
        setActiveThread(r.turn.thread_id);
        writeKey("local", LAST_THREAD, r.turn.thread_id);
      }
      if (tid && ((r.turn.instructions?.length ?? 0) > 0 || (r.turn.cards?.length ?? 0) > 0)) loadThread(tid).catch(() => {});
      if ((r.turn.steps ?? []).some((x) => x.tool === "create_reminder")) loadReminders();
      if ((r.turn.cards?.length ?? 0) > 0) onDecisionsChanged?.();
      retryUntil.current = null;
      return true;
    } catch (e) {
      done();
      forgetNew();
      const d = e instanceof ApiError ? e.detail : null;
      const reason = typeof d === "object" && d && "reason" in d ? (d as { reason: unknown }).reason : null;
      if (e instanceof ApiError && e.status === 429 && reason === "automation") {
        // The 07:00 plan or 18:00 report holds the orchestrator: keep the question and send it as soon as the orchestrator is free.
        if (isRetry && retryCancelled.current) {  // cancelled while this try was on its way: back to the box
          retryCancelled.current = false;
          toBox(q, byApp);
          return false;
        }
        const until = retryUntil.current?.q === q ? retryUntil.current.until : Date.now() + RETRY_FOR_MS;
        retryUntil.current = { q, until };
        if (Date.now() < until) {
          setHeld({ q, thread: askedIn, until, composed: byApp });  // the box stays clear, as before
          retry.current = window.setTimeout(() => { ask(q, askedIn, false, true, byApp); }, RETRY_MS);
          return false;
        }
      }
      if (isRetry) {  // given up (25 minutes) or another error: the words go back into the box, never lost
        setHeld(null);
        retryUntil.current = null;
        retryCancelled.current = false;
        toBox(q, byApp);
      }
      restore();  // any other failure: the typed words back into the box, as before
      setError(e instanceof ApiError && e.status === 429 && reason === "connector" ? BUSY_TEXT
        : e instanceof ApiError && e.status === 429 && reason === "automation" ? `${orchName()} is still busy with the 07:00 plan or the 18:00 report. Try again later.`
        : typeof d === "object" && d && "message" in d ? String((d as { message: unknown }).message)
        : d ? String(d) : "Something went wrong.");
      // The turn failed after it acted (cards, instructions): show the conversation it saved them in.
      const actedIn = failedThreadId(e instanceof ApiError ? e.status : undefined, d);
      if (actedIn) {
        loadThreads().catch(() => {});
        loadChannels();
        loadTracker();
        if (viewing.current === askedIn) {
          if (actedIn === askedIn) loadThread(actedIn).catch(() => {});
          else openThread(actedIn);
        }
      }
    } finally {
      if (started) endLive(started);  // never a Stop button left behind
      inFlight.current -= 1;
      setBusy(inFlight.current > 0);
      if (isRetry) retryInFlight.current = false;
    }
    return false;
  }

  /** "Ask again" on an expired card: ask the orchestrator for a fresh card, then take the old one off Decisions. */
  async function askAgain(q: string, thread: string | null, clearId?: string) {
    if (!(await ask(q, thread, false, false, true)) || !clearId) return;
    try { await api.post(`/api/v2/proposals/${encodeURIComponent(clearId)}/clear`); } catch { /* still listed; Clear works there */ }
    if (viewing.current) loadThread(viewing.current).catch(() => {});
    onDecisionsChanged?.();
  }
  const cancelHeld = () => {
    window.clearTimeout(retry.current);
    retryUntil.current = null;
    const h = heldRef.current;
    setHeld(null);
    if (retryInFlight.current) retryCancelled.current = true;  // that try decides: sent, or back to the box
    else if (h) toBox(h.q, h.composed);
  };
  const voice = useVoice({
    // Sent into the conversation it was spoken in; if the orchestrator became busy meanwhile (the live count, not this render's
    // `busy`), the words go to the box instead.
    // A run picked up on opening its conversation counts as one on its way (Release 3.6).
    send: (t, ctx) => { if (spokenToBox(inFlight.current + (follower.current ? 1 : 0), heldRef.current)) toBox(t); else ask(t, ctx, false); },
    undo: (t) => { toBox(t); setTimeout(() => input.current?.focus(), 0); },
    stash: (t) => store.set(RESTORE, t),
    focusText: () => input.current?.focus(),
    context: activeThread,
    disabled: busy || held !== null,
  });
  const editCard = (text: string) => { fill(text); setTimeout(() => input.current?.focus(), 0); };

  async function trackerAction(kind: "check" | "ask" | "retry", ins: Instruction) {
    setPanel("none");
    if ((ins.thread_id ?? null) !== viewing.current) await openThread(ins.thread_id ?? null);
    const ref = `"${ins.title ?? "your instruction"}" (${ins.agent}, instruction T:${ins.id})`;
    if (kind === "check") { ask(`Check with ${ins.agent} again on ${ref} and tell me where it stands.`, ins.thread_id ?? null, false, false, true); return; }
    fill(kind === "retry" ? `Send ${ref} to ${ins.agent} again.` : `About ${ref}: `);
    setTimeout(() => input.current?.focus(), 0);
  }

  const updateTurn = (id: string, patch: (t: Turn) => Turn) => setTurns((ts) => ts.map((t) => (t.id === id ? patch(t) : t)));
  const changeCard = (p: Proposal) => { setCards((cs) => cs.map((c) => (c.id === p.id ? p : c))); refresh(); onDecisionsChanged?.(); };
  const spent = turns.reduce((s, t) => s + (t.usage?.cost_usd ?? 0), 0);
  const showDetail = Boolean(activeThread) || composing || turns.length > 0;
  const shownSending = sendingShown(sending, activeThread, view, turns, answering);
  // Release 3.6: a run of the conversation on screen is live: Stop takes Send's place.
  const runHere = live !== null && !ended(live.run)
    && (live.run.threadId === activeThread || shownSending.some((p) => p.id === live.askId));
  const waiting = busy || held !== null || voice.phase !== "idle" || runHere;
  // The running turn the server already saved for a question on its way (its counter keeps the send time).
  const savedSending = sending.find((p) => savedAs(p, turns, answering));
  const catchupBlock = catchup && panel === "none" && (
    <CatchUpBlock data={catchup} decisions={decisions} onClose={() => setCatchup(null)}
      onBoard={openBoard ? (l) => { setCatchup(null); openBoard(l); } : undefined}
      onDecisions={() => { setCatchup(null); openDecisions?.(); }}
      onTellMore={() => { setCatchup(null); ask("Catch me up: what changed since I last looked, and what is waiting for me?", undefined, false, false, true); }} />
  );
  const dueReminders = (reminders ?? []).filter((r) => r.due);
  // Cards that belong to no turn on screen (made by a run whose turn is not loaded) still show, at the end.
  const looseCards = cards.filter((c) => !c.turn_id || !turns.some((t) => t.id === c.turn_id));
  const stuck = (tracker ?? []).filter((i) => i.tracker_state === "stuck").length;
  const def = providers.find((p) => p.is_default) ?? providers[0];
  // The header names the engine the orchestrator really runs on (Claude while a chosen ChatGPT is unavailable).
  const engine = providers.find((p) => p.id === loki?.provider_id) ?? def;
  // Each instruction belongs to the last turn that started before it was sent.
  const insFor = (n: number) => instructions.filter((i) => i.result_excerpt
    && i.created_at >= turns[n].created_at && (n + 1 >= turns.length || i.created_at < turns[n + 1].created_at));
  // Channels: the list is the owner's (null for anyone else, who cannot move or rename).
  const currentChannel = channels?.find((c) => c.id === filing.channel?.id)
    ?? (filing.channel ? null : channels?.find((c) => c.slug === "general")) ?? null;
  const topicLabel = filing.topic ?? threads.find((t) => t.id === activeThread)?.title ?? "New conversation";
  const canMove = Boolean(activeThread && channels);
  const openMove = canMove ? () => setSheet({ kind: "move" }) : null;
  // The newest filing step shows where the conversation is now; older ones show where the orchestrator filed it then.
  const lastFiled = turns.reduce((last, t, n) => (filingStep(t) ? n : last), -1);
  const filedWhere = (t: Turn, n: number) => (n === lastFiled && filing.channel
    ? `#${filing.channel.slug}${filing.topic ? ` › ${filing.topic}` : ""}` : filingStep(t)!.summary.replace(FILED, ""));
  const channelsChanged = () => { loadChannels(); loadThreads().catch(() => {}); refresh(); };
  // The header dropdown always opens the channel list; on desktop the column stays as well.
  const openList = () => setSheet({ kind: "list" });

  const head = (
    <header className="loki-head">
      <div className="loki-title">
        <div className="grow">
          {panel === "tracker" && <button className="link back-loki" onClick={() => setPanel("none")}>← {orchName()}</button>}
          <h1>{panel === "tracker" ? "Tracker" : <>{orchName()} <span className="h1-sub">· your chief of staff</span></>}</h1>
          <p className="muted small">{panel === "tracker"
            ? `Everything you asked an agent to do, by state. Stuck means no reply after ${orchName()} checked in.`
            : <><span className="wide-only">Conversations are filed by venture channel. Each topic lives in one channel. </span>
              {engine ? headerLine(engineName(engine.kind, engine.label), modelName(engine.model)) : "No model connected yet"}</>}</p>
        </div>
        {panel !== "tracker" && <button className="icon-btn" aria-label="New conversation" title="New conversation" onClick={() => { setPanel("none"); openThread(null); }}>
          <Icon name="plus" size={20} /></button>}
      </div>
      <PanelSwitches panel={panel} stuck={stuck} due={dueReminders.length} open={reminders?.length ?? 0}
        setPanel={(p) => { setPanel(p); if (p === "tracker") loadTracker(); if (p === "reminders") loadReminders();
          if (p === "models" || p === "memory" || p === "reminders") setComposing(true); }} />
    </header>
  );

  if (panel === "tracker") {
    return <section className="loki loki-tracker">{head}<TrackerView items={tracker} integrations={integrations} act={trackerAction} /></section>;
  }

  return (
    <section className="loki">
      {head}
      <div className={`split${showDetail ? " has-detail" : ""}`}>
        <div className="split-list">
          {!showDetail && <div className="cu-in-list">{catchupBlock}</div>}
          {channels ? (
            <ChannelList channels={channels} archived={archived} activeThread={activeThread} activeChannel={currentChannel?.id ?? null}
              variant="column" onOpen={(id) => openThread(id)} onPick={pickChannel} onChanged={channelsChanged}
              onMenu={(c, anchor) => setSheet({ kind: "menu", channel: c, anchor, move: false })} />
          ) : <>
            <button className="primary big new-convo" onClick={() => openThread(null)}>New conversation</button>
            <ul className="session-list">
              {threads.map((t) => (
                <li key={t.id}>
                  <button className={`session${t.id === activeThread ? " active" : ""}`} onClick={() => openThread(t.id)}>
                    <span className="session-title">{t.title}</span>
                    <span className="session-meta"><span>{t.turns} {t.turns === 1 ? "question" : "questions"}</span><When iso={t.updated_at} /></span>
                  </button>
                </li>
              ))}
              {!threads.length && <Empty>No conversations yet.</Empty>}
            </ul>
          </>}
        </div>

        <div className="split-detail">
          <header className={`detail-head${channels ? " has-channels" : ""}`}>
            {!channels && <button className="link back" onClick={() => { viewing.current = null; nextView(); setActiveThread(null); setComposing(false); setTurns([]); setCards([]); setInstructions([]); setFiling(NO_FILING); }}>← Conversations</button>}
            {channels ? (
              <ConvHeader channel={activeThread || newIn ? filing.channel : null} topic={topicLabel}
                mainAgent={activeThread || newIn ? currentChannel?.main_agent ?? null : null} onOpenList={openList}
                onMenu={currentChannel ? (anchor) => setSheet({ kind: "menu", channel: currentChannel, anchor, move: canMove }) : null} />
            ) : <>
              <h2>{threads.find((t) => t.id === activeThread)?.title ?? "New conversation"}</h2>
              <p className="muted small">Every fact carries a trust label. Routine status checks go out on their own; anything
                else waits for your OK.</p>
            </>}
          </header>
          {panel === "models" && <ModelSettings providers={providers} presets={presets} reload={loadProviders}
            chatgpt={chatgpt} loki={loki} />}
          {panel === "memory" && <MemoryPanel />}
          {panel === "reminders" && <RemindersPanel open={reminders} done={doneReminders} onChanged={loadReminders} />}

          <div className="messages-scroll">
            {catchupBlock}
            {focusSession && (
              <p className="note">Including the conversation <b>{focusSession.title}</b> in the evidence.{" "}
                <button className="link" onClick={clearFocus}>Remove</button></p>
            )}
            <ol className="thread">
              {turns.map((t, n) => {
                const turnCards = cards.filter((c) => c.turn_id === t.id);
                const blocked = (t.steps ?? []).filter(isBlocked);
                const newDay = n === 0 || new Date(turns[n - 1].created_at).toDateString() !== new Date(t.created_at).toDateString();
                // The 07:00 plan and 18:00 report are the orchestrator runs the app started: no bubble from the owner; the report
                // reads as its own card.
                const run = automationOf(t.question);
                // Release 3.3: the app's own "What the planner reports" turn holds the planner's words, wrapped as untrusted agent text.
                const report = t.model === "app" && PLANNER_REPORT.test(t.question) ? agentReport(t.answer) : null;
                if (report !== null) {
                  return (
                    <li key={t.id} className="turn">
                      {newDay && <p className="day-divider"><span>{dayLabel(t.created_at)}</span></p>}
                      <p className="small muted app-asked">The app asked: {t.question}</p>
                      <AgentReport agent={PLANNER_REPORT.exec(t.question)![1]} text={report} at={t.created_at} />
                      {/* the Weekly plan card and its outside-action cards were made in this turn */}
                      <Cards cards={turnCards} integrations={integrations} onChange={changeCard} onBatchDone={refresh}
                        onTrack={() => { setPanel("tracker"); loadTracker(); }} onEdit={editCard}
                        onAskAgain={(p) => askAgain(askAgainText(p), viewing.current, p.id)} />
                    </li>
                  );
                }
                return (
                  <li key={t.id} className="turn">
                    {newDay && <p className="day-divider"><span>{dayLabel(t.created_at)}</span></p>}
                    {!run && <div className="owner">
                      <p className="owner-bubble">{t.question}</p>
                      <p className="meta">{me} · {clock(t.created_at)}</p>
                    </div>}
                    <div className={`a${run === "evening_report" ? " evening-report" : ""}`}>
                      {run === "evening_report" ? (
                        <p className="a-meta run-head"><Icon name="moon" size={14} /><b className="grow">Evening report · 18:00</b>
                          <span className="muted">{localDay(t.created_at)}</span></p>
                      ) : run === "weekly_review" ? (
                        <p className="a-meta"><Icon name="chief" size={14} /><b>{orchName()}</b><span className="tag run-tag">Weekly review · Fri 17:00</span>
                          <time className="muted" dateTime={t.created_at}>{clock(t.created_at)}</time></p>
                      ) : run === "morning_plan" ? (
                        <p className="a-meta"><Icon name="chief" size={14} /><b>{orchName()}</b><span className="tag run-tag">Morning plan · 07:00</span>
                          <time className="muted" dateTime={t.created_at}>{clock(t.created_at)}</time></p>
                      ) : (
                        <p className="a-meta"><Icon name="chief" size={14} /><b>{orchName()}</b><time className="muted" dateTime={t.created_at}>{clock(t.created_at)}</time></p>
                      )}
                      {t.engine_notice && <p className="small warn engine-notice" role="status">{t.engine_notice}</p>}
                      {answering && n === turns.length - 1 && !t.answer
                        ? <LiveWork run={live?.run.turnId === t.id ? live.run : null}
                          since={savedSending ? savedSending.startedAt : Date.parse(t.created_at)} />
                        : t.stopped ? <p className="muted turn-stopped">{t.error || STOPPED_TEXT()}</p>
                        : run === "evening_report" ? <ReportAnswer turn={t} open={openLink} agents={agentNames} />
                        : run === "weekly_review" ? (
                          <div className="agent-report">
                            <div className="agent-report-head"><b className="grow">Drafted by {orchName()}; planner not available</b><OrchLabel /></div>
                            <Answer turn={t} open={openLink} />
                            <p className="small muted">Untrusted, like any agent text. It changes no count or stage.</p>
                          </div>
                        ) : t.apollo_purged_at ? <ApolloPurged at={t.apollo_purged_at} />
                        : <><Answer turn={t} open={openLink} /><ApolloResults turn={t} />
                          <OrchPanels panels={t.panels} /><OrchLinks links={t.links} /></>}
                      {run === "evening_report" && (
                        <div className="cu-links">
                          {openBoard && <button type="button" className="link strong" onClick={() => openBoard()}>Open board</button>}
                          {decisions > 0 && <button type="button" className="link strong" onClick={() => openDecisions?.()}>Open Decisions ({decisions})</button>}
                          <button type="button" className="link strong" disabled={busy}
                            onClick={() => ask("Tell me more about today's evening report.", undefined, false, false, true)}>Tell me more</button>
                        </div>
                      )}
                      {(t.invalid_citations?.length ?? 0) > 0 && (
                        <p className="small warn">{t.invalid_citations.length} reference(s) didn't match any record and are
                          marked UNKNOWN.</p>
                      )}
                      {(t.memory_suggestions ?? []).map((m) => (
                        <MemorySuggestion key={m.id} note={m} onDone={(status) => updateTurn(t.id, (x) => ({
                          ...x, memory_suggestions: (x.memory_suggestions ?? []).map((y) => (y.id === m.id ? { ...y, status } : y)) }))} />
                      ))}
                      {!run && n === turns.length - 1 && t.answer && toConfirm > 0 && /reports?\b[^.\n]{0,40}\bdone/i.test(t.answer) && openBoard && (
                        <p className="confirm-note small"><span className="grow">{toConfirm} item{toConfirm === 1 ? " says" : "s say"} “reports done”.
                          Confirm {toConfirm === 1 ? "it" : "them"} on the board.</span>
                          <button type="button" className="link strong" onClick={() => openBoard()}>Board ›</button></p>
                      )}
                      <div className="meta">{t.evidence_count} records checked · {t.usage?.served_by}
                        {t.usage?.input_tokens != null && <> · {t.usage.input_tokens.toLocaleString()} in / {t.usage.output_tokens?.toLocaleString()} out tokens</>}
                        {t.usage?.billing === "subscription" ? <> · your subscription</> : t.usage?.cost_usd != null && <> · ${t.usage.cost_usd.toFixed(4)}</>}
                        {(t.memory_used?.length ?? 0) > 0 && (
                          <details className="memory-used"><summary>{t.memory_used!.length} memory note{t.memory_used!.length > 1 ? "s" : ""} used</summary>
                            <ul>{t.memory_used!.map((m) => <li key={m.id}>{m.content}</li>)}</ul></details>
                        )}
                      </div>
                      {canRate(t) && <OrchRating turnId={t.id} feedback={t.feedback} noNote={!!t.apollo_purged_at}
                        onChange={(f) => updateTurn(t.id, (x) => ({ ...x, feedback: f }))} />}
                    </div>
                    {filingStep(t) && <FiledLine where={filedWhere(t, n)} onMove={n === lastFiled ? openMove : null} />}
                    <Activity steps={t.steps ?? []} at={t.created_at} />
                    {insFor(n).map((i) => <AgentReply key={i.id} ins={i} integrations={integrations} />)}
                    <Cards cards={turnCards} integrations={integrations} onChange={changeCard} onBatchDone={refresh}
                      onTrack={() => { setPanel("tracker"); loadTracker(); }} onEdit={editCard}
                      onAskAgain={(p) => askAgain(askAgainText(p), viewing.current, p.id)} />
                    {blocked.map((s, k) => <BlockedNotice key={k} step={s} />)}
                  </li>
                );
              })}
              {shownSending.map((sending) => (
                <li key={`sending-${sending.id}`} className="turn" ref={sendingRow}>
                  <div className="owner" aria-busy="true">
                    <p className="owner-bubble">{sending.q}</p>
                    <p className="meta">{me} · {clock(new Date(sending.startedAt).toISOString())}</p>
                  </div>
                  <div className="a">
                    <p className="a-meta"><Icon name="chief" size={14} /><b>{orchName()}</b></p>
                    <LiveWork run={live?.askId === sending.id ? live.run : null} since={sending.startedAt} />
                  </div>
                </li>
              ))}
            </ol>
            {looseCards.length > 0 && (
              <Cards cards={looseCards} integrations={integrations} onChange={changeCard} onBatchDone={refresh}
                onTrack={() => { setPanel("tracker"); loadTracker(); }} onEdit={editCard}
                onAskAgain={(p) => askAgain(askAgainText(p), viewing.current, p.id)} />
            )}
            {dueReminders.length > 0 && panel === "none" && (
              <div className="cards-block due-reminders">
                {dueReminders.map((r) => <ReminderCard key={r.id} r={r} onChanged={loadReminders} />)}
              </div>
            )}
            <PendingBubble voice={voice} />
            {held && held.thread === activeThread && (
              <div className="owner voice-pending">
                <p className="owner-bubble">{held.q}</p>
                <p className="meta">Waiting for {orchName()}</p>
              </div>
            )}
            {answering && !turns.length && <p className="muted loki-working" role="status">{orchName()} is working…</p>}
            {!turns.length && !answering && !shownSending.length && providers.length > 0 && (
              <div className="suggestions">
                {SUGGESTIONS.map((s) => <button key={s} disabled={busy} onClick={() => ask(s, undefined, false, false, true)}>{s}</button>)}
              </div>
            )}
          </div>

          {error && <p className="note note-error" role="alert">{error}</p>}
          {stopNote && <p className="note small" role="status">{stopNote}</p>}
          <p className="sr-only" role="status" aria-live="polite">{announce}</p>
          {held && (
            <p className="note note-warn small" role="status">{AUTOMATION_BUSY()}{" "}
              {held.thread !== activeThread && held.thread && <><button className="link strong"
                onClick={() => openThread(held.thread)}>Open its conversation</button>{" · "}</>}
              <button className="link strong" onClick={cancelHeld}>Cancel</button></p>
          )}
          {ranIn && ranIn !== activeThread && (
            <p className="note small" role="status">Your waiting question ran in another conversation.{" "}
              <button className="link strong" onClick={() => { const t = ranIn; setRanIn(null); openThread(t); }}>Open it</button>{" · "}
              <button className="link" onClick={() => setRanIn(null)}>Dismiss</button></p>
          )}
          {providers.length > 0 && (
            <form className="loki-composer" onSubmit={(e) => { e.preventDefault(); if (!waiting) ask(question); }}>
              <UndoBar voice={voice} />
              <VoiceStatus voice={voice} />
              <div className="loki-composer-row">
                <MicButton voice={voice} />
                <textarea ref={input} rows={1} value={voice.phase === "listening" ? voice.words : question} maxLength={4000}
                  disabled={busy} readOnly={voice.phase === "listening"}
                  placeholder={voice.phase === "listening" ? "Listening…" : busy ? `${orchName()} is working…` : `Message ${orchName()}`} aria-label={`Message ${orchName()}`}
                  onChange={(e) => { if (!e.target.value.trim()) prefilled.current = false; setQuestion(e.target.value); }}
                  onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); if (!waiting) ask(question); } }} />
                {runHere ? (
                  <button type="button" className={`primary send stop${stopping ? " stopping" : ""}`} aria-label={stopping ? `Stopping ${orchName()}` : `Stop ${orchName()}`}
                    disabled={stopping} onClick={stopRun}>
                    {stopping ? "Stopping…" : <span className="stop-square" aria-hidden="true" />}</button>
                ) : (
                  <button className="primary send" aria-label={busy ? "Thinking" : "Send"} disabled={waiting || !question.trim()}>
                    <Icon name="send" size={20} /></button>
                )}
              </div>
              <div className="loki-composer-foot">
                <VoiceHint voice={voice} />
                {providers.length > 1 && (
                  <select aria-label="Model" value={providerId} onChange={(e) => setProviderId(e.target.value)}>
                    <option value="">Default model</option>
                    {providers.map((p) => <option key={p.id} value={p.id}>{p.label} · {p.model}</option>)}
                  </select>
                )}
              </div>
              {spent > 0 && <p className="meta">This conversation: ${spent.toFixed(4)}</p>}
            </form>
          )}
        </div>
      </div>

      {sheet?.kind === "list" && channels && (
        <Overlay label="Channels" onClose={() => setSheet(null)} className="ch-sheet">
          <ChannelList channels={channels} archived={archived} activeThread={activeThread} activeChannel={currentChannel?.id ?? null}
            variant="sheet" onOpen={(id) => { setSheet(null); openThread(id); }}
            onPick={(c) => { setSheet(null); pickChannel(c); }} onChanged={channelsChanged}
            onMenu={(c, anchor) => setSheet({ kind: "menu", channel: c, anchor, move: false, fromList: true })} />
        </Overlay>
      )}
      {sheet?.kind === "menu" && (
        <ChannelMenu channel={sheet.channel} anchor={sheet.anchor} onChanged={channelsChanged}
          onClose={() => setSheet(sheet.fromList ? { kind: "list" } : null)}
          onMove={sheet.move && openMove ? openMove : undefined} />
      )}
      {sheet?.kind === "move" && activeThread && channels && (
        <MoveDialog threadId={activeThread} channel={filing.channel} topic={filing.topic} channels={channels}
          onClose={() => setSheet(null)}
          onMoved={(r) => { setFiling({ channel: r.channel, topic: r.topic }); loadChannels(); loadThreads().catch(() => {}); }} />
      )}
    </section>
  );
}
