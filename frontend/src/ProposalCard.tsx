import { useEffect, useRef, useState } from "react";
import {
  agentOf, api, ApiError, companyOf, errorText, type EmailPayload, type Integration, type PlanAgent,
  type PlaybookPayload, type Proposal,
} from "./api";
import { emailOf, kindOf, KIND_LABEL, localToday, planOf, playbookOf } from "./cardText";
import { When } from "./components";
import { Icon } from "./icons";
import { lineDiff, localDate, untilLabel } from "./localtime";
import { SnoozeChip } from "./Snooze";
import { orchName } from "./orchestrator.ts";

/** One card: something the orchestrator wants to do that needs the owner's OK. Approve is one tap in the signed-in session.
 * Release 3 kinds: agent_message (an instruction to an agent), email_send (an email from one of the owner's accounts; a
 * tainted one needs a second tap), playbook (an agent's standing daily work), morning_plan (today's changes, per agent),
 * and cards snoozed past their 24 hours ("Expired: ask again"). Everything shown is text, never HTML. */
/** The taint sources as shown: "chat" (a reply sent from the Chat tab) reads "From Chat"; others stay as stored. */
const taintLabel = (source: string) => source.split(", ").map((t) => (t === "chat" ? "From Chat" : t)).join(", ");
/** Release 3.1 (Task 8 review M-9): a card from a Chat tag names what was read ("Chat (Claude)") in its payload. */
const taintDetail = (p: Proposal): string | null => {
  const d = p.payload?.taint_detail;
  return Array.isArray(d) && d.length ? d.filter((x) => typeof x === "string").join(", ") : null;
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
  if (p.status !== "proposed") {
    // A card snoozed past its expiry and then cleared comes back from the server as dismissed: word it neutrally.
    const cleared = p.label === "Cleared" || (p.status === "dismissed" && !!p.snoozed_until && Date.parse(p.snoozed_until) >= Date.parse(p.expires_at));
    const why = p.label === "Replaced" ? "Closed: you sent an edited message instead. Nothing was sent from this card."
      : cleared ? "Cleared. Nothing was sent."
      : p.status === "dismissed" ? (kind === "morning_plan" ? "Skipped. Nothing was sent to the agents." : "You said no. Nothing was sent.")
      : p.status === "expired" ? "Expired after 24 hours. Nothing was sent."
      : `Not allowed: ${p.refusal_reason ?? "refused"}. Nothing was sent.`;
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
  if (kind === "morning_plan") {
    return <PlanCard p={p} head={head(<Icon name="sun" size={14} />)} integrations={integrations} busy={busy}
      run={run} approve={approve} skip={() => dismiss("Couldn't skip the plan.")} notes={notes} />;
  }

  const { agent, company } = agentOf(p, integrations);
  return (
    <div className="proposal">
      <div className="card-top">
        <p className="eyebrow card-eyebrow">To {agent}{company && <> · {company}</>}</p>
        {canSnooze && <SnoozeChip note={SNOOZE_NOTE} onPick={snooze}
          label={p.snoozed && p.snoozed_until ? `Snoozed until ${untilLabel(p.snoozed_until, Date.now())}` : "Snooze"} />}
      </div>
      <h3>{p.title}</h3>
      <blockquote className="excerpt card-message">{p.instructions}</blockquote>
      {(p.reason || p.rationale) && (
        <p className="card-reason"><Icon name="out" size={14} /><span>{p.reason ?? p.rationale}</span></p>
      )}
      {p.taint_source && (
        <p className="card-suggested"><Icon name="alert" size={14} /><span>Suggested after reading: {taintDetail(p) ?? taintLabel(p.taint_source)}</span></p>
      )}
      {!p.taint_source && p.from_agent_content && !p.effect && (
        <p className="card-suggested"><Icon name="alert" size={14} /><span>Based partly on text written by agents or other people</span></p>
      )}
      <div className="card-actions">
        <button className="primary big" disabled={busy || !p.nonce} onClick={() => run(approve, "Couldn't approve. Nothing was sent.")}>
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
  if (kind === "email_send") {
    const e = emailOf(p);
    status = send ? (SEND_WORDS[send.state] ?? send.state) : sendId ? "Approved · sending" : "Approved";
    detail = `${e ? `From ${e.account_address} to ${[...e.to, ...e.cc, ...e.bcc].length} recipient(s)` : p.title}`
      + (send?.error ? ` · ${send.error}` : "");
  } else if (kind === "playbook") {
    const pb = playbookOf(p);
    status = "Approved · active from today";
    detail = `${pb?.agent ?? "The agent"}'s playbook${typeof result?.version === "number" ? `, version ${result.version}` : ""}`;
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
  const itemsOf = (a: PlanAgent) => edits[a.agent_key] ?? a.diff_items.map((i) => i.text);
  const startEdit = (a: PlanAgent) => { setEditing(a.agent_key); setDraft(itemsOf(a).join("\n")); };
  const saveEdit = (a: PlanAgent) => {
    const items = draft.split("\n").map((s) => s.trim()).filter(Boolean);
    if (items.length > PLAN_ITEMS_MAX) { setEditErr(`Up to ${PLAN_ITEMS_MAX} items for ${a.agent}; this has ${items.length}.`); return; }
    const long = items.findIndex((t) => t.length > PLAN_ITEM_CHARS);
    if (long >= 0) { setEditErr(`Line ${long + 1} is ${items[long].length} characters; keep each item under ${PLAN_ITEM_CHARS}.`); return; }
    setEditErr(null);
    setEdits((e) => ({ ...e, [a.agent_key]: items }));
    setEditing(null);
  };
  let n = 0;
  return (
    <div className="proposal plan-card">
      {head}
      <div>
        <h3>Today's changes for {plan.agents.length} agent{plan.agents.length === 1 ? "" : "s"}</h3>
        <p className="small muted">Only what differs from their normal day. Nothing goes out until you approve.</p>
      </div>
      {stale && <p className="note note-warn small" role="status">This plan is for {localDate(plan.date)};
        today's plan replaces it.</p>}
      {plan.agents.map((a) => {
        const items = itemsOf(a);
        const company = companyOf(a.integration_id, integrations);
        return (
          <div key={a.agent_key} className="plan-agent">
            <div className="plan-agent-head">
              <span className="avatar small" aria-hidden>{a.agent.slice(0, 1).toUpperCase()}</span>
              <b className="grow">{a.agent}{company && <span className="muted"> · {company}</span>}
                {edits[a.agent_key] && <span className="tag edited-tag">Edited</span>}</b>
              {editing !== a.agent_key && <button type="button" className="link strong plan-edit" disabled={busy}
                onClick={() => startEdit(a)}><Icon name="pencilSm" size={14} />Edit</button>}
            </div>
            {editing === a.agent_key ? (
              <form className="plan-edit-form" onSubmit={(e) => { e.preventDefault(); saveEdit(a); }}>
                <label className="step-label" htmlFor={`plan-${a.agent_key}`}>One item per line (up to 10). Empty sends {a.agent} nothing.</label>
                <textarea id={`plan-${a.agent_key}`} rows={Math.max(3, items.length + 1)} value={draft} maxLength={5500}
                  onChange={(e) => setDraft(e.target.value)} />
                {editErr && <p className="note note-error small" role="alert">{editErr}</p>}
                <div className="row tight">
                  <button className="primary">Save</button>
                  <button type="button" className="link strong" onClick={() => { setEditing(null); setEditErr(null); }}>Cancel</button>
                </div>
              </form>
            ) : items.length ? (
              <ul className="plan-items">{items.map((t, k) => <li key={k}><span className="diff-mark" aria-hidden>+</span>{++n}. {t}</li>)}</ul>
            ) : <p className="small muted">Nothing for {a.agent} today.</p>}
          </div>
        );
      })}
      {plan.separate_cards.length > 0 && <p className="small muted">{plan.separate_cards.length} item{plan.separate_cards.length === 1 ? " reaches" : "s reach"} outside
        the company, so {plan.separate_cards.length === 1 ? "it has" : "they have"} its own card.</p>}
      <p className="small muted">Anything that leaves the company still gets its own card.</p>
      <div className="card-actions">
        <button className="primary big" disabled={busy || stale || editing !== null || !p.nonce}
          onClick={() => run(() => approve(edited ? { agents: Object.entries(edits).map(([agent_key, items]) => ({ agent_key, items })) } : {}),
            "Couldn't approve. Nothing was sent.")}>
          {busy ? "Sending…" : edited ? "Approve with edits" : "Approve all"}</button>
        <button className="big no" disabled={busy || !p.nonce} onClick={skip}>Skip</button>
      </div>
      {notes}
    </div>
  );
}
