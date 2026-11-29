import { useEffect, useRef, useState } from "react";
import {
  agentOf, api, ApiError, companyOf, errorText, type EmailPayload, type Integration, type PlanAgent,
  type PlaybookPayload, type Proposal,
} from "./api";
import {
  calendarCardOf, cardTitle, cardWhen, changeRows, guestsSeeLine, inviteLine, NO_EMAIL_LINE, outsideLine, safeLink,
  shareCardLine, shareOf, type CalCard,
} from "./calendarText";
import { emailOf, kindOf, KIND_LABEL, localToday, planOf, playbookOf, weeklyOf } from "./cardText";
import { When } from "./components";
import ConnectCard from "./ConnectCard";
import { PondCard } from "./PondCard";
import { pondApproved } from "./pondText";
import { taintLabel } from "./connectText";
import { currentPerson } from "./personal";
import { Icon } from "./icons";
import { withStepUp } from "./passkey";
import { lineDiff, localDate, localDay, localTime, untilLabel } from "./localtime";
import { SnoozeChip } from "./Snooze";
import { orchName } from "./orchestrator.ts";
import { useVoice } from "./voice";
import { MicButton } from "./VoiceParts";
import { cardVenture, planAgentNames, planEdits, planKey, planScope, planShared, staleLine } from "./ventureText";
import { VenturePick } from "./VenturePick";
import { dayWithYear, errorVenture, weeklyEditProblem, WEEKLY_ITEMS_MAX } from "./weekText";

/** One card: something the orchestrator wants to do that needs the owner's OK. Approve is one tap in the signed-in session.
 * Release 3 kinds: agent_message (an instruction to an agent), email_send (an email from one of the owner's accounts; a
 * tainted one needs a second tap), playbook (an agent's standing daily work), morning_plan (today's changes, per agent),
 * and cards snoozed past their 24 hours ("Expired: ask again"). Release 3.3: weekly_plan (next week's plan per venture,
 * approving sends nothing). Everything shown is text, never HTML. */
/** Release 3.1 (Task 8 review M-9): a card from a Chat tag names what was read ("Chat (Claude)") in its payload. A
 * weekly plan's outside cards carry raw labels there: each is put in words (Release 3.8: the calendar, never a uuid). */
const taintDetail = (p: Proposal): string | null => {
  const d = p.payload?.taint_detail;
  return Array.isArray(d) && d.length ? d.filter((x): x is string => typeof x === "string").map((x) => taintLabel(x, currentPerson())).join(", ") : null;
};

const SNOOZE_NOTE = "It leaves Decisions until then.";
const CONFIRM_ARM_MS = 600;
const CONFIRM_LAPSE_MS = 30_000;
const PLAN_ITEMS_MAX = 10;   // per agent (uacc.daily_runs)
const PLAN_ITEM_CHARS = 500;

export interface CardActions {
  onChange: (p: Proposal) => void;
  onTrack?: (taskId: string) => void;
  /** Ask the orchestrator for a fresh card for the same thing (an "Expired: ask again" card), in the card's conversation. */
  onAskAgain?: (p: Proposal) => void;
  /** Put a starter into the orchestrator's text box (Edit on an email or playbook card). */
  onEdit?: (text: string, p: Proposal) => void;
}

type Approve = (body?: Record<string, unknown>) => Promise<Record<string, unknown>>;

