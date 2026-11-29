// Outside services words (Release 3.4 Task 12, Figma row 12: 122:14356, 122:14561, 122:14775, 124:14587), kept apart
// from the screens so `npm run check` can test them. "Apollo" is a name: always capitalised. Every string here is
// shown as React text, never HTML. Nothing here ever sees an API key: the key field is read once, on submit, by the
// Connect card itself, and only its last four characters come back from the server.
import type { Citation, ConnectorAction, ConnectorStatus } from "./api.ts";
import { localDay, localTime } from "./localtime.ts";
import { orchName } from "./orchestrator.ts";

const UUID_PART = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
/** What a label derived from the calendar was read from ("idea:calendar:<id>" -> "Idea from your calendar"). */
const CALENDAR_FROM: Record<string, string> = {
  idea: "Idea", history: "Earlier messages", document: "Document", memory: "Memory note", chat: "Chat",
};

/** One taint label in words. Release 3.8: a calendar mark names whose calendar it is ("calendar:<user id>"): it reads
 * "Your calendar", and a label derived from one ("idea:calendar:<id>", "history:calendar:<id>") "Idea from your
 * calendar", "Earlier messages from your calendar". Final fix (Task 8 m1): a mark whose owner is not `viewer` (the
 * signed-in person's id) reads "a teammate's calendar" instead; a bare mark, or no viewer known, reads "your". A uuid
 * is never shown. */
function oneLabel(label: string, viewer?: string | null): string {
  if (label === "chat") return "From Chat";
  const raw = label.split(":");
  const at = raw.findIndex((x) => x.trim().toLowerCase() === "calendar");
  if (at >= 0) {
    const owner = raw[at + 1]?.trim();
    const theirs = !!viewer && !!owner && UUID_PART.test(owner) && owner.toLowerCase() !== viewer.toLowerCase();
    const whose = theirs ? "a teammate's calendar" : "your calendar";
    if (at === 0) return whose.charAt(0).toUpperCase() + whose.slice(1);
    const from = raw[0].trim().toLowerCase();
    return `${CALENDAR_FROM[from] ?? (from.charAt(0).toUpperCase() + from.slice(1))} from ${whose}`;
  }
  return raw.filter((x) => !UUID_PART.test(x.trim())).join(":").replace(/\bapollo\b/gi, "Apollo");
}
/** The taint sources on a card, as shown: "chat" reads "From Chat"; "apollo" (or a label derived from it, like
 * "history:apollo") is spelled "Apollo"; the calendar's labels in words (oneLabel, against `viewer`, the signed-in
 * person's id). Others stay as stored. */
export const taintLabel = (source: string, viewer?: string | null) =>
  source.split(", ").map((l) => oneLabel(l, viewer)).join(", ");

/** The catalog's action names in Settings' words (Figma 122:14356). An action this screen does not know keeps its
 * catalog name, so the card can never describe less than the catalog offers. */
const ACTION_WORDS: Record<string, string> = {
  apollo_search_people: "Search people",
  apollo_search_companies: "Search companies",
  apollo_enrich: "Enrich one person or company (spends Apollo credits)",
  "Sequences and enrolment": "Sequences and enrolling contacts",
  "Emails and tasks": "Sending email from Apollo",
};
export const actionLabel = (a: Pick<ConnectorAction, "name">) => ACTION_WORDS[a.name] ?? a.name;

/** "key ending …1234": never more than the last four characters, whatever the server sent. */
export function keyEnding(last4: string | null | undefined): string {
  const tail = typeof last4 === "string" ? last4.slice(-4) : "";
  return tail ? `key ending …${tail}` : "key stored";
}

export const capReached = (s: Pick<ConnectorStatus, "calls_today" | "cap">) => s.calls_today >= s.cap;
export const callsText = (s: Pick<ConnectorStatus, "calls_today" | "cap">) => `${Math.min(s.calls_today, s.cap)} of ${s.cap}`;
/** The meter's fill, 0-100. */
export const callsPercent = (s: Pick<ConnectorStatus, "calls_today" | "cap">) =>
  s.cap > 0 ? Math.max(0, Math.min(100, Math.round((s.calls_today / s.cap) * 100))) : 0;

/** Apollo's own figure from its last reply ("840 (from Apollo)"), or "Not reported" when it sent none. */
export const creditsText = (s: Pick<ConnectorStatus, "usage" | "name">) =>
  s.usage ? `${s.usage} (from ${s.name})` : "Not reported";

/** "Connected · key ending …1234 · since Tue 10 Nov". */
export function connectedLine(s: Pick<ConnectorStatus, "last4" | "connected_at">): string {
  return ["Connected", keyEnding(s.last4), s.connected_at ? `since ${localDay(s.connected_at)}` : ""].filter(Boolean).join(" · ");
}

/** The catalog card's footnote (the catalog's own host and cap). */
export function limitsText(s: Pick<ConnectorStatus, "hosts" | "cap" | "name">): string {
  const hosts = s.hosts?.length ? s.hosts.join(", ") : `${s.name}'s own address`;
  return `Only ${hosts}, a fixed address from the catalog. ${s.cap} calls a day per person. Results show in ${orchName()}’s answer `
    + `for 24 hours and are kept only when you save a lead. Never phones or personal emails; a work email only when `
    + `${s.name} marks it verified.`;
}

// --- the Connect card's outcomes ------------------------------------------------------------------------------

