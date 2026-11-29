// Release 3.9 Task 10: the orchestrator's pond_agent and pond_skill cards. A card shows exactly what approving it
// changes: a new agent's name, what it does, model, tools (as chips) and skills, with How it works folded; a change's
// changed fields only, each before and after; a skill's files as paths and sizes, their text and the steps folded.
// Everything is plain text (a skill file can be 200 KB: it is shown only when opened, in a <pre>, never as HTML).
// Approving a card that turns on Read email or Calendar asks for the passkey (the server's step-up), as the agent page
// does.
import { useState } from "react";
import { ApiError, errorText, type Proposal } from "./api";
import { Icon } from "./icons";
import { lineDiff } from "./localtime";
import { withStepUp } from "./passkey";
import {
  agentCardLines, agentWidening, approveWord, changeDraftText, draftedFrom, instructionsOf, NEW_WORDS, skillCardLines, wideningLine, type CardLine,
} from "./pondText";

const rec = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? v as Record<string, unknown> : {});
const str = (v: unknown) => (typeof v === "string" ? v : "");

/** A fold that renders its content only once opened (a skill file's text can be large). */
export function Fold({ label, children }: { label: string; children: React.ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="pond-fold">
      <button type="button" className="link strong pond-fold-btn" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        <Icon name={open ? "chev" : "chevRight"} size={14} />{label}</button>
      {open && <div className="pond-fold-body">{children}</div>}
    </div>
  );
}

/** `other`: on a change, the list on the other side; a chip only on this side is marked (added, or turned off). */
function Value({ v, chips, other, side }: { v: string | string[]; chips?: boolean; other?: string | string[]; side?: "before" | "after" }) {
  if (typeof v === "string") return <span className="pond-card-text">{v}</span>;
  if (chips) {
    const odd = (x: string) => Array.isArray(other) ? !other.includes(x) : other !== undefined && other !== x;
    return <span className="pond-chips">{v.map((x) => {
      const mark = odd(x) ? (side === "after" ? " pond-chip-new" : " pond-chip-gone") : "";
      return <span key={x} className={`pond-chip${mark}`}>{mark && <span className="sr-only">{side === "after" ? "Turned on: " : "Turned off: "}</span>}
        {mark && side === "after" ? "+ " : ""}{x}</span>;
    })}</span>;
  }
  return <span className="pond-card-list">{v.map((x, n) => <span key={`${x}${n}`} className="pond-card-text">{x}</span>)}</span>;
}

/** The card's lines: label, then the value; on a change, the value before (muted) and after. */
export function CardLines({ lines }: { lines: CardLine[] }) {
  if (!lines.length) return <p className="small muted">This card changes nothing.</p>;
  return (
    <dl className="pond-card-lines">
      {lines.map((l) => (
        <div key={l.label} className="pond-card-line">
          <dt>{l.label}</dt>
          <dd>{l.before === undefined ? <Value v={l.value} chips={l.chips} /> : l.chips ? <>
            <span className="pond-before pond-side"><span className="pond-side-label">Before</span><Value v={l.before} chips other={l.value} side="before" /></span>
            <span className="pond-after pond-side"><span className="pond-side-label">After</span><Value v={l.value} chips other={l.before} side="after" /></span>
          </> : <>
            <span className="pond-before"><span className="sr-only">Before: </span><Value v={l.before} /></span>
            <span className="pond-after"><span aria-hidden>→ </span><span className="sr-only">After: </span><Value v={l.value} /></span>
          </>}</dd>
        </div>
      ))}
    </dl>
  );
}

/** Text that changed, line by line (+ added, − removed), or the whole text when there is no "before". */
function TextChange({ before, after, label }: { before: string | null; after: string; label: string }) {
  if (before === null) return <pre className="pond-card-pre">{after || "(empty)"}</pre>;
  return (
    <div className="playbook-text playbook-diff pond-card-pre" aria-label={label}>
      {lineDiff(before, after).map((l, n) => (
        <p key={n} className={`diff-${l.op}`}><span className="diff-mark" aria-hidden>{l.op === "add" ? "+" : l.op === "del" ? "−" : " "}</span>
          <span className="sr-only">{l.op === "add" ? "Added: " : l.op === "del" ? "Removed: " : ""}</span>{l.text || " "}</p>
      ))}
    </div>
  );
}