export default function ProposalCard({ p, integrations, onChange, onTrack, onAskAgain, onEdit, note, snooze: canSnooze = true }: {
  p: Proposal; integrations: Integration[];
  /** false: no Snooze chip (inline Chat cards, Figma 60:7522; Snooze stays in Decisions). */
  snooze?: boolean;
  /** A line under an open card (Chat: why it waits for a busy or unreachable agent). */
  note?: React.ReactNode;
} & CardActions) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pastExpiry, setPastExpiry] = useState(false);
  const [result, setResult] = useState<Record<string, unknown> | null>(null);
  const kind = kindOf(p);
  const path = (action: string) => `/api/v2/proposals/${encodeURIComponent(p.id)}/${action}`;

  /** Approve with the kind's body. A refusal leaves the card open; the caller decides what a 409 means. */
  const approve: Approve = async (body = {}) => {
    if (!p.nonce) throw new Error("closed");
    const r = await api.post<Record<string, unknown>>(path("approve"), { nonce: p.nonce, ...body });
    setResult(r);
    onChange({ ...p, status: "approved", task_id: typeof r.task_id === "string" ? r.task_id : null, nonce: null });
    return r;
  };

  async function run(fn: () => Promise<unknown>, fail: string) {
    setBusy(true);
    setError(null);
    try { await fn(); } catch (e) { setError(errorText(e, fail)); } finally { setBusy(false); }
  }
  const dismiss = (fail = "Couldn't dismiss.") => run(async () => {
    if (!p.nonce) return;
    await api.post(path("dismiss"), { nonce: p.nonce });
    onChange({ ...p, status: "dismissed", nonce: null });
  }, fail);
  const snooze = async (until: string) => {
    const r = await api.post<{ snoozed_until: string; past_expiry: boolean; card: Proposal }>(path("snooze"), { until });
    setPastExpiry(r.past_expiry);
    onChange({ ...p, ...r.card, reason: p.reason, taint_source: p.taint_source, thread_id: p.thread_id, effect: p.effect });
  };
  const clear = () => run(async () => {
    await api.post(path("clear"));
    onChange({ ...p, status: "dismissed", ask_again: false, label: "Cleared", nonce: null });
  }, "Couldn't clear the card.");

  // Release 3.4: a Connect card has its own key step; the generic Approve never applies to it.
  if (kind === "connect") return <ConnectCard p={p} onChange={onChange} inline />;

  // --- decided or closed -------------------------------------------------------------------------------------
  if (p.status === "approved") return <Approved p={p} kind={kind} integrations={integrations} result={result} onTrack={onTrack} />;
  if (p.ask_again) {
    return (
      <div className="card-expired">
        <div className="card-expired-top"><span className="expired-pill">{p.label ?? "Expired: ask again"}</span>
          <span className="small muted">Snoozed past 24 h</span></div>
        <p className="eyebrow muted-eyebrow">{eyebrowOf(p, integrations)}</p>
        <h3>{titleOf(p, integrations)}</h3>
        <p className="small muted">Cards expire after 24 hours, so this one can't be used. {orchName()} makes a fresh card with
          today's details.</p>
        <div className="card-actions">
          {onAskAgain && <button className="primary" disabled={busy} onClick={() => onAskAgain(p)}>Ask again</button>}
          <button className="link strong" disabled={busy} onClick={clear}>Clear</button>
        </div>
        {error && <p className="note note-error small" role="alert">{error}</p>}
      </div>
    );
  }
  if (p.status !== "proposed" && kind === "weekly_plan") return <WeeklyClosed p={p} />;
  if (p.status !== "proposed") {
    // A card snoozed past its expiry and then cleared comes back from the server as dismissed: word it neutrally.
    const cleared = p.label === "Cleared" || (p.status === "dismissed" && !!p.snoozed_until && Date.parse(p.snoozed_until) >= Date.parse(p.expires_at));
    // Release 3.8: a calendar card writes or shares, it sends nothing
    const nothing = kind === "calendar_event" ? "Nothing was written to your calendar."
      : kind === "calendar_share" ? "Your calendar was not shared."
      : kind === "pond_agent" || kind === "pond_skill" ? "Nothing was created or changed." : "Nothing was sent.";
    const why = p.label === "Replaced" ? "Closed: you sent an edited message instead. Nothing was sent from this card."
      : cleared ? `Cleared. ${nothing}`
      : p.status === "dismissed" ? (kind === "morning_plan" ? "Skipped. Nothing was sent to the agents." : `You said no. ${nothing}`)
      : p.status === "expired" ? `Expired after 24 hours. ${nothing}`
      : `Not allowed: ${p.refusal_reason ?? "refused"}. ${nothing}`;
    return (
      <div className="card-closed">
        <p className="small"><b>{titleOf(p, integrations)}</b>{kind === "agent_message" && <> · to {agentOf(p, integrations).agent}</>}</p>
        <p className="small muted">{why}</p>
      </div>
    );
  }

  // --- open ----------------------------------------------------------------------------------------------------
  const head = (icon?: React.ReactNode) => (
    <div className="card-top">
      <p className="eyebrow card-eyebrow">{icon}{eyebrowOf(p, integrations)}</p>
      <SnoozeChip note={SNOOZE_NOTE} onPick={snooze}
        label={p.snoozed && p.snoozed_until ? `Snoozed until ${untilLabel(p.snoozed_until, Date.now())}` : "Snooze"} />
    </div>
  );
  const notes = <>
    {pastExpiry && <p className="note note-warn small" role="status">This card expires before then, so it comes back as
      "Expired: ask again" and {orchName()} makes a fresh one.</p>}
    {error && <p className="note note-error small" role="alert">{error}</p>}
  </>;

  if (kind === "email_send") {
    return <EmailCard p={p} head={head()} busy={busy} setBusy={setBusy} setError={setError} approve={approve}
      dismiss={() => dismiss()} onEdit={onEdit} notes={notes} />;
  }
  if (kind === "calendar_event") {
    return <CalendarEventCard p={p} head={head(<Icon name="calendar" size={14} />)} busy={busy} setBusy={setBusy}
      setError={setError} approve={approve} dismiss={() => dismiss()} notes={notes} />;
  }
  if (kind === "calendar_share") {
    return <CalendarShareCard p={p} head={head(<Icon name="calendar" size={14} />)} busy={busy} setBusy={setBusy}
      setError={setError} approve={approve} dismiss={() => dismiss()} notes={notes} />;
  }
  if (kind === "playbook") {
    const pb = playbookOf(p);
    return (
      <div className="proposal">
        {head(<Icon name="playbook" size={14} />)}
        <h3>{titleOf(p, integrations)}</h3>
        {pb ? <PlaybookBody pb={pb} reason={p.reason} /> : <p className="small bad">This card's details are missing, so it can't be approved.</p>}
        <p className="small muted">A change later needs your OK again.</p>
        <div className="card-actions">
          <button className="primary big" disabled={busy || !pb} onClick={() => run(approve, "Couldn't approve. The playbook did not change.")}>
            {busy ? "Approving…" : "Approve"}</button>
          {onEdit && pb && <button className="big no" disabled={busy}
            onClick={() => onEdit(`Change ${pb.agent}'s playbook draft (card ${p.id}): `, p)}>Edit</button>}
          <button className="big no" disabled={busy} onClick={() => dismiss()}>No</button>
        </div>
        {notes}
      </div>
    );
  }
  if (kind === "pond_agent" || kind === "pond_skill") {  // Release 3.9 Task 10
    return <PondCard p={p} head={head(<Icon name={kind === "pond_skill" ? "playbook" : "plus"} size={14} />)} busy={busy}
      setBusy={setBusy} setError={setError} approve={approve} dismiss={() => dismiss()} onEdit={onEdit} notes={notes} />;
  }
  if (kind === "weekly_plan") {
    return <WeeklyCard p={p} busy={busy} setBusy={setBusy} setError={setError} approve={approve}
      skip={() => dismiss("Couldn't skip the weekly plan.")} notes={notes} />;
  }
  if (kind === "morning_plan") {
    return <PlanCard p={p} head={head(<Icon name="sun" size={14} />)} integrations={integrations} busy={busy}
      run={run} approve={approve} skip={() => dismiss("Couldn't skip the plan.")} notes={notes} />;
  }

  const { agent, company } = agentOf(p, integrations);
  // Release 3.7 (spec Part 1): a shared agent's card says which venture its task is for, and the owner can change it.
  const choice = cardVenture(p);
  const ventureOf = (c: Proposal) => ({ venture_id: c.venture_id ?? null, venture_title: c.venture_title ?? null,
    venture_options: c.venture_options ?? [] });
  const pickVenture = (id: string | null) => run(async () => {
    if (!p.nonce) return;
    const r = await api.patch<{ card: Proposal }>(path("venture"), { nonce: p.nonce, venture_id: id });
    onChange({ ...p, ...ventureOf(r.card) });
  }, "Couldn't change the venture. The card is unchanged.");
  /** Approval refused (Review Focus 2: the agent left the card's venture): the card shows the agent's ventures now. */
  const approveMessage = () => run(async () => {
    try { await approve(); } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        try { onChange({ ...p, ...ventureOf(await api.get<Proposal>(`/api/v2/proposals/${encodeURIComponent(p.id)}`)) }); } catch { /* the message still shows */ }
      }
      throw e;
    }
  }, "Couldn't approve. Nothing was sent.");
  return (
    <div className="proposal">
      <div className="card-top">
        <p className="eyebrow card-eyebrow">To {agent}{company && <> · {company}</>}</p>
        {canSnooze && <SnoozeChip note={SNOOZE_NOTE} onPick={snooze}
          label={p.snoozed && p.snoozed_until ? `Snoozed until ${untilLabel(p.snoozed_until, Date.now())}` : "Snooze"} />}
      </div>
      {choice && (
        <div className="card-venture">
          <VenturePick prefix="For" label={choice.label} heading={`${agent}'s venture`} choices={choice.choices}
            current={p.venture_id ?? null} disabled={busy || !p.nonce} onPick={pickVenture}
            className={choice.stale ? "venture-stale" : ""} foot="Shared: counted on its own line, in no venture" />
          {choice.stale && <p className="note note-warn small" role="status">{staleLine(agent, choice.label)}</p>}
        </div>
      )}
      <h3>{p.title}</h3>
      <blockquote className="excerpt card-message">{p.instructions}</blockquote>
      {(p.reason || p.rationale) && (
        <p className="card-reason"><Icon name="out" size={14} /><span>{p.reason ?? p.rationale}</span></p>
      )}
      {p.taint_source && (
        <p className="card-suggested"><Icon name="alert" size={14} /><span>Suggested after reading: {taintDetail(p) ?? taintLabel(p.taint_source, currentPerson())}</span></p>
      )}
      {!p.taint_source && p.from_agent_content && !p.effect && (
        <p className="card-suggested"><Icon name="alert" size={14} /><span>Based partly on text written by agents or other people</span></p>
      )}
      <div className="card-actions">
        <button className="primary big" disabled={busy || !p.nonce || !!choice?.stale} onClick={approveMessage}>
          {busy ? "Sending…" : "Approve"}</button>
        {/* A card from a Chat tag: Edit puts the tag and the words back in the owner's composer to change and send again. */}
        {onEdit && p.chat_conversation_id && <button className="big no" disabled={busy}
          onClick={() => onEdit(`@${agent.toLowerCase()} ${p.instructions}`, p)}>Edit</button>}
        <button className="big no" disabled={busy || !p.nonce} onClick={() => dismiss()}>No</button>
      </div>
      {note}
      {notes}
    </div>
  );
}

