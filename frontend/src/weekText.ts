// The Review screen's and the Weekly plan card's words (release 3.3), kept apart from components so `npm run check`
// can test them. Every string here is shown as text, never HTML.
import type { Metric, Stages, WeekCard, WeekShared, WeekStage, WeekSummary, WeekVenture } from "./api.ts";
import { localDay, localNoon, localTime } from "./localtime.ts";

import { orchName } from "./orchestrator.ts";
export const METRICS: { key: Metric; label: string; short: string }[] = [
  { key: "delivered", label: "Delivered", short: "delivered" },
  { key: "replied", label: "Replied", short: "replied" },
  { key: "confirmed", label: "Confirmed done", short: "confirmed" },
  { key: "emails_sent", label: "Emails sent", short: "emails sent" },
  { key: "needs_reply", label: "Needs reply", short: "needs reply" },
];
export const WEEKLY_ITEMS_MAX = 7;   // per venture (uacc.weekly)
export const WEEKLY_ITEM_CHARS = 200;

/** A Monday ("2026-11-09") as an instant at local noon, for the day helpers. */
const noon = (day: string) => localNoon(day);
const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** "Week of Mon 9 Nov". */
export const weekOf = (day: string) => `Week of ${localDay(noon(day))}`;
/** "Mon 9 Nov 2026". */
export const dayWithYear = (day: string) => `${localDay(noon(day))} ${day.slice(0, 4)}`;
/** The Monday `days` after `day` ("2026-11-09" + 7 -> "2026-11-16"). */
export function addDays(day: string, days: number): string {
  const [y, m, d] = day.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
}

/** "—" when nothing is mapped for that count. */
export const metricText = (v: number | null | undefined) => (v === null || v === undefined ? "—" : String(v));

/** The line under a venture's name: its agents and (owners only) addresses, or "Nothing mapped". */
export function ventureSub(v: Pick<WeekVenture, "agents" | "addresses" | "mail_accounts">): string {
  const parts = [...v.agents, ...v.addresses];
  if (!parts.length && v.mail_accounts > 0) parts.push(plural(v.mail_accounts, "mail address", "mail addresses"));
  return parts.length ? parts.join(" · ") : "Nothing mapped";
}

/** "Not mapped: the webhook agent (agent) · 1 mail account", or null when everything is mapped. */
export function unmappedLine(u: { agents: string[]; addresses: number }): string | null {
  const parts = [...u.agents.map((a) => `${a} (agent)`)];
  if (u.addresses > 0) parts.push(plural(u.addresses, "mail account"));
  return parts.length ? `Not mapped: ${parts.join(" · ")}` : null;
}

/** "the webhook agent, shared: 3 tasks (2 replied, 1 confirmed)": a shared agent's tasks with no venture this week (Release 3.7;
 * the same words as the scorecard document). */
export function sharedLine(s: WeekShared): string {
  const extra = (["replied", "confirmed"] as const).filter((k) => s[k] > 0).map((k) => `${s[k]} ${k}`);
  return `${s.agent}, shared: ${plural(s.delivered, "task")}` + (extra.length ? ` (${extra.join(", ")})` : "");
}

/** The four-stage track's state for a weekly item's furthest stage (the stage words the scorecard counts). */
export function stagesOf(stage: WeekStage): Stages {
  const delivered = stage === "delivered" || stage === "reported" || stage === "confirmed";
  return {
    planned: { done: true, at: null },
    // null: no daily plan carried it yet (pending); false only when a daily plan did not reach the agent
    delivered: { done: stage === "not delivered" ? false : delivered ? true : null, at: null, reason: null },
    reported: { done: stage === "reported", at: null, status: null },
    confirmed: { done: stage === "confirmed", at: null },
  };
}

/** The trust chip a weekly item shows: none while it is only planned (on this screen OWNER-CONFIRMED means confirmed
 * done, so a planned item must not carry it). */
export const itemChip = (stage: WeekStage, label: string | null | undefined): string | null =>
  stage === "planned" || !label ? null : label;

