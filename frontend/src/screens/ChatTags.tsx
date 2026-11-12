// Tags in Chat (Figma "09 RELEASE 3.1 CHAT", spec 15.6): the @ menu with Claude, ChatGPT, the orchestrator and the registry
// agents (each with its three chips), the inline lines and cards a tag made, an agent's reply (AGENT-REPORTED) and
// the orchestrator's answer posted back. Agent and orchestrator messages are outside text: shown as plain text, a tag in them is a chip
// that only fills the owner's composer, and no link inside them is ever followed.
import { useState } from "react";
import {
  api, companyOf, modelName, errorText, type BoardAgent, type ChatMessage, type Dispatched, type InertTag, type Integration,
  type Proposal,
} from "../api";
import { agentChips, cantSendLine, dispatchLine, safeHash, waitLine } from "../chatFiles";
import { clock } from "../format";
import { Icon } from "../icons";
import ProposalCard from "../ProposalCard";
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

/** Tags in a message that is not the owner's: tapping fills his composer; nothing is sent until he sends it. */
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

/** What the owner's tags did, under his message: "Sent to Atlas" lines, the orchestrator asked, refusals, and the cards. */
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

/** The cards one message made: one per agent, under Approve all when there are several (Figma 60:7522). */
function ChatCards({ entries, cards, integrations, onCard, onEdit }: {
  entries: Dispatched[]; cards: Record<string, Proposal>; integrations: Integration[];
  onCard: (p: Proposal) => void; onEdit: (text: string, p: Proposal) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const shown = entries.map((d) => ({ d, p: cards[d.card_id!] })).filter((x) => x.p);
  const open = shown.filter((x) => x.p.status === "proposed" && x.p.nonce);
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
      if (r.skipped.length) setNote(r.skipped.map((s) => `${shown.find((x) => x.p.id === s.id)?.d.agent ?? "A card"}: ${s.reason}`).join(" · "));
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
        return (
          <ProposalCard key={p.id} p={p} integrations={integrations} onChange={onCard}
            onTrack={(task) => go(`#agents?item=${task}`)} onEdit={(text) => onEdit(text, p)} snooze={false}
            note={wait && <p className="card-wait"><Icon name="alertWarn" size={14} /><span>{wait}</span></p>} />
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
  return (
    <div className="chat-reply">
      <span className="chat-mark chat-agent" aria-hidden>{name.slice(0, 1).toUpperCase()}</span>
      <div className="chat-bubble chat-agent">
        <div className="chat-meta agent-head">
          <b>{name}{company && ` · ${company}`}</b><time dateTime={m.created_at}>{clock(m.created_at)}</time>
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
export function OrchMessage({ m, actions, onPrefill }: { m: ChatMessage; actions: React.ReactNode; onPrefill: (t: InertTag) => void }) {
  const l = m.loki;
  const thread = safeHash(l?.link, "orchestrator");
  return (
    <>
      <div className="chat-reply">
        <span className="chat-mark chat-loki" aria-hidden><Icon name="chief" size={14} /></span>
        <div className="chat-bubble chat-loki">
          <p className="chat-meta"><b>{orchName()}{l?.model && ` · ${/^gpt-/i.test(l.model) ? "ChatGPT" : /^claude-/i.test(l.model) ? "Claude" : ""} ${modelName(l.model)}`.replace(" ·  ", " · ")}</b><time dateTime={m.created_at}>{clock(m.created_at)}</time></p>
          {l?.engine_notice && <p className="small muted">{l.engine_notice}</p>}
          {m.status === "error" ? <p className="note note-error small chat-error">{m.error ?? m.text ?? `${orchName()} could not answer.`}</p>
            : <div className="chat-loki-text"><Answer turn={{ answer: m.text, citations: l?.citations ?? [] }}
              open={() => { if (thread) go(thread); }} /></div>}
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