/** What the key field accepts before anything is sent (uacc.connect.KEY): 10 to 200 printable characters, no spaces. */
export const keyShapeOk = (value: string) => value.length >= 10 && value.length <= 200 && /^[\x21-\x7e]+$/.test(value);

export type ConnectProblem = "shape" | "refused" | "unreachable" | "passkey" | "closed" | "other";

/** Each outcome's words. None of them ever quotes the key; every one says the field was cleared. */
export function problemText(kind: ConnectProblem, name: string, serverText?: string): string {
  switch (kind) {
    case "shape": return `That doesn't look like a ${name} API key (10 to 200 characters, no spaces). Nothing was sent, and the field was cleared.`;
    case "refused": return `${name} refused this key. Nothing was stored, and the field was cleared.`;
    case "unreachable": return `${name} could not be reached to check the key. Nothing was stored, and the field was cleared. Try again in a minute.`;
    case "passkey": return "Your passkey check ran out. Confirm it’s you again; the field was cleared.";
    case "closed": return "This Connect card is no longer open (expired or already decided). Nothing was stored, and the field was cleared.";
    default: return `${serverText ? `${serverText.replace(/[.\s]+$/, "")}. ` : `Couldn't connect ${name}. `}Nothing was stored, and the field was cleared.`;
  }
}

/** Which outcome an error from POST /connect/{id}/key is. A network error (no status) counts as unreachable. */
export function problemOf(status: number | null, stepUp: boolean): ConnectProblem {
  if (status === null || status === 0) return "unreachable";
  if (status === 401 && stepUp) return "passkey";
  if (status === 422) return "refused";
  if (status === 502 || status === 504 || status === 503) return "unreachable";
  if (status === 409) return "closed";
  return "other";
}

/** "Passkey checked 10:41". */
export const passkeyCheckedText = (at: number) => `Passkey checked ${localTime(at)}`;

/** The passkey window the server opens (auth step-up): 10 minutes. */
export const STEP_UP_MS = 10 * 60_000;

/** "expires in 10 min" / "expires in 23 h" for a card's expiry. */
export function expiresText(iso: string, now: number): string {
  const left = Math.max(0, new Date(iso).getTime() - now);
  if (left >= 3600_000) return `expires in ${Math.round(left / 3600_000)} h`;
  return `expires in ${Math.max(1, Math.ceil(left / 60_000))} min`;
}

// --- Apollo results in an orchestrator answer ---------------------------------------------------------------------------

export interface ApolloRow {
  id: string; record: "person" | "company"; text: string;
  /** Best guesses for the Save as lead fields; the owner checks them before saving. */
  name: string; company: string; rest: string;
}

const A_CITE = /\[(A:[A-Za-z0-9]{1,64})\]/g;
const SPLIT = /\s*(?:,|\s[—–-]\s|\s·\s|\s\(|:\s)\s*/;

/** The rows of an answer that cite an Apollo record the server checked (a citation of kind apollo): one per record,
 * from the first line that cites it. The line is the orchestrator's own wording of Apollo's data: untrusted text. */
export function apolloRows(answer: string, citations: Pick<Citation, "id" | "kind">[] | undefined): ApolloRow[] {
  const known = new Map((citations ?? []).filter((c) => c.kind === "apollo").map((c) => [c.id, c]));
  const rows: ApolloRow[] = [];
  const seen = new Set<string>();
  for (const line of (answer ?? "").split("\n")) {
    const ids = [...line.matchAll(A_CITE)].map((m) => m[1]).filter((id) => known.has(id) && !seen.has(id));
    if (!ids.length) continue;
    const text = line.replace(/\[[A-Z]:[A-Za-z0-9_.:/-]+\]/g, "").replace(/\*\*/g, "").replace(/^\s*(?:[-*•]|\d+[.)])\s*/, "")
      .replace(/\s+/g, " ").replace(/\s+([.,;])/g, "$1").trim().replace(/[.;,]$/, "");
    if (!text) continue;
    for (const id of ids) {
      seen.add(id);
      const c = known.get(id) as Pick<Citation, "id" | "kind"> & { record?: string };
      const record = c.record === "company" ? "company" : "person";
      const [head, ...tail] = text.split(SPLIT);
      const rest = text.slice(head.length).replace(/^\s*(?:,|[—–-]|·|\(|:)\s*/, "").replace(/\)$/, "").trim();
      const at = rest.match(/\bat\s+(.+)$/i);
      const company = record === "company" ? head : (at ? at[1] : tail.length > 1 ? tail[tail.length - 1] : "").replace(/\)$/, "").trim();
      rows.push({ id, record, text, name: head.slice(0, 200), company: company.slice(0, 400), rest });
    }
  }
  return rows;
}

/** The Save as lead form's starting fields for a row. A company row names no person: the name starts empty (the owner types
 * who to follow up with) rather than repeating the company (Task 12 M-3). */
export function apolloPrefill(row: Pick<ApolloRow, "record" | "name" | "company">): { name: string; company: string } {
  return { name: row.record === "company" ? "" : row.name, company: row.company };
}

/** The notice that replaces a purged answer (Figma 124:14587). */
export function purgeText(purgedAt: string): string {
  return `Apollo results in this answer were removed after 24 hours (${localDay(purgedAt)}, ${localTime(purgedAt)}). `
    + "Leads you saved stay in Leads.";
}