/** "3 items · 1 confirmed · 1 reported · 1 delivered": a collapsed venture's summary (phone). */
export function stageSummary(items: { stage: WeekStage }[]): string {
  const order: WeekStage[] = ["confirmed", "reported", "delivered", "not delivered", "planned"];
  const counts = order.map((s) => [s, items.filter((i) => i.stage === s).length] as const).filter(([, n]) => n > 0);
  return [plural(items.length, "item"), ...counts.map(([s, n]) => `${n} ${s}`)].join(" · ");
}

/** A card's state in a few words: "card waiting", "plan approved Sat 14 Nov", "card expired", "skipped". */
export function cardWords(card: WeekCard | null): string | null {
  if (!card) return null;
  if (card.status === "proposed") return "card waiting";
  if (card.status === "approved") return `plan approved${card.decided_at ? ` ${localDay(card.decided_at)}` : ""}`;
  if (card.status === "expired") return "card expired";
  if (card.status === "dismissed") return "skipped";
  return "card refused";
}

/** A history row's second line. */
export function historySub(w: WeekSummary): string {
  const who = w.drafted_by === "planner" ? "The planner" : w.drafted_by === "loki" ? `Drafted by ${orchName()}; planner not available` : null;
  const parts = [who, cardWords(w.card) ?? (w.stored ? "scorecard only" : "no scorecard yet")].filter(Boolean);
  return parts.join(" · ");
}

/** "counted from Mon 00:00 to Fri 13 Nov 17:00" / "counted live to now (Fri 13 Nov 17:24)". */
export function countedLine(live: boolean, until: string | null | undefined): string {
  if (!until) return "Nothing counted yet.";
  const at = `${localDay(until)} ${localTime(until)}`;
  return live ? `This week, counted live to now (${at}). Counts only.`
    : `Counted from Mon 00:00 to ${at} from the app's own records. Counts only.`;
}

/** html.escape(quote=True) undone once: the planner's stored words are escaped inside <agent_content>. Never parsed as HTML. */
const ENTITIES: Record<string, string> = { "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": "\"", "&#x27;": "'", "&#39;": "'" };
export const unescapeOnce = (s: string) => s.replace(/&(?:amp|lt|gt|quot|#x27|#39);/g, (m) => ENTITIES[m]);

/** The app's stored "What the planner reports" turn: the words inside <agent_content>…</agent_content>, unescaped once, or
 * null when the answer is not in that form. The wrapper's own tags never reach the screen. */
export function agentReport(answer: string | null | undefined): string | null {
  const s = answer ?? "";
  const a = s.indexOf("<agent_content>"), b = s.lastIndexOf("</agent_content>");
  if (a < 0 || b < a) return null;
  return unescapeOnce(s.slice(a + "<agent_content>".length, b)).trim();
}

/** "What the planner reports, week of Mon 9 Nov 2026" questions are the app's own (uacc.weekly.PLANNER_HEAD). */
export const PLANNER_REPORT = /^What (\S+) reports, week of /;

/** The venture a 409 from approving names ("item 3 for ORBIT reaches outside the company; …"), or null. */
export function errorVenture(message: string, titles: string[]): string | null {
  const m = /^item \d+ for (.+?) (?:reaches outside|contains)/.exec(message) ?? /^(.+?): /.exec(message);
  if (!m) return null;
  return titles.find((t) => t === m[1]) ?? null;
}

/** One item per line: the problem with the owner's edit of one venture, or null. */
export function weeklyEditProblem(venture: string, items: string[]): string | null {
  if (items.length > WEEKLY_ITEMS_MAX) return `Up to ${WEEKLY_ITEMS_MAX} items for ${venture}; this has ${items.length}.`;
  const long = items.findIndex((t) => t.length > WEEKLY_ITEM_CHARS);
  if (long >= 0) return `Item ${long + 1} is ${items[long].length} characters; keep each under ${WEEKLY_ITEM_CHARS}.`;
  return null;
}