// --- names ---------------------------------------------------------------------------------------------------

function eyebrowOf(p: Proposal, integrations: Integration[]): string {
  const kind = kindOf(p);
  if (kind === "email_send") { const e = emailOf(p); return e ? `Send email · from ${e.account_address}` : "Send email"; }
  if (kind === "morning_plan") return "Morning plan · 07:00";
  if (kind === "weekly_plan") return "Weekly plan · Fri 17:00";
  if (kind === "calendar_event") {
    const c = calendarCardOf(p.payload);
    return c?.op === "change" ? "Change calendar event" : "Add to calendar";
  }
  if (kind === "calendar_share") return "Share your calendar";
  if (kind === "pond_agent") return `Pond agent · drafted by ${orchName()}`;
  if (kind === "pond_skill") return `Skill · drafted by ${orchName()}`;
  if (kind === "playbook") {
    const pb = playbookOf(p);
    const company = pb ? companyOf(pb.integration_id, integrations) : "";
    return pb ? `Playbook · ${pb.agent}${company ? ` · ${company}` : ""}` : "Playbook";
  }
  const { agent, company } = agentOf(p, integrations);
  return `${KIND_LABEL[kind] ?? "Card"} · ${agent}${company ? ` · ${company}` : ""}`;
}

function titleOf(p: Proposal, integrations: Integration[]): string {
  const kind = kindOf(p);
  if (kind === "email_send") return emailOf(p)?.subject || "(no subject)";
  if (kind === "playbook") {
    const pb = playbookOf(p);
    if (pb) return pb.previous_text === null ? `Approve ${pb.agent}'s normal day` : `Change ${pb.agent}'s normal day`;
  }
  if (kind === "morning_plan") {
    const plan = planOf(p);
    if (plan) return `Today's changes for ${plan.agents.length} agent${plan.agents.length === 1 ? "" : "s"}`;
  }
  if (kind === "calendar_event") {
    const c = calendarCardOf(p.payload);
    if (c) return cardTitle(c.op === "add" ? c.title : c.before.title);
  }
  if (kind === "calendar_share") {
    const s = shareOf(p.payload);
    if (s) return shareCardLine(s.agent, false);
  }
  void integrations;
  return p.title;
}

// --- approved ------------------------------------------------------------------------------------------------

interface SendState { state: string; error: string | null }
const SEND_WORDS: Record<string, string> = {
  queued: "Approved · sending", sending: "Approved · sending", sent: "Sent", failed: "Not sent",
  uncertain: "Sending uncertain", refused: "Not sent",
};

function Approved({ p, kind, integrations, result, onTrack }: {
  p: Proposal; kind: string; integrations: Integration[]; result: Record<string, unknown> | null; onTrack?: (id: string) => void;
}) {
  const sendId = typeof result?.send_id === "string" ? result.send_id : null;
  const [send, setSend] = useState<SendState | null>(null);
  const tries = useRef(0);
  const isEmail = kind === "email_send";
  // The send's state: by its id right after approving, else (after a reload) by the card. Every 2 s for a minute,
  // then every 10 s for 10 more minutes while it is still queued or sending.
  useEffect(() => {
    if (!isEmail) return;
    let stop = false;
    let timer: number | undefined;
    const url = sendId ? `/api/v2/mail/sends/${encodeURIComponent(sendId)}`
      : `/api/v2/mail/sends?proposal_id=${encodeURIComponent(p.id)}`;
    const tick = async () => {
      try {
        const s = await api.get<SendState>(url);
        if (stop) return;
        setSend(s);
        if (s.state !== "queued" && s.state !== "sending") return;
      } catch (e) {
        if (e instanceof ApiError && e.status === 404) return;  // no send recorded for this card
      }
      tries.current += 1;
      if (!stop && tries.current < 90) timer = window.setTimeout(tick, tries.current < 30 ? 2000 : 10000);
    };
    tick();
    return () => { stop = true; window.clearTimeout(timer); };
  }, [isEmail, sendId, p.id]);

  let status: string, detail: string = p.title;
  let link: string | null = null;
  let open: { label: string; hash: string } | null = null;  // Release 3.9: where an approved Pond card's result is
  if (kind === "calendar_event") {
    const c = calendarCardOf(p.payload);
    const ev = result?.event as { html_link?: unknown } | undefined;
    link = safeLink(typeof ev?.html_link === "string" ? ev.html_link : null);
    status = result?.existing === true
      ? (c?.op === "change" ? "Already changed in your calendar" : "Already in your calendar") + " · nothing new was written"
      : c?.op === "change" ? "Changed in your calendar" : "Added to your calendar";
    detail = c ? calendarDetail(c) : p.title;
  } else if (kind === "calendar_share") {
    const agent = typeof result?.agent === "string" ? result.agent : shareOf(p.payload)?.agent ?? "The agent";
    status = `Approved · ${agent} can see your calendar`;
    detail = "Read only. Turn it off in Settings → Calendar.";
  } else if (kind === "email_send") {
    const e = emailOf(p);
    status = send ? (SEND_WORDS[send.state] ?? send.state) : sendId ? "Approved · sending" : "Approved";
    detail = `${e ? `From ${e.account_address} to ${[...e.to, ...e.cc, ...e.bcc].length} recipient(s)` : p.title}`
      + (send?.error ? ` · ${send.error}` : "");
  } else if (kind === "playbook") {
    const pb = playbookOf(p);
    status = "Approved · active from today";
    detail = `${pb?.agent ?? "The agent"}'s playbook${typeof result?.version === "number" ? `, version ${result.version}` : ""}`;
  } else if (kind === "pond_agent" || kind === "pond_skill") {
    const done = pondApproved(p, result);
    status = done.status;
    detail = done.detail;
    open = done.open;
  } else if (kind === "weekly_plan") {
    return <WeeklyApproved p={p} result={result} />;
  } else if (kind === "morning_plan") {
    const sent = Array.isArray(result?.agents) ? (result.agents as { agent?: string }[]).map((a) => a.agent).filter(Boolean) : [];
    status = sent.length ? `Approved · sent to ${sent.join(", ")}` : "Approved · sent to the agents";
  } else {
    status = `Approved · sent to ${agentOf(p, integrations).agent}`;
  }
  const bad = send && ["failed", "refused", "uncertain"].includes(send.state);
  return (
    <div className={`card-approved${bad ? " card-approved-bad" : ""}`}>
      {bad ? <Icon name="alert" size={18} /> : <Icon name="checkOk" size={18} />}
      <div className="grow">
        <p className="card-approved-status">{status}</p>
        <p className="small muted">{detail}{p.decided_at && <> · <When iso={p.decided_at} /></>}</p>
        {link && <a className="cal-card-open" href={link} target="_blank" rel="noreferrer">Open in Google Calendar <Icon name="ext" size={14} /></a>}
        {open && <button type="button" className="link strong" onClick={() => { location.hash = open.hash; }}>{open.label}</button>}
      </div>
      {onTrack && p.task_id && <button className="link strong" onClick={() => onTrack(p.task_id!)}>Track</button>}
    </div>
  );
}

