// Catch me up (spec 14.2): what changed since the owner last looked and what is waiting for them, with ages. Built by the
// server from stored data (no model call). Email subjects are never shown here: mail is counted, not quoted.
import { isUuid, type Catchup, type CatchupItem } from "../api";
import { Icon } from "../icons";
import { catchupLeadsLink } from "../leadText";
import { ageWords, localClock } from "../localtime";
import { CATCHUP_LINES } from "../studioText";

/** Away this long before the block shows again. */
export const CATCHUP_AWAY_MS = 30 * 60_000;

interface Line {
  key: string; text: string; age: number; warn?: boolean; link?: string | null; action?: string; leads?: string | null;
  /** Release 3.10 Task 12: a delivery's line opens the agent's Files tab at it. */
  files?: string | null;
}

/** Only the board links the server makes are followed (#agents?item=<task>&n=<n>). */
const boardLink = (link: CatchupItem["link"]) => (typeof link === "string" && /^#agents\?item=[0-9a-f-]{36}(&n=\d+)?$/i.test(link) ? link : null);
const leadsLink = catchupLeadsLink;
/** Release 3.10 Task 12: a delivery's link ({screen: "agents", pond, tab: "files", delivery}) as the page's address. */
function filesLink(link: CatchupItem["link"]): string | null {
  if (!link || typeof link !== "object" || link.screen !== "agents" || !isUuid(link.pond)) return null;
  return `#agents?pond=${link.pond}&tab=files${isUuid(link.delivery) ? `&delivery=${link.delivery}` : ""}`;
}

const who = (i: CatchupItem) => i.agent || "An agent";
const LATE_S = 86400;  // waiting a day or more is shown in gold

// Release 3.1: the server words tracker lines itself ("Atlas reports done: …", never plain "done" until the owner
// confirms); the fallbacks below keep the same wording for an older server.
function changedLine(i: CatchupItem): string {
  if (i.line) return i.line;
  switch (i.kind) {
    case "agent_reply": return `${who(i)} replied: ${i.title || "an instruction"}`;
    case "tracker_done": return `${who(i)} reports done: ${i.title || "an instruction"}`;
    case "tracker_stuck": return `${who(i)} is stuck on ${i.title || "an instruction"}`;
    case "document": return `New document: ${i.title}`;
    // Release 3.10 Task 12: the three fixed lines of a delivery (the server says them the same way)
    case "file_ready": case "file_saved": case "file_wait": return CATCHUP_LINES[i.kind](i.title);
    default: return i.title;
  }
}

function waitingLine(i: CatchupItem): string {
  if (i.kind !== "card" && i.line) return i.line;
  switch (i.kind) {
    case "reported_done": return `${who(i)} reports done: ${i.title || "an instruction"}`;
    case "card":
      if (i.card_kind === "morning_plan") return "Morning plan not approved yet";
      if (i.card_kind === "email_send") return `Email waiting to send: ${i.title}`;
      if (i.card_kind === "playbook") return i.title;
      return `Approve: ${i.title}`;
    case "tracker_stuck": return `${who(i)} stuck on ${i.title || "an instruction"}`;
    case "reminder": return `Reminder: ${i.title}`;
    default: return i.title;
  }
}

/** Mail needing a reply is one counted line ("3 emails need a reply, 1 from a VIP"), aged by the oldest. */
function mailLine(items: CatchupItem[]): Line | null {
  const mail = items.filter((i) => i.kind === "mail_needs_reply");
  if (!mail.length) return null;
  const vip = mail.filter((i) => i.vip).length;
  return { key: "mail", text: `${mail.length} email${mail.length === 1 ? " needs" : "s need"} a reply${vip ? `, ${vip} from a VIP` : ""}`,
    age: Math.max(...mail.map((i) => i.age_s)) };
}

function catchupLines(c: Catchup): { changed: Line[]; waiting: Line[] } {
  const changed = c.changed.filter((i) => i.kind !== "mail_needs_reply")
    .map((i): Line => ({ key: `${i.kind}:${i.id}:${i.n ?? ""}`, text: changedLine(i), age: i.age_s, link: boardLink(i.link), action: "Board",
      files: filesLink(i.link) }));
  const waiting = c.waiting.filter((i) => i.kind !== "mail_needs_reply")
    .map((i): Line => ({ key: `${i.kind}:${i.id}:${i.n ?? ""}`, text: waitingLine(i), age: i.age_s, warn: i.age_s >= LATE_S,
      link: boardLink(i.link), action: i.kind === "reported_done" ? "Confirm" : "Board", leads: leadsLink(i) }));
  const mail = mailLine([...c.changed, ...c.waiting]);
  if (mail) waiting.push(mail);
  return { changed, waiting };
}

const awayWords = (ms: number) => (ms >= 86400_000 ? `${Math.round(ms / 86400_000)}d` : ms >= 3600_000 ? `${Math.round(ms / 3600_000)}h`
  : `${Math.round(ms / 60_000)} min`);

export function CatchUpBlock({ data, decisions, onTellMore, onDecisions, onClose, onBoard }: {
  data: Catchup; decisions: number; onTellMore: () => void; onDecisions: () => void; onClose: () => void;
  /** Opens the board at an item (`#agents?item=…`), or the board itself. */
  onBoard?: (link?: string | null) => void;
}) {
  const { changed, waiting } = catchupLines(data);
  const away = new Date(data.now).getTime() - new Date(data.since).getTime();
  const list = (lines: Line[]) => (
    <ul className="cu-list">{lines.map((l) => (
      <li key={l.key}><i aria-hidden className={l.warn ? "cu-dot warn" : "cu-dot"} /><span className="grow">{l.text}</span>
        <span className={`cu-age${l.warn ? " warn" : ""}`}>{ageWords(l.age)}</span>
        {l.link && onBoard && <button type="button" className="link strong cu-go" onClick={() => onBoard(l.link)}>{l.action} ›</button>}
        {l.leads && <button type="button" className="link strong cu-go" onClick={() => { onClose(); location.hash = l.leads!.slice(1); }}>Leads ›</button>}
        {l.files && <button type="button" className="link strong cu-go" onClick={() => { onClose(); location.hash = l.files!.slice(1); }}>Files ›</button>}</li>
    ))}</ul>
  );
  return (
    <section className="catchup" aria-label="Catch me up">
      <div className="cu-head">
        <Icon name="clockGold" size={18} /><h2 className="grow">Catch me up</h2>
        <span className="small muted">Since {localClock(data.since)}<span className="wide-only-inline"> · you were away {awayWords(away)}</span></span>
        <button type="button" className="cu-close" aria-label="Close catch me up" onClick={onClose}>×</button>
      </div>
      {changed.length > 0 && <><p className="cu-label">What changed</p>{list(changed)}</>}
      {changed.length > 0 && waiting.length > 0 && <hr className="ch-divider" />}
      {waiting.length > 0 && <><p className="cu-label cu-label-gold">Waiting for you</p>{list(waiting)}</>}
      <div className="cu-links">
        <button type="button" className="link strong" onClick={onTellMore}>Tell me more</button>
        {decisions > 0 && <button type="button" className="link strong" onClick={onDecisions}>Open Decisions ({decisions})</button>}
        {onBoard && [...changed, ...waiting].some((l) => l.link) && <button type="button" className="link strong" onClick={() => onBoard()}>Open board</button>}
      </div>
    </section>
  );
}