/** "Drafted from: an email (earlier in this conversation)" when the orchestrator had read outside text. */
export function DraftedFrom({ p }: { p: Pick<Proposal, "taint_source"> }) {
  const line = draftedFrom(p.taint_source);
  return line ? <p className="card-suggested"><Icon name="alert" size={14} /><span>{line}</span></p> : null;
}

/** A pond_agent card's preview: its lines, How it works folded, the passkey note and where it was drafted from. */
export function AgentPreview({ p, approveWord = "Approve" }: { p: Proposal; approveWord?: string }) {
  const how = instructionsOf(p.payload);
  const widen = wideningLine(agentWidening(p.payload), approveWord);
  return <>
    <CardLines lines={agentCardLines(p.payload)} />
    {how && <Fold label={how.before === null ? NEW_WORDS.showInstructions : "Show the change to How it works"}>
      <TextChange before={how.before} after={how.after} label="Changes to How it works" /></Fold>}
    {widen && <p className="card-reason pond-widen"><Icon name="lock" size={14} /><span>{widen}</span></p>}
    <DraftedFrom p={p} />
  </>;
}

/** A pond_skill card's preview: its lines (files as paths and sizes), the steps and each file's text folded. */
export function SkillPreview({ p }: { p: Proposal }) {
  const pay = rec(p.payload);
  const fields = rec(pay.fields);
  const before = pay.op === "change" ? rec(pay.before) : null;
  const files = Array.isArray(fields.files) ? fields.files.map(rec).filter((f) => str(f.path)) : [];
  return <>
    <CardLines lines={skillCardLines(p.payload)} />
    {"body" in fields && <Fold label={before ? "Show the change to the steps" : NEW_WORDS.showSteps}>
      <TextChange before={before ? str(before.body) : null} after={str(fields.body)} label="Changes to the steps" /></Fold>}
    {files.map((f) => <Fold key={str(f.path)} label={`${NEW_WORDS.showText}: ${str(f.path)}`}>
      <pre className="pond-card-pre pond-code">{str(f.text)}</pre></Fold>)}
    <DraftedFrom p={p} />
  </>;
}

/** The card in Decisions (and in the orchestrator's conversation): the preview, then Approve (the passkey when the server asks)
 * and No. A refusal (the agent changed since, a name taken since, the limit) shows the server's words; the card
 * stays open. */
export function PondCard({ p, head, busy, setBusy, setError, approve, dismiss, onEdit, notes }: {
  p: Proposal; head: React.ReactNode; busy: boolean; setBusy: (b: boolean) => void; setError: (e: string | null) => void;
  approve: () => Promise<unknown>; dismiss: () => void; onEdit?: (text: string, p: Proposal) => void; notes: React.ReactNode;
}) {
  const word = approveWord(p);
  const ok = p.kind === "pond_skill" ? skillCardLines(p.payload).length > 0 : agentCardLines(p.payload).length > 0;
  const go = async () => {
    setBusy(true);
    setError(null);
    try { await withStepUp(approve); }
    catch (e) { setError(e instanceof ApiError ? errorText(e, "Couldn't approve. Nothing was created or changed.") : NEW_WORDS.passkeyNotDone); }
    finally { setBusy(false); }
  };
  return (
    <div className="proposal pond-card">
      {head}
      <h3>{p.title}</h3>
      {!ok ? <p className="small bad">This card's details are missing, so it can't be approved.</p>
        : p.kind === "pond_skill" ? <SkillPreview p={p} /> : <AgentPreview p={p} approveWord={word} />}
      <p className="small muted">Nothing is created or changed until you tap {word}.</p>
      <div className="card-actions">
        <button className="primary big" disabled={busy || !ok || !p.nonce} onClick={go}>{busy ? "Saving…" : word}</button>
        {onEdit && <button className="big no" disabled={busy} onClick={() => onEdit(changeDraftText(p), p)}>Change</button>}
        <button className="big no" disabled={busy || !p.nonce} onClick={dismiss}>No</button>
      </div>
      {notes}
    </div>
  );
}
