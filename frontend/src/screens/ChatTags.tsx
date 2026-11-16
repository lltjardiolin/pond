// Tags in Chat (Figma "09 RELEASE 3.1 CHAT", spec 15.6): the @ menu with Claude, ChatGPT, the orchestrator and the registry
// agents (each with its three chips), the inline lines and cards a tag made, an agent's reply (AGENT-REPORTED) and
// the orchestrator's answer posted back. Agent and orchestrator messages are outside text: shown as plain text, a tag in them is a chip
// that only fills the owner's composer, and no link inside them is ever followed.
import { useState } from "react";
import {
  api, ApiError, companyOf, modelName, errorText, type BoardAgent, type ChatMessage, type Dispatched, type InertTag, type Integration,
  type Proposal,
} from "../api";
import { agentChips, cantSendLine, dispatchLine, safeHash, waitLine } from "../chatFiles";
import { clock } from "../format";
import {
  DRAFT_FIRST_LINE, draftFirst, markerLine, stepLabel, stepState, type SessionNoteMeta, type SessionStep, type ChatSession,
} from "../sessionText";
import { Icon } from "../icons";
import ProposalCard from "../ProposalCard";
import { cardVenture } from "../ventureText";
import { TrustChip } from "../components";
import { Answer } from "./Orchestrator";
import { orchName } from "../orchestrator.ts";

export interface TagOption {
  tag: string; section: string; mark: string; markClass: string;  // section: "ENGINES · READ ONLY", the orchestrator's name or "AGENTS"
  sub: string; agent?: BoardAgent;
}

/** The @ menu (Figma 60:7209, 61:7656). Keyboard: arrows move, Enter or Tab picks, Escape closes. */
export function MentionMenu({ options, pick, onPick }: { options: TagOption[]; pick: number; onPick: (o: TagOption) => void }) {
  let section = "";
  return (
    <div className="chat-mention" role="listbox" aria-label="Tag">
      {options.map((o, k) => {
        const head = o.section !== section ? (section = o.section) : null;
        const a = o.agent;
        const greyed = Boolean(a && !a.can_send.ok);
        const why = a ? cantSendLine(a.name, a.can_send) : null;
        return (
          <div key={o.tag} className="mention-group">
            {head && <p className="ch-eyebrow mention-head">{head}</p>}
            <button type="button" role="option" aria-selected={k === pick} className={`${k === pick ? "on" : ""}${greyed ? " greyed" : ""}`}
              onMouseDown={(e) => e.preventDefault()} onClick={() => onPick(o)}>
              <span className={`chat-mark ${o.markClass}`} aria-hidden>{o.mark}</span>
              <span className="grow">
                <span className="mention-name"><b>{o.tag}</b><span className="meta">{o.sub}</span></span>
                {a && <span className="mention-chips">{agentChips(a).map((c) => (
                  <span key={c.text} className={`m-chip m-${c.tone}`}><i />{c.text}</span>))}</span>}
                {why && <span className="mention-why">{why}</span>}
              </span>
            </button>
          </div>
        );
      })}
    </div>
  );
}

/** Tags in a message that is not the owner's: tapping fills their composer; nothing is sent until they send it. */
export function InertChips({ tags, onPrefill }: { tags: InertTag[] | undefined; onPrefill: (t: InertTag) => void }) {
  if (!tags?.length) return null;
  return (
    <div className="inert-row">
      <span className="inert-chips">{tags.map((t) => (
        <button key={t.tag} type="button" className="inert-chip" aria-label={`Add ${t.tag} to your message`}
          onClick={() => onPrefill(t)}>{t.tag}</button>))}</span>
      <span className="meta">Tap to add to your message. Nothing is sent until you send it.</span>
    </div>
  );
}

const go = (hash: string) => { location.hash = hash.slice(1); };

function LineRow({ icon, text, link, label, tone }: {
  icon: Parameters<typeof Icon>[0]["name"]; text: string; link?: string | null; label?: string; tone?: "bad";
}) {
  return (
    <p className={`chat-line${tone ? ` ${tone}` : ""}`}>
      <Icon name={icon} size={14} /><span className="grow">{text}</span>
      {link && label && <button type="button" className="link strong" onClick={() => go(link)}>{label} ›</button>}
    </p>
  );
}