// --- email Send ----------------------------------------------------------------------------------------------

const isNew = (e: EmailPayload, addr: string) => e.new_addresses.some((a) => a.toLowerCase() === addr.toLowerCase());
const confirmRequired = (e: unknown) => e instanceof ApiError && e.status === 409 && typeof e.detail === "object"
  && e.detail !== null && (e.detail as { confirm_required?: unknown }).confirm_required === true;

function EmailCard({ p, head, busy, setBusy, setError, approve, dismiss, onEdit, notes }: {
  p: Proposal; head: React.ReactNode; busy: boolean; setBusy: (b: boolean) => void; setError: (e: string | null) => void;
  approve: Approve; dismiss: () => void; onEdit?: CardActions["onEdit"]; notes: React.ReactNode;
}) {
  const e = emailOf(p);
  const [confirming, setConfirming] = useState(false);
  // The second tap is armed only after a pause (a double-click must not pass it) and lapses after 30 s.
  const [armed, setArmed] = useState(false);
  useEffect(() => {
    setArmed(false);
    if (!confirming) return;
    const arm = window.setTimeout(() => setArmed(true), CONFIRM_ARM_MS);
    const lapse = window.setTimeout(() => setConfirming(false), CONFIRM_LAPSE_MS);
    return () => { window.clearTimeout(arm); window.clearTimeout(lapse); };
  }, [confirming]);
  // The card changed underneath (decided elsewhere, a new nonce, different contents): ask for the first tap again.
  const sig = `${p.status}|${p.nonce}|${JSON.stringify(p.payload ?? {})}`;
  useEffect(() => { setConfirming(false); }, [sig]);
  const total = e ? e.to.length + e.cc.length + e.bcc.length : 0;

  async function send(confirm: boolean) {
    setBusy(true);
    setError(null);
    try {
      await approve(confirm ? { confirm: true } : {});
    } catch (ex) {
      // A tainted card: the server wants a second, deliberate tap. Nothing was sent.
      if (!confirm && confirmRequired(ex)) setConfirming(true);
      else setError(errorText(ex, "Couldn't send. Nothing was sent."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={`proposal email-card${confirming ? " confirming" : ""}`}>
      {head}
      <h3>{e ? e.subject || "(no subject)" : p.title}</h3>
      {e ? <>
        <dl className="email-rcpt">
          {(["to", "cc", "bcc"] as const).map((f) => e[f].length > 0 && (
            <div key={f} className="email-rcpt-row">
              <dt>{f === "to" ? "To" : f === "cc" ? "Cc" : "Bcc"}</dt>
              <dd>{e[f].map((a) => (
                <span key={a} className="email-addr"><span className="email-addr-text">{a}</span>
                  {isNew(e, a) && <span className="new-addr">New address</span>}</span>
              ))}</dd>
            </div>
          ))}
        </dl>
        <div className="email-body">{e.body}</div>
        {e.tainted && (
          <p className="card-suggested email-taint"><Icon name="alert" size={14} />
            <span>Written after reading an email: check the recipients</span></p>
        )}
        <p className="card-reason"><Icon name="mail" size={14} /><span>Leaves the company: email</span></p>
      </> : <p className="small bad">This card's details are missing, so it can't be sent.</p>}
      {confirming ? <>
        <p className="small confirm-line">Checked all {total} recipient{total === 1 ? "" : "s"}? Tap again to send.</p>
        <div className="card-actions">
          <button className="primary big" disabled={busy || !armed} onClick={() => send(true)}>{busy ? "Sending…" : "Tap again to send"}</button>
          <button className="big no wide-no" disabled={busy} onClick={() => setConfirming(false)}>Cancel</button>
        </div>
      </> : (
        <div className="card-actions">
          <button className="primary big" disabled={busy || !e || !p.nonce} onClick={() => send(false)}>{busy ? "Sending…" : "Send"}</button>
          {onEdit && <button className="big no" disabled={busy} onClick={() => onEdit(`Change the email on card ${p.id}: `, p)}>Edit</button>}
          <button className="big no" disabled={busy || !p.nonce} onClick={dismiss}>No</button>
        </div>
      )}
      {notes}
    </div>
  );
}

// --- calendar (release 3.8) ----------------------------------------------------------------------------------

/** "Lunch with Ana · Wed 18 Nov, 12:00–13:00" (add) or the event's title and what changes (change). */
function calendarDetail(c: CalCard): string {
  if (c.op === "add") return `${cardTitle(c.title)} · ${cardWhen(c.start, c.end, c.all_day)}`;
  const rows = changeRows(c);
  return `${cardTitle(c.before.title)}${rows.length ? ` · ${rows.map((r) => r.label.toLowerCase()).join(", ")} changed` : ""}`;
}

/** The second tap: armed after a pause (a double-click must not pass it), lapsing after 30 s, and asked again when the
 * card changes underneath. `message` is the server's own words for what to check. */
function useSecondTap(p: Proposal) {
  const [message, setMessage] = useState<string | null>(null);
  const [armed, setArmed] = useState(false);
  useEffect(() => {
    setArmed(false);
    if (message === null) return;
    const arm = window.setTimeout(() => setArmed(true), CONFIRM_ARM_MS);
    const lapse = window.setTimeout(() => setMessage(null), CONFIRM_LAPSE_MS);
    return () => { window.clearTimeout(arm); window.clearTimeout(lapse); };
  }, [message]);
  const sig = `${p.status}|${p.nonce}|${JSON.stringify(p.payload ?? {})}`;
  useEffect(() => { setMessage(null); }, [sig]);
  return { message, armed, ask: (m: string) => setMessage(m), cancel: () => setMessage(null) };
}

const confirmMessage = (e: unknown, fallback: string) => {
  const d = e instanceof ApiError ? e.detail : null;
  const m = typeof d === "object" && d !== null ? (d as { message?: unknown }).message : null;
  return typeof m === "string" && m ? m : fallback;
};

/** Suggested after reading (the card's taint source in words), or, for a card the server counts as tainted without
 * one, that it was written after reading outside text. */
function CalendarTaint({ p, tainted }: { p: Proposal; tainted: boolean }) {
  if (p.taint_source) {
    return <p className="card-suggested"><Icon name="alert" size={14} /><span>Suggested after reading: {taintDetail(p) ?? taintLabel(p.taint_source, currentPerson())}</span></p>;
  }
  if (!tainted) return null;
  return <p className="card-suggested"><Icon name="alert" size={14} /><span>Written after reading outside text: check the details</span></p>;
}

interface CalCardProps {
  p: Proposal; head: React.ReactNode; busy: boolean; setBusy: (b: boolean) => void; setError: (e: string | null) => void;
  approve: Approve; dismiss: () => void; notes: React.ReactNode;
}

/** Add to or change the owner's own Google Calendar: exactly what will be written, as text. A tainted card needs a second
 * tap (the server's 409 confirm_required); a refusal (the event changed, Google access ended, Google refused) shows the
 * server's words and the card stays open. */
function CalendarEventCard({ p, head, busy, setBusy, setError, approve, dismiss, notes }: CalCardProps) {
  const c = calendarCardOf(p.payload);
  const tap = useSecondTap(p);
  const verb = c?.op === "change" ? "change" : "add";

  async function write(confirm: boolean) {
    setBusy(true);
    setError(null);
    try {
      await approve(confirm ? { confirm: true } : {});
    } catch (ex) {
      if (!confirm && confirmRequired(ex)) tap.ask(confirmMessage(ex, "Written after reading outside text: check the details, then confirm"));
      else { tap.cancel(); setError(errorText(ex, "Couldn't write to your calendar. Nothing was changed.")); }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={`proposal cal-card${tap.message !== null ? " confirming" : ""}`}>
      {head}
      {!c ? <>
        <h3>{p.title}</h3>
        <p className="small bad">This card's details are missing, so it can't be approved.</p>
      </> : c.op === "add" ? <>
        <h3>{cardTitle(c.title)}</h3>
        <dl className="email-rcpt cal-card-fields">
          <div className="email-rcpt-row"><dt>When</dt><dd>{cardWhen(c.start, c.end, c.all_day)}</dd></div>
          {c.location.trim() && <div className="email-rcpt-row"><dt>Where</dt><dd className="cal-card-text">{c.location}</dd></div>}
          {c.notes.trim() && <div className="email-rcpt-row"><dt>Notes</dt><dd className="cal-card-text cal-card-notes">{c.notes}</dd></div>}
          {c.guests.length > 0 && <div className="email-rcpt-row"><dt>Guests</dt>
            <dd>{c.guests.map((g) => <span key={g} className="email-addr"><span className="email-addr-text">{g}</span></span>)}</dd></div>}
        </dl>
        {c.guests.length > 0 && <p className={c.email_guests ? "card-suggested cal-card-invite" : "small muted"}>
          {c.email_guests && <Icon name="mail" size={14} />}<span>{c.email_guests ? inviteLine(c.guests) : NO_EMAIL_LINE}</span></p>}
      </> : <>
        <h3>{cardTitle(c.before.title)}</h3>
        {!changeRows(c).some((r) => r.label === "When") && c.before.start && (
          <p className="small muted">{cardWhen(c.before.start, c.before.end, c.before.all_day === true)}</p>)}
        {changeRows(c).length ? (
          <dl className="email-rcpt cal-card-fields cal-change">
            {changeRows(c).map((r) => (
              <div key={r.label} className="email-rcpt-row cal-change-row"><dt>{r.label}</dt>
                <dd><span className={`cal-before${r.beforeEmpty ? " cal-placeholder" : ""}`}><span className="sr-only">Before: </span>{r.before}</span>
                  <span className={`cal-after${r.afterEmpty ? " cal-placeholder" : ""}`}><span aria-hidden>→ </span><span className="sr-only">After: </span>{r.after}</span></dd></div>
            ))}
          </dl>
        ) : <p className="small muted">This card changes nothing.</p>}
        <p className="small muted">Nobody is emailed.</p>
      </>}
      {c?.seen_by_guests && <p className="card-reason"><Icon name="out" size={14} /><span>{guestsSeeLine(c.op)}</span></p>}
      <CalendarTaint p={p} tainted={c?.tainted ?? true} />
      {tap.message !== null ? <>
        <p className="small confirm-line">{tap.message}</p>
        <div className="card-actions">
          <button className="primary big" disabled={busy || !tap.armed} onClick={() => write(true)}>
            {busy ? "Writing…" : verb === "add" ? "Tap again to add" : "Tap again to change"}</button>
          <button className="big no wide-no" disabled={busy} onClick={tap.cancel}>Cancel</button>
        </div>
      </> : (
        <div className="card-actions">
          <button className="primary big" disabled={busy || !c || !p.nonce} onClick={() => write(false)}>
            {busy ? "Writing…" : verb === "add" ? "Add to calendar" : "Change event"}</button>
          <button className="big no" disabled={busy || !p.nonce} onClick={dismiss}>No</button>
        </div>
      )}
      {notes}
    </div>
  );
}

/** Let one agent see the owner's calendar (read only). An agent hosted outside Pond says so and, like a card asked after
 * reading outside text, takes a second tap (the server's 409 confirm_required); an outside agent then asks for the
 * passkey. */
function CalendarShareCard({ p, head, busy, setBusy, setError, approve, dismiss, notes }: CalCardProps) {
  const s = shareOf(p.payload);
  const tap = useSecondTap(p);

  async function allow(confirm: boolean) {
    setBusy(true);
    setError(null);
    try {
      await (confirm ? withStepUp(() => approve({ confirm: true })) : approve({}));
    } catch (ex) {
      if (!confirm && confirmRequired(ex)) tap.ask(confirmMessage(ex, `Check that you want ${s?.agent ?? "this agent"} to see your calendar, then confirm`));
      else { tap.cancel(); setError(errorText(ex, "Couldn't share your calendar. Nothing was changed.")); }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={`proposal cal-card${tap.message !== null ? " confirming" : ""}`}>
      {head}
      {s ? <>
        <h3>{shareCardLine(s.agent, false)}</h3>
        <p className="small muted">{s.agent} could read your events: titles, times, places, notes and guests. It can't change
          them. You can turn this off in Settings → Calendar.</p>
        {s.outside && <p className="card-suggested"><Icon name="extMuted" size={14} /><span>{outsideLine(s.agent)}</span></p>}
      </> : <>
        <h3>{p.title}</h3>
        <p className="small bad">This card's details are missing, so it can't be approved.</p>
      </>}
      <CalendarTaint p={p} tainted={s?.tainted ?? true} />
      {tap.message !== null ? <>
        {/* An outside agent's confirm message is the warning already on the card: say what the tap does instead. */}
        <p className="small confirm-line">{s && tap.message === outsideLine(s.agent) ? `Tap again to let ${s.agent} see your calendar.` : tap.message}</p>
        {s?.outside && <p className="small muted">Asks for your passkey.</p>}
        <div className="card-actions">
          <button className="primary big" disabled={busy || !tap.armed} onClick={() => allow(true)}>
            {busy ? "Sharing…" : "Tap again to share"}</button>
          <button className="big no wide-no" disabled={busy} onClick={tap.cancel}>Cancel</button>
        </div>
      </> : (
        <div className="card-actions">
          <button className="primary big" disabled={busy || !s || !p.nonce} onClick={() => allow(false)}>
            {busy ? "Sharing…" : `Let ${s?.agent ?? "them"} see it`}</button>
          <button className="big no" disabled={busy || !p.nonce} onClick={dismiss}>No</button>
        </div>
      )}
      {notes}
    </div>
  );
}

// --- playbook ------------------------------------------------------------------------------------------------

function PlaybookBody({ pb, reason }: { pb: PlaybookPayload; reason?: string | null }) {
  const diff = pb.previous_text === null ? null : lineDiff(pb.previous_text, pb.text);
  return <>
    <p className="small muted">{reason ? `${reason}. ` : ""}{pb.base_version === null ? "Version 1." : `Replaces version ${pb.base_version}.`}</p>
    {diff ? (
      <div className="playbook-text playbook-diff" aria-label="Changes to the playbook">
        {diff.map((l, n) => (
          <p key={n} className={`diff-${l.op}`}><span className="diff-mark" aria-hidden>{l.op === "add" ? "+" : l.op === "del" ? "−" : " "}</span>
            <span className="sr-only">{l.op === "add" ? "Added: " : l.op === "del" ? "Removed: " : ""}</span>{l.text || " "}</p>
        ))}
      </div>
    ) : <div className="playbook-text">{pb.text}</div>}
  </>;
}

// --- morning plan --------------------------------------------------------------------------------------------

function PlanCard({ p, head, integrations, busy, run, approve, skip, notes }: {
  p: Proposal; head: React.ReactNode; integrations: Integration[]; busy: boolean;
  run: (fn: () => Promise<unknown>, fail: string) => Promise<void>; approve: Approve; skip: () => void; notes: React.ReactNode;
}) {
  const plan = planOf(p);
  const [edits, setEdits] = useState<Record<string, string[]>>({});
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [editErr, setEditErr] = useState<string | null>(null);
  if (!plan) {
    return <div className="proposal">{head}<h3>{p.title}</h3>
      <p className="small bad">This card's details are missing, so it can't be approved.</p>
      <div className="card-actions"><button className="big no" disabled={busy} onClick={skip}>Skip</button></div>{notes}</div>;
  }
  const stale = plan.date !== localToday();
  const edited = Object.keys(edits).length > 0;
  // Release 3.7 Task 5: entries are keyed by agent and venture (a shared agent has one per venture)
  const itemsOf = (a: PlanAgent) => edits[planKey(a)] ?? a.diff_items.map((i) => i.text);
  // An item still worded as on the card keeps its weekly link when approved (uacc.daily_runs.approve_plan).
  const linkOf = (a: PlanAgent, text: string) => a.diff_items.find((i) => i.text === text)?.weekly ?? null;
  const linked = plan.agents.some((a) => a.diff_items.some((i) => i.weekly));
  const startEdit = (a: PlanAgent) => { setEditing(planKey(a)); setDraft(itemsOf(a).join("\n")); };
  const saveEdit = (a: PlanAgent) => {
    const items = draft.split("\n").map((s) => s.trim()).filter(Boolean);
    if (items.length > PLAN_ITEMS_MAX) { setEditErr(`Up to ${PLAN_ITEMS_MAX} items for ${a.agent}; this has ${items.length}.`); return; }
    const long = items.findIndex((t) => t.length > PLAN_ITEM_CHARS);
    if (long >= 0) { setEditErr(`Line ${long + 1} is ${items[long].length} characters; keep each item under ${PLAN_ITEM_CHARS}.`); return; }
    setEditErr(null);
    setEdits((e) => ({ ...e, [planKey(a)]: items }));
    setEditing(null);
  };
  const agentCount = planAgentNames(plan.agents).length;
  let n = 0;
  return (
    <div className="proposal plan-card">
      {head}
      <div>
        <h3>Today's changes for {agentCount} agent{agentCount === 1 ? "" : "s"}</h3>
        <p className="small muted">Only what differs from their normal day. Nothing goes out until you approve.</p>
      </div>
      {stale && <p className="note note-warn small" role="status">This plan is for {localDate(plan.date)};
        today's plan replaces it.</p>}
      {plan.agents.map((a) => {
        const items = itemsOf(a);
        const company = companyOf(a.integration_id, integrations);
        const key = planKey(a);
        return (
          <div key={key} className="plan-agent">
            <div className="plan-agent-head">
              <span className="avatar small" aria-hidden>{a.agent.slice(0, 1).toUpperCase()}</span>
              <b className="grow">{a.agent}{company && <span className="muted"> · {company}</span>}
                {edits[key] && <span className="tag edited-tag">Edited</span>}
                {a.venture_id && <span className="plan-venture">For {a.venture ?? "a venture"}</span>}
                {planShared(a) && <span className="plan-venture">Shared (no one venture)</span>}</b>
              {editing !== key && <button type="button" className="link strong plan-edit" disabled={busy}
                onClick={() => startEdit(a)}><Icon name="pencilSm" size={14} />Edit</button>}
            </div>
            {editing === key ? (
              <form className="plan-edit-form" onSubmit={(e) => { e.preventDefault(); saveEdit(a); }}>
                <label className="step-label" htmlFor={`plan-${key}`}>One item per line (up to 10). Empty sends {a.agent} nothing{planScope(a)}.</label>
                <textarea id={`plan-${key}`} rows={Math.max(3, items.length + 1)} value={draft} maxLength={5500}
                  onChange={(e) => setDraft(e.target.value)} />
                {editErr && <p className="note note-error small" role="alert">{editErr}</p>}
                <div className="row tight">
                  <button className="primary">Save</button>
                  <button type="button" className="link strong" onClick={() => { setEditing(null); setEditErr(null); }}>Cancel</button>
                </div>
              </form>
            ) : items.length ? (
              <ul className="plan-items">{items.map((t, k) => {
                const w = linkOf(a, t);
                return (
                  <li key={k}><span className="diff-mark" aria-hidden>+</span><span className="grow">{++n}. {t}
                    {w && <span className="weekly-link"><Icon name="flag" size={13} /><span><b>Weekly priority {w.n}:</b> {w.text}</span></span>}</span></li>
                );
              })}</ul>
            ) : <p className="small muted">Nothing for {a.agent}{planScope(a)} today.</p>}
          </div>
        );
      })}
      {plan.separate_cards.length > 0 && <p className="small muted">{plan.separate_cards.length} item{plan.separate_cards.length === 1 ? " reaches" : "s reach"} outside
        the company, so {plan.separate_cards.length === 1 ? "it has" : "they have"} its own card.</p>}
      <p className="small muted">{linked && "Weekly priorities come from the plan you approved. "}Anything that leaves the company still gets its own card.</p>
      <div className="card-actions">
        <button className="primary big" disabled={busy || stale || editing !== null || !p.nonce}
          onClick={() => run(() => approve(edited ? { agents: planEdits(plan.agents, edits) } : {}),
            "Couldn't approve. Nothing was sent.")}>
          {busy ? "Sending…" : edited ? "Approve with edits" : "Approve all"}</button>
        <button className="big no" disabled={busy || !p.nonce} onClick={skip}>Skip</button>
      </div>
      {notes}
    </div>
  );
}

// --- weekly plan (release 3.3) ---------------------------------------------------------------------------------

const capital = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
const expiresWords = (iso: string) => `${localDay(iso)} ${localTime(iso)}`;

/** Next week's plan per venture (the planner's or the orchestrator's draft). Approve all sets the plan the 07:00 morning plans draw on and
 * sends nothing. Each venture is edited on its own (one item per line, by typing or the mic); an edited item that
 * reaches outside the company is refused by the server and shown under that venture. */
function WeeklyCard({ p, busy, setBusy, setError, approve, skip, notes }: {
  p: Proposal; busy: boolean; setBusy: (b: boolean) => void; setError: (e: string | null) => void; approve: Approve;
  skip: () => void; notes: React.ReactNode;
}) {
  const w = weeklyOf(p);
  const [edits, setEdits] = useState<Record<string, string[]>>({});
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [editErr, setEditErr] = useState<{ venture: string; text: string } | null>(null);
  // Task 7 ruling a: ventures the card proposed nothing for, opened for the owner to add items to.
  const [adding, setAdding] = useState(false);
  const box = useRef<HTMLTextAreaElement>(null);
  const append = (t: string) => setDraft((d) => (d.trim() ? `${d.replace(/\s+$/, "")}\n${t}` : t));
  // The mic fills the box only: the words land there straight away (no send, so no undo window).
  const voice = useVoice({ send: append, undo: append, focusText: () => box.current?.focus(), context: editing,
    disabled: editing === null || busy });
  const { phase, undo } = voice;
  useEffect(() => { if (phase === "pending") undo(); }, [phase, undo]);
  if (!w) {
    return <div className="proposal"><p className="eyebrow card-eyebrow">Weekly plan</p><h3>{p.title}</h3>
      <p className="small bad">This card's details are missing, so it can't be approved.</p>
      <div className="card-actions"><button className="big no" disabled={busy || !p.nonce} onClick={skip}>Skip</button></div>{notes}</div>;
  }
  const shown = [...w.ventures, ...(adding ? w.unplanned.filter((u) => u.venture_id).map((u) => ({ ...u, agent: undefined, plan_id: "", items: [], added: true })) : [])];
  const isAdded = (id: string) => !w.ventures.some((v) => v.venture_id === id);
  // an added venture left empty sends nothing
  const sent = Object.entries(edits).filter(([id, items]) => !isAdded(id) || items.length > 0);
  const edited = sent.length > 0;
  const itemsOf = (id: string) => edits[id] ?? w.ventures.find((v) => v.venture_id === id)?.items.map((i) => i.text) ?? [];
  const startEdit = (id: string) => { setEditing(id); setDraft(itemsOf(id).join("\n")); setEditErr(null); };
  const saveEdit = (id: string, title: string) => {
    const items = draft.split("\n").map((t) => t.replace(/^\s*\d+[.)]\s*/, "").trim()).filter(Boolean);
    const problem = weeklyEditProblem(title, items);
    if (problem) { setEditErr({ venture: id, text: problem }); return; }
    setEditErr(null);
    setEdits((e) => ({ ...e, [id]: items }));
    setEditing(null);
  };
  const approveAll = async () => {
    setBusy(true);
    setError(null);
    try {
      await approve(edited ? { ventures: sent.map(([venture_id, items]) => ({ venture_id, items })) } : {});
    } catch (e) {
      const msg = errorText(e, "Couldn't approve. Nothing was saved.");
      const title = errorVenture(msg, shown.map((v) => v.title));
      const v = title ? shown.find((x) => x.title === title) : undefined;
      if (v) { startEdit(v.venture_id); setEditErr({ venture: v.venture_id, text: capital(msg.replace(/; nothing was saved$/, "")) + "." }); }
      else setError(msg);
    } finally {
      setBusy(false);
    }
  };
  const by = w.drafted_by === "planner" ? "Proposed by the planner. Its text is untrusted." : `Drafted by ${orchName()}; planner not available. Its text is untrusted.`;
  const outside = w.separate_cards.length;
  return (
    <div className="proposal weekly-card">
      <div className="card-top weekly-top">
        <p className="eyebrow card-eyebrow"><Icon name="calendar" size={14} />Weekly plan · Fri 17:00</p>
        <span className="pill pill-idle vault-pill"><i aria-hidden />Expires {expiresWords(p.expires_at)}</span>
      </div>
      <div className="weekly-head">
        <h3>{p.title}</h3>
        <p className="small muted">{by} Approving sends nothing: it sets the plan the 07:00 morning plans draw on.</p>
      </div>
      <div className="weekly-ventures">
        {shown.map((v) => {
          const items = itemsOf(v.venture_id);
          const err = editErr?.venture === v.venture_id ? editErr.text : null;
          return (
            <div key={v.venture_id} className={`plan-agent weekly-venture${editing === v.venture_id ? " editing" : ""}`}>
              <div className="plan-agent-head">
                <b>{v.title}</b>
                <span className="muted small grow">{v.agent === undefined ? "" : v.agent ?? "no agent"}{editing === v.venture_id && " · editing"}
                  {edits[v.venture_id] && <span className="tag edited-tag">Edited</span>}</span>
                {editing !== v.venture_id && <button type="button" className="link strong plan-edit" disabled={busy || !p.nonce}
                  onClick={() => startEdit(v.venture_id)}><Icon name={isAdded(v.venture_id) && !items.length ? "plus" : "pencilSm"} size={14} />
                  {isAdded(v.venture_id) && !items.length ? "Add" : "Edit"}</button>}
              </div>
              {editing === v.venture_id ? (
                <form className="plan-edit-form" onSubmit={(e) => { e.preventDefault(); saveEdit(v.venture_id, v.title); }}>
                  <textarea ref={box} id={`weekly-${v.venture_id}`} aria-label={`${v.title}: one item per line`}
                    rows={Math.max(3, items.length + 1)} value={draft} maxLength={WEEKLY_ITEMS_MAX * 220}
                    onChange={(e) => setDraft(e.target.value)} />
                  <label className="small muted" htmlFor={`weekly-${v.venture_id}`}>One item per line, at most {WEEKLY_ITEMS_MAX}, up to 200 characters each. Empty plans nothing for {v.title}.</label>
                  {err && <p className="weekly-error small" role="alert"><Icon name="ban" size={14} /><span>{err}</span></p>}
                  <div className="weekly-mic">
                    <MicButton voice={voice} />
                    <p className="small muted">{voice.note ?? (voice.phase === "listening" ? "Listening… tap the mic to stop. The words land in the box."
                      : "Tap the mic and say the items; the words land in the box. Nothing is sent.")}</p>
                  </div>
                  <div className="row tight">
                    <button className="primary">Save {v.title}</button>
                    <button type="button" className="link strong" onClick={() => { setEditing(null); setEditErr(null); }}>Cancel</button>
                  </div>
                </form>
              ) : items.length ? (
                <ol className="weekly-items">{items.map((t, k) => <li key={k}>{k + 1}. {t}</li>)}</ol>
              ) : <p className="small muted">{isAdded(v.venture_id) ? `No items proposed for ${v.title}. Add some, or leave it without a plan.` : `No plan for ${v.title} next week.`}</p>}
              {editing !== v.venture_id && err && <p className="weekly-error small" role="alert"><Icon name="ban" size={14} /><span>{err}</span></p>}
            </div>
          );
        })}
      </div>
      {w.unplanned.length > 0 && !adding && (
        <p className="small muted weekly-unplanned"><span className="grow">{w.unplanned.map((u) => u.title).join(", ")}: no items proposed.</span>
          {w.unplanned.some((u) => u.venture_id) && <button type="button" className="link strong" disabled={busy || !p.nonce} onClick={() => setAdding(true)}>Add items</button>}</p>
      )}
      {outside > 0 && <p className="card-reason weekly-outside"><Icon name="extMuted" size={14} /><span>{outside === 1
        ? "1 item reaches outside the company, so it is its own card below."
        : `${outside} items reach outside the company, so each is its own card below.`}</span></p>}
      {w.notes.length > 0 && <ul className="small muted weekly-notes">{w.notes.map((n, k) => <li key={k}>{capital(n)}.</li>)}</ul>}
      <div className="card-actions weekly-actions">
        <button className="primary big" disabled={busy || editing !== null || !p.nonce} onClick={approveAll}>
          {busy ? "Saving…" : edited ? "Approve with edits" : w.ventures.length > 1 ? `Approve all (${w.ventures.length} ventures)` : "Approve all"}</button>
        <button className="big no" disabled={busy || !p.nonce} onClick={skip}>Skip</button>
      </div>
      {notes}
    </div>
  );
}

/** Approved: a green row. Nothing was sent; the 07:00 plans draw on it. */
function WeeklyApproved({ p, result }: { p: Proposal; result: Record<string, unknown> | null }) {
  const w = weeklyOf(p);
  const saved = Array.isArray(result?.weekly_plans) ? (result.weekly_plans as { items?: number }[]) : null;
  const ventures = saved ? saved.length : w?.ventures.length ?? 0;
  const items = saved ? saved.reduce((n, x) => n + (x.items ?? 0), 0) : w?.ventures.reduce((n, v) => n + v.items.length, 0) ?? 0;
  const from = w ? localDate(w.week_start) : null;
  return (
    <div className="card-approved weekly-approved">
      <Icon name="checkOk" size={18} />
      <div className="grow">
        <p className="card-approved-status">Approved · weekly plan active{from ? ` from ${from}` : ""}</p>
        <p className="small muted">{p.title}{w && ` · ${w.drafted_by === "planner" ? "proposed by the planner" : `drafted by ${orchName()}; planner not available`}`}
          {p.decided_at && <> · <When iso={p.decided_at} /></>}</p>
        <p className="small muted">{ventures} venture{ventures === 1 ? "" : "s"} · {items} item{items === 1 ? "" : "s"}. Nothing was sent; the 07:00 plans draw on it.</p>
        <button type="button" className="link strong" onClick={() => { location.hash = "week"; }}>Open Week</button>
      </div>
    </div>
  );
}

/** Expired (dashed, muted), skipped (a plain note) or refused. */
function WeeklyClosed({ p }: { p: Proposal }) {
  const w = weeklyOf(p);
  const week = w ? `week of ${dayWithYear(w.week_start)}` : "next week";
  if (p.status === "expired") {
    return (
      <div className="card-expired weekly-expired">
        <p className="eyebrow muted-eyebrow"><Icon name="clock" size={14} />Expired {expiresWords(p.expires_at)}</p>
        <h3>{p.title}</h3>
        <p className="small muted">Not approved in time. The 07:00 plans ran as usual, without weekly priorities.</p>
      </div>
    );
  }
  const why = p.status === "dismissed" ? `Skipped · no weekly plan for ${week}. The 07:00 plans run as they do today.`
    : `Not allowed: ${p.refusal_reason ?? "refused"}. Nothing was saved.`;
  return <div className="card-closed"><p className="small"><b>{p.title}</b></p><p className="small muted">{why}</p></div>;
}
