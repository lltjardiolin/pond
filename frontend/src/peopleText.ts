// Release 3.4 (spec 18.4): who sees which tab, and the words Settings → People uses. Pure helpers, checked by
// scripts/check-people.ts. The server enforces every boundary; these only decide what the app offers.

export type Role = "owner" | "member";
export interface Viewer { role?: string | null; outside_hosted?: boolean }

/** Tabs only an owner gets: members have no orchestrator, Chat, Decisions, Mail or Tasks. */
const OWNER_TABS = new Set(["orchestrator", "chat", "decisions", "mail", "tasks"]);
/** Tabs an outside-hosted member (the webhook agent's sign-in) never gets, on top of the member rule. */
const NOT_OUTSIDE = new Set(["sessions", "documents", "leads", "ideas", "calendar"]);  // calendar: Release 3.8, never connects

export const isOwner = (v: Viewer) => v.role === "owner";

/** Whether this signed-in person gets the tab at all (a hash link to another tab opens Overview instead). */
export function tabAllowed(tab: string, v: Viewer): boolean {
  if (isOwner(v)) return true;
  if (OWNER_TABS.has(tab)) return false;
  return !(v.outside_hosted && NOT_OUTSIDE.has(tab));
}

/** Settings sections a member gets: Account, Devices (their own passkeys) and Notifications; Release 3.8 adds
 * Calendar (their own Google Calendar), except for the outside-hosted member, who never connects one. */
const MEMBER_SECTIONS = new Set(["account", "devices", "notifications", "calendar"]);
export const sectionAllowed = (section: string, v: Viewer) =>
  isOwner(v) || (MEMBER_SECTIONS.has(section) && !(section === "calendar" && v.outside_hosted));

const WORDS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"];
const countWord = (n: number) => WORDS[n] ?? String(n);

export interface VentureRef { id: string; title: string }

/** The ventures line on a person's row: an owner sees everything; a member sees their ventures only. */
export function venturesLine(role: string, ids: string[], all: VentureRef[]): { text: string; chips: string[] } {
  if (role === "owner") return { text: "All ventures (owner)", chips: [] };
  const mine = all.filter((v) => ids.includes(v.id));
  if (!mine.length) return { text: "No ventures yet: sees nothing", chips: [] };
  if (all.length > 1 && mine.length === all.length) return { text: `All ${countWord(all.length)} ventures`, chips: [] };
  return { text: "", chips: mine.map((v) => v.title) };
}

/** An owner's own "My ventures" filter, under their row: it hides, it never refuses. */
export function filterLine(ids: string[], all: VentureRef[]): string {
  const titles = all.filter((v) => ids.includes(v.id)).map((v) => v.title);
  return titles.length ? `My ventures filter: ${titles.join(", ")} (hides, never blocks).`
    : "My ventures filter: none chosen yet. Pick them in Edit.";
}

/** The "My ventures" line under a toggle: "Showing ORBIT, Globex, Initech · 3 of 7. It only hides; turn it off to see all." */
export function mineLine(titles: string[], total: number): string {
  if (!titles.length) return "";
  return `Showing ${titles.join(", ")}${total ? ` · ${titles.length} of ${total}` : ""}. It only hides; turn it off to see all.`;
}

/** What a PATCH /people/{id} should carry: only what changed (null when nothing did). */
export function personChanges(before: { role: string; venture_ids: string[]; outside_hosted: boolean },
  after: { role: string; venture_ids: string[]; outside_hosted: boolean }): Record<string, unknown> | null {
  const out: Record<string, unknown> = {};
  if (after.role !== before.role) out.role = after.role;
  const same = after.venture_ids.length === before.venture_ids.length && after.venture_ids.every((v) => before.venture_ids.includes(v));
  if (!same && after.role === "member") out.venture_ids = after.venture_ids;
  const outside = after.role === "member" && after.outside_hosted;
  if (outside !== before.outside_hosted) out.outside_hosted = outside;  // making someone an owner clears it
  return Object.keys(out).length ? out : null;
}

/** "1 invite waiting", "2 invites waiting". */
export const invitesWaiting = (n: number) => `${n} invite${n === 1 ? "" : "s"} waiting`;

/** A 403 from a member's boundary ("not in your ventures") as the app shows it. */
export const NOT_IN_VENTURES = "Not in your ventures";