/** What the owner's tags did, under their message: "Sent to Atlas" lines, the orchestrator asked, refusals, and the cards. */
export function Dispatch({ m, convTitle, cards, integrations, onCard, onEdit }: {
  m: ChatMessage; convTitle: string; cards: Record<string, Proposal>; integrations: Integration[];
  onCard: (p: Proposal) => void; onEdit: (text: string, p: Proposal) => void;
}) {
  const list = m.dispatched ?? [];
  if (!list.length) return null;
  const at = clock(m.created_at);
  const cardEntries = list.filter((d) => d.kind === "card" && d.card_id);
  return <>
    {list.filter((d) => d.kind !== "card").map((d, n) => {
      if (d.kind === "sent") {
        return <LineRow key={n} icon="sendto" text={`${dispatchLine(d, convTitle)} · ${at}`} label="Tracker"
          link={d.task_id ? safeHash(`#agents?item=${d.task_id}`, "agents") : null} />;
      }
      if (d.kind === "asked") {
        return <div key={n}>
          <LineRow icon="chief" text={dispatchLine(d, convTitle)} label="Thread" link={safeHash(d.link, "orchestrator")} />
          {(d.cut ?? 0) > 0 && <p className="note note-warn small" role="status">Your question is longer than {orchName()}'s limit (4,000
            characters): the last {d.cut!.toLocaleString()} characters were left out.</p>}
        </div>;
      }
      return <LineRow key={n} icon="alertSm" tone="bad" text={dispatchLine(d, convTitle)} />;
    })}
    {cardEntries.length > 0 && <ChatCards entries={cardEntries} cards={cards} integrations={integrations} onCard={onCard} onEdit={onEdit} />}
  </>;
}

const without = (m: Record<string, string>, key: string) => Object.fromEntries(Object.entries(m).filter(([k]) => k !== key));

