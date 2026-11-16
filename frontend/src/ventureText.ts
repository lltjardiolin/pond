// Settings → Ventures words (release 3.3), kept apart from the component so `npm run check` can test them. Every
// string here is shown as text, never HTML.
import type { Integration, Venture, VentureOption } from "./api.ts";
import { localDay } from "./localtime.ts";

/** "Atlas · ORBIT": the agent's name from the response and its integration's company; the bare key when the agent is
 * no longer in config (a mapped key may outlive its integration). */
export function agentLabel(key: string, agents: { agent_key: string; agent: string }[], integrations: Integration[]): string {
  const name = agents.find((a) => a.agent_key === key)?.agent;
  if (!name) return key;
  const company = integrations.find((i) => i.id === key.split(":", 1)[0])?.display_name;
  return company && company !== name ? `${name} · ${company}` : name;
}

/** The backend's own message (policy.venture_title_problem, or "x is already mapped to Y") as a sentence: first letter
 * up unless the message starts with a mail address, and a closing full stop. The wording is the backend's. */
export function sentence(message: string): string {
  const m = message.trim();
  if (!m) return m;
  const first = m.split(/\s/, 1)[0];
  const head = first.includes("@") ? m : m[0].toUpperCase() + m.slice(1);
  return /[.!?]$/.test(head) ? head : `${head}.`;
}

/** "#old-pilot-project · archived Mon 2 Nov". */
export const archivedLine = (v: Pick<Venture, "slug" | "archived_at">) =>
  v.archived_at ? `#${v.slug} · archived ${localDay(v.archived_at)}` : `#${v.slug}`;

/** True when the venture maps nothing: its scorecard row shows — everywhere. */
export const mapsNothing = (v: Pick<Venture, "agent_keys" | "mail_accounts">) => !v.agent_keys.length && !v.mail_accounts;

/** What a read-only user sees for the mail accounts (the addresses go to owners only). */
export function accountCount(n: number): string {
  return n ? `${n} mail ${n === 1 ? "account" : "accounts"}` : "None";
}

/** Release 3.7: "also in Bravo, Charlie" under an agent's chip: the other active ventures it is in; null when none. */
export function alsoIn(key: string, ventures: Pick<Venture, "id" | "title" | "agent_keys" | "archived_at">[], selfId: string): string | null {
  const others = ventures.filter((o) => o.id !== selfId && !o.archived_at && o.agent_keys.includes(key)).map((o) => o.title);
  return others.length ? `also in ${others.join(", ")}` : null;
}

export const SHARED = "Shared";

export interface VentureChoice {
  /** What "For:" shows now: the card's venture (even one the agent has left), else Shared. */
  label: string;
  /** The card's venture is no longer one of the agent's: approval refuses it, the owner picks again. */
  stale: boolean;
  /** What the owner can pick: the agent's ventures, then Shared (not offered for an agent in exactly one venture). */
  choices: { id: string | null; title: string }[];
}

/** Release 3.7 (spec Part 1): the "For: <venture> ▾" picker on an open agent_message card, or null for none: shown
 * for an agent in two or more ventures, or when the card's venture is one the agent has left. */
export function cardVenture(p: { venture_id?: string | null; venture_title?: string | null; venture_options?: VentureOption[] }): VentureChoice | null {
  const opts = p.venture_options ?? [];
  const stale = !!p.venture_id && !opts.some((o) => o.id === p.venture_id);
  if (opts.length < 2 && !stale) return null;
  const label = p.venture_id ? (p.venture_title ?? "a venture") : SHARED;
  const choices = [...opts.map((o) => ({ id: o.id as string | null, title: o.title })),
    ...(opts.length === 1 ? [] : [{ id: null, title: SHARED }])];
  return { label, stale, choices };
}

/** The line under a stale "For:": the agent left the card's venture, so Approve waits for a new pick. */
export const staleLine = (agent: string, venture: string) =>
  `${agent} is no longer in ${venture}. Pick a venture, then approve.`;

/** Whether any agent is in two or more of these (active) ventures: the Chat header shows its venture picker then. */
export function sharedAgents(ventures: Pick<Venture, "agent_keys" | "archived_at">[]): boolean {
  const seen = new Set<string>();
  for (const v of ventures) {
    if (v.archived_at) continue;
    for (const k of new Set(v.agent_keys)) { if (seen.has(k)) return true; seen.add(k); }
  }
  return false;
}

/** Release 3.7 Task 5: a morning plan card entry: an agent, or a shared agent in one of its ventures (one plan task
 * per venture). Its key tells a shared agent's entries apart, so editing one never changes the other. */
export interface PlanEntryRef { agent_key: string; agent?: string; venture_id?: string | null; venture?: string | null }
export const planKey = (a: PlanEntryRef) => (a.venture_id ? `${a.agent_key}|${a.venture_id}` : a.agent_key);

/** The approve body's per-entry edits (uacc.api.proposal_routes.PlanEditIn): venture_id only on a shared agent's. */
export function planEdits(agents: PlanEntryRef[], edits: Record<string, string[]>) {
  return agents.filter((a) => planKey(a) in edits).map((a) => ({ agent_key: a.agent_key,
    ...(a.venture_id ? { venture_id: a.venture_id } : {}), items: edits[planKey(a)] }));
}

/** The card's agents, each once (a shared agent has an entry per venture). */
export const planAgentNames = (agents: { agent: string; agent_key: string }[]) =>
  [...new Map(agents.map((a) => [a.agent_key, a.agent])).values()];

/** Fix round 1: a shared agent's one Shared entry (no venture_id, venture "Shared"): a plan task with no venture. */
export const planShared = (a: PlanEntryRef) => !a.venture_id && a.venture === SHARED;

/** Where an entry's plan is for, in the card's edit and empty lines: " for Alpha", " for Shared work", or "". */
export const planScope = (a: PlanEntryRef) =>
  a.venture_id ? ` for ${a.venture ?? "this venture"}` : planShared(a) ? " for Shared work" : "";
