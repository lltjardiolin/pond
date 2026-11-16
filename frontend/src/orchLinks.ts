// Release 3.6 Task 6: "take me there" buttons and app-drawn panels under the orchestrator's answers. The server checks every id
// and makes each label from the app's own records; this side checks each hash again before it navigates, and loads a
// panel's rows itself from the app's own APIs. Pure helpers, checked by scripts/check-orch-links.ts.
import type { LeadStatus } from "./api.ts";

export interface OrchLink { target: string; hash: string; label: string }
export interface LeadsPanelArgs { status?: LeadStatus; venture_id?: string; venture?: string; stale_days?: number }
export interface WeeklyPlanPanelArgs { agent: string; venture_id?: string }
export type OrchPanel = { kind: "leads"; args: LeadsPanelArgs } | { kind: "weekly_plan"; args: WeeklyPlanPanelArgs };

export const PANEL_FAILED = "Couldn't load this list.";

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
// The only ten hashes an orchestrator button may open (the server's agent_tools.LINK_HASHES): nothing else, no extra params.
const LINK_HASH = new RegExp(`^#(?:leads\\?lead=${UUID}|documents\\?doc=${UUID}|agents\\?session=${UUID}`
  + `|orchestrator\\?(?:task|card|thread)=${UUID}|orchestrator\\?panel=reminders|week|leads|ideas)$`);

export function linkHashOk(hash: unknown): hash is string {
  return typeof hash === "string" && LINK_HASH.test(hash);
}

/** Opens a hash the app made, checked again here first; anything else is ignored. */
export function go(hash: string): boolean {
  if (!linkHashOk(hash)) return false;
  location.hash = hash;
  return true;
}

/** The buttons of a turn worth showing: well-formed, a hash the app knows, at most three. */
export function shownLinks(links: unknown): OrchLink[] {
  if (!Array.isArray(links)) return [];
  return links.filter((l): l is OrchLink => !!l && typeof l === "object" && linkHashOk((l as OrchLink).hash)
    && typeof (l as OrchLink).label === "string" && (l as OrchLink).label.length > 0).slice(0, 3);
}

const STATUSES: readonly string[] = ["active", "won", "lost", "parked"];
const isUuid = (s: unknown): s is string => typeof s === "string" && new RegExp(`^${UUID}$`, "i").test(s);

/** GET /api/v2/leads with the panel's filters (only well-formed ones). */
export function leadsQuery(a: LeadsPanelArgs): string {
  const q = new URLSearchParams();
  if (a.status && STATUSES.includes(a.status)) q.set("status", a.status);
  if (isUuid(a.venture_id)) q.set("venture", a.venture_id);
  if (Number.isInteger(a.stale_days) && a.stale_days! >= 1 && a.stale_days! <= 365) q.set("stale_days", String(a.stale_days));
  const s = q.toString();
  return `/api/v2/leads${s ? `?${s}` : ""}`;
}

const STATUS_WORD: Record<string, string> = { active: "active", won: "won", lost: "lost", parked: "parked" };

/** The panel's heading: what it lists, in the app's words (the venture title is the app's own record). */
export function panelTitle(p: OrchPanel): string {
  if (p.kind === "weekly_plan") return `${p.args.agent}'s plan this week`;
  const bits = ["Leads"];
  if (p.args.venture) bits.push(p.args.venture);
  if (p.args.status) bits.push(STATUS_WORD[p.args.status] ?? p.args.status);
  if (p.args.stale_days) bits.push(`no contact ${p.args.stale_days}+ days`);
  return bits.join(" · ");
}

/** The leads the orchestrator's list_leads would show: confirmed only (the owner's GET also returns the pending ones). */
export function panelLeads<T extends { pending: boolean }>(rows: T[]): T[] {
  return rows.filter((r) => !r.pending);
}

/** The venture of this week's scorecard that a weekly_plan panel names: by its id, else the agent's name. */
export function planVenture<V extends { venture_id: string; agents: string[] }>(ventures: V[], a: WeeklyPlanPanelArgs): V | null {
  if (a.venture_id) return ventures.find((v) => v.venture_id === a.venture_id) ?? null;
  const name = a.agent.trim().toLowerCase();
  return ventures.find((v) => v.agents.some((x) => x.toLowerCase() === name)) ?? null;
}