/** The cards one message made: one per agent, under Approve all when there are several (Figma 60:7522). */
export function ChatCards({ entries, cards, integrations, onCard, onEdit }: {
  entries: Dispatched[]; cards: Record<string, Proposal>; integrations: Integration[];
  /** Absent: no Edit (a card whose text is not the owner's own, e.g. a session round with other agents' replies). */
  onCard: (p: Proposal) => void; onEdit?: (text: string, p: Proposal) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const shown = entries.map((d) => ({ d, p: cards[d.card_id!] })).filter((x) => x.p);
  // Fix M3: a card whose venture the agent has left waits for a new pick, so Approve all leaves it out (its own
  // Approve is disabled too); a card Approve all skipped says why on the card itself.
  const [skippedWhy, setSkippedWhy] = useState<Record<string, string>>({});
  const open = shown.filter((x) => x.p.status === "proposed" && x.p.nonce && !cardVenture(x.p)?.stale);
  const batchId = open.find((x) => x.p.batch_id)?.p.batch_id;
  const batch = batchId ? open.filter((x) => x.p.batch_id === batchId) : [];
  const fixed = entries.some((d) => (d.reason ?? "").includes("fixed request waits"));

  async function approveAll() {
    setBusy(true);
    setNote(null);
    try {
      const r = await api.post<{ approved: string[]; skipped: { id: string; reason: string }[]; tasks?: Record<string, string> }>(
        `/api/v2/proposals/batch/${encodeURIComponent(String(batchId))}/approve`,
        { nonces: Object.fromEntries(batch.map((x) => [x.p.id, x.p.nonce])) });
      // Each card keeps the task it made: Chat polls for the agents' replies by task (final review P2).
      for (const x of batch) {
        if (r.approved.includes(x.p.id)) onCard({ ...x.p, status: "approved", nonce: null, decided_at: new Date().toISOString(),
          task_id: r.tasks?.[x.p.id] ?? x.p.task_id });
      }
      // Release 3.7 (Review Focus 2): a skipped card shows the agent's ventures as they are now, to pick again.
      for (const x of batch) {
        if (!r.skipped.some((k) => k.id === x.p.id)) continue;
        api.get<Proposal>(`/api/v2/proposals/${encodeURIComponent(x.p.id)}`).then((c) => onCard({ ...x.p,
          venture_id: c.venture_id ?? null, venture_title: c.venture_title ?? null, venture_options: c.venture_options ?? [] }))
          .catch(() => { /* the note still says why */ });
      }
      setSkippedWhy(Object.fromEntries(r.skipped.map((k) => [k.id, k.reason])));
      setNote(r.skipped.length ? `Not sent: ${r.skipped.map((k) => shown.find((x) => x.p.id === k.id)?.d.agent ?? "a card")
        .join(", ")}. Each card says why.` : null);
    } catch (e) {
      setNote(errorText(e, "Couldn't approve. Nothing was sent."));
    } finally {
      setBusy(false);
    }
  }

  if (!shown.length) return <p className="chat-line"><Icon name="decisions" size={14} /><span className="grow">
    {entries.length === 1 ? "A card" : `${entries.length} cards`} for you</span>
    <button type="button" className="link strong" onClick={() => go("#decisions")}>Decisions ›</button></p>;
  return (
    <div className="chat-cards">
      <p className="chat-cards-head"><span className="ch-eyebrow">{shown.length} CARD{shown.length === 1 ? "" : "S"}
        {fixed ? " · WAITING FOR THE AGENT" : " · NOT A FIXED REQUEST"}</span>
        <button type="button" className="link meta" onClick={() => go("#decisions")}>Also in Decisions</button></p>
      {shown.map(({ d, p }) => {
        const wait = p.status === "proposed" ? waitLine(d) : null;
        const why = p.status === "proposed" ? skippedWhy[p.id] : undefined;
        return (
          <ProposalCard key={p.id} p={p} integrations={integrations}
            onChange={(c) => { if (why && c.venture_id !== p.venture_id) setSkippedWhy((m) => without(m, p.id)); onCard(c); }}
            onTrack={(task) => go(`#agents?item=${task}`)} snooze={false}
            // Fix round 1 (M2): no Edit on a session card either: an edit would be a separate message, and the agent
            // would quietly leave the session
            onEdit={onEdit && !p.payload?.session_id ? (text) => onEdit(text, p) : undefined}
            note={(wait || why) && <>
              {wait && <p className="card-wait"><Icon name="alertWarn" size={14} /><span>{wait}</span></p>}
              {why && <p className="note note-error small" role="alert">Not sent with Approve all: {why}</p>}
            </>} />
        );
      })}
      {note && <p className="note note-warn small" role="alert">{note}</p>}
      {batch.length >= 2 && (
        <button type="button" className="primary big batch-all chat-approve-all" disabled={busy} onClick={approveAll}>
          {busy ? "Sending…" : `Approve all (${batch.length})`}</button>
      )}
    </div>
  );
}

/** Copy, Quote and (for engine replies) Send to the orchestrator under a finished message. */
export function MessageActions({ copied, onCopy, onQuote, onOrch }: {
  copied: boolean; onCopy: () => void; onQuote: () => void; onOrch?: () => void;
}) {
  return (
    <div className="chat-actions">
      <button onClick={onCopy}><Icon name="copy" size={16} />{copied ? "Copied" : "Copy"}</button>
      <button onClick={onQuote}><Icon name="quote" size={16} />Quote</button>
      {onOrch && <button onClick={onOrch}><Icon name="sendto" size={16} />Send to {orchName()}</button>}
    </div>
  );
}

/** An agent's reply posted into the conversation (Figma 60:7384): its words, unchecked, with a link to the tracker. */
export function AgentMessage({ m, integrations, actions, onPrefill }: {
  m: ChatMessage; integrations: Integration[]; actions: React.ReactNode; onPrefill: (t: InertTag) => void;
}) {
  const name = m.agent?.name ?? m.speaker ?? "Agent";
  const company = m.agent ? companyOf(m.agent.integration_id, integrations) : "";
  const link = safeHash(m.link, "agents");
  const round = (m.session as { round?: number } | undefined)?.round;  // Release 3.7: a reply to a session round
  const summary = (m.session as { summary?: boolean } | undefined)?.summary === true;  // final fix: their summary
  return (
    <div className="chat-reply">
      <span className="chat-mark chat-agent" aria-hidden>{name.slice(0, 1).toUpperCase()}</span>
      <div className="chat-bubble chat-agent">
        <div className="chat-meta agent-head">
          <b>{name}{company && ` · ${company}`}</b><time dateTime={m.created_at}>{clock(m.created_at)}</time>
          {typeof round === "number" && <span className="chat-round-chip">Round {round}</span>}
          {summary && <span className="chat-round-chip">{name}'s summary</span>}
          <span className="grow" />
          <TrustChip label={m.trust_label ?? "AGENT-REPORTED"} />
        </div>
        {m.agent_event === "stuck" && <p className="small warn-text">Stuck: no reply after a status check</p>}
        <p className="chat-plain">{m.text}</p>
        <InertChips tags={m.inert_tags} onPrefill={onPrefill} />
        <div className="agent-foot">
          {link && <button type="button" className="link strong" onClick={() => go(link)}>Open in tracker ›</button>}
          <span className="meta">Agent's words, not checked</span>
        </div>
        {m.status === "done" && actions}
      </div>
    </div>
  );
}

/** The orchestrator's answer to an @orchestrator question (Figma 61:7405): its citation chips, the cards it made and its thread. */
export function OrchMessage({ m, actions, onPrefill, steps }: {
  m: ChatMessage; actions: React.ReactNode; onPrefill: (t: InertTag) => void;
  /** Release 3.7: a Plan wrap-up's steps, each with Make task (rendered by the screen). */
  steps?: React.ReactNode;
}) {
  const l = m.loki;
  const thread = safeHash(l?.link, "orchestrator");
  const wrapup = (m.session as { kind?: string } | undefined)?.kind === "wrapup";
  return (
    <>
      <div className="chat-reply">
        <span className="chat-mark chat-loki" aria-hidden><Icon name="chief" size={14} /></span>
        <div className="chat-bubble chat-loki">
          <p className="chat-meta"><b>{orchName()}{l?.model && ` · ${/^gpt-/i.test(l.model) ? "ChatGPT" : /^claude-/i.test(l.model) ? "Claude" : ""} ${modelName(l.model)}`.replace(" ·  ", " · ")}</b>
            {wrapup && <span className="chat-round-chip">Session wrap-up</span>}<time dateTime={m.created_at}>{clock(m.created_at)}</time></p>
          {l?.engine_notice && <p className="small muted">{l.engine_notice}</p>}
          {m.status === "error" ? <p className="note note-error small chat-error">{m.error ?? m.text ?? `${orchName()} could not answer.`}</p>
            : <div className="chat-loki-text"><Answer turn={{ answer: m.text, citations: l?.citations ?? [] }}
              open={() => { if (thread) go(thread); }} /></div>}
          {steps}
          <InertChips tags={m.inert_tags} onPrefill={onPrefill} />
          {thread && <button type="button" className="link strong chat-thread-link" onClick={() => go(thread)}>Open {orchName()} thread ›</button>}
          {m.status === "done" && actions}
        </div>
      </div>
      {(l?.notices ?? []).map((n, k) => (
        <p key={k} className="chat-line"><Icon name="decisions" size={14} /><span className="grow">{n}</span>
          <button type="button" className="link strong" onClick={() => go("#decisions")}>Decisions ›</button></p>
      ))}
    </>
  );
}

/** Release 3.7 (spec Part 2): a round marker or a session note, written by the app (never an agent's words). A round
 * an outside agent (the webhook agent) takes part in carries their card, with the exact text they would receive. */
export function SessionNote({ m, session, replied, cards, integrations, onCard }: {
  m: ChatMessage; session: ChatSession | null | undefined; replied: string[]; cards: Record<string, Proposal>;
  integrations: Integration[]; onCard: (p: Proposal) => void;
}) {
  const meta = m.session as SessionNoteMeta | undefined;
  if (!meta) return <LineRow icon="alertSm" text={m.text} />;
  if (meta.kind === "round") {
    const entries: Dispatched[] = (meta.cards ?? []).map((c) => ({ agent: c.agent, tag: `@${c.agent.toLowerCase()}`, kind: "card", card_id: c.card_id }));
    return <>
      <p className="chat-round"><span>{markerLine(meta, session, replied)}</span></p>
      {/* no Edit: its text quotes the other agents' replies, which must never become the owner's own words (M-6) */}
      {entries.length > 0 && <ChatCards entries={entries} cards={cards} integrations={integrations} onCard={onCard} />}
    </>;
  }
  if (meta.kind === "summary") {  // final fix: the rounds are over; the outside agent's summary card, approved here
    const entries: Dispatched[] = (meta.cards ?? []).map((c) => ({ agent: c.agent, tag: `@${c.agent.toLowerCase()}`, kind: "card", card_id: c.card_id }));
    return <>
      <p className="chat-round"><span>{m.text}</span></p>
      {entries.length > 0 && <ChatCards entries={entries} cards={cards} integrations={integrations} onCard={onCard} />}
    </>;
  }
  if (meta.kind === "ended") return <p className="chat-round chat-round-end"><span>{m.text}</span></p>;
  const bad = meta.kind === "not_sent" || meta.kind === "wrapup_failed";
  return <LineRow icon={bad ? "alertSm" : "clockSm"} tone={bad ? "bad" : undefined} text={m.text} />;
}

/** A Plan wrap-up's steps (the orchestrator's, from the agents' replies): Make task makes a normal card to the step's owner; a step
 * that messages someone is refused (draft first) with Edit in Chat, which quotes it into the owner's composer. */
export function WrapupSteps({ sessionId, steps, cards, integrations, onCard, onEditInChat, onMade }: {
  sessionId: string; steps: SessionStep[]; cards: Record<string, Proposal>; integrations: Integration[];
  onCard: (p: Proposal) => void;
  onEditInChat: (step: { agent: string; text: string }) => void; onMade: (n: number, cardId: string) => void;
}) {
  const [busy, setBusy] = useState<number | null>(null);
  const [refused, setRefused] = useState<Record<number, { line: string; draft?: { agent: string; text: string } }>>({});
  if (!steps.length) return null;
  const now = Date.now();
  async function make(n: number) {
    setBusy(n);
    setRefused((m) => Object.fromEntries(Object.entries(m).filter(([k]) => Number(k) !== n)));
    try {
      const r = await api.post<{ card_id: string; card: Proposal }>(`/api/v2/chat/sessions/${encodeURIComponent(sessionId)}/make-task`, { step: n });
      onCard(r.card);
      onMade(n, r.card_id);
    } catch (e) {
      const draft = e instanceof ApiError ? draftFirst(e.detail) : null;
      setRefused((m) => ({ ...m, [n]: draft ? { line: DRAFT_FIRST_LINE(), draft } : { line: errorText(e, "Couldn't make the card. Nothing was sent.") } }));
    } finally {
      setBusy(null);
    }
  }
  return (
    <div className="chat-steps">
      <p className="ch-eyebrow">THE PLAN · {steps.length} STEP{steps.length === 1 ? "" : "S"}</p>
      <ol>
        {steps.map((x) => {
          const card = x.card_id ? cards[x.card_id] : null;
          const st = stepState(card ?? (x.card_id ? { status: "proposed" } : null), now);
          const no = refused[x.n];
          // Fix round 1: after a draft-first refusal the step's action is Edit in Chat (a retry gets the same refusal)
          const edit = no?.draft;
          return (
            <li key={x.n} className="chat-step">
              <div className="chat-step-row">
                <span className="chat-step-n">{x.n}</span>
                <p className="grow"><b>{x.agent}</b> · {x.text}</p>
                {edit ? (
                  <button type="button" className="chat-step-make chat-step-edit" aria-label={stepLabel("Edit in Chat", x)}
                    onClick={() => onEditInChat(edit)}>Edit in Chat</button>
                ) : (
                  <button type="button" className="chat-step-make" disabled={!st.can || busy !== null}
                    aria-label={stepLabel(busy === x.n ? "Making task" : st.label, x)}
                    onClick={() => make(x.n)}>{busy === x.n ? "Making…" : st.label}</button>
                )}
              </div>
              {no && <div className="chat-step-refused" role="alert">
                <p className="small">{no.line}</p>
              </div>}
              {card && card.status === "proposed" && (
                // no Edit: the step is the orchestrator's text, and Edit would put it in the composer as the owner's own (M-6)
                <ProposalCard p={card} integrations={integrations} onChange={onCard} snooze={false}
                  onTrack={(task) => go(`#agents?item=${task}`)} />
              )}
            </li>
          );
        })}
      </ol>
      <p className="meta">Steps are {orchName()}'s summary of the agents' replies. Each card goes through your usual approval.</p>
    </div>
  );
}
