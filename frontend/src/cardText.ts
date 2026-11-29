// How each card kind is named and summarised (the orchestrator's cards, the Decisions list). Email cards are described only from
// their signed `payload` (never `instructions`, which sits outside the signed digest).
import {
  agentOf, companyOf, type EmailPayload, type Integration, type MorningPlanPayload, type PlaybookPayload, type Proposal,
  type WeeklyPlanPayload, type WeeklyVenture,
} from "./api";
import { localOffsetMs } from "./localtime.ts";
import { orchName } from "./orchestrator.ts";
import { calendarSummary } from "./calendarText";
import { agentWidening } from "./pondText";
import { planAgentNames } from "./ventureText";

const strs = (v: unknown): string[] | null => (Array.isArray(v) && v.every((x) => typeof x === "string") ? v : null);
const str = (v: unknown): string | null => (typeof v === "string" ? v : null);

/** The email card's payload, or null when it is not the expected shape (the card then cannot be sent). */
export function emailOf(p: Proposal): EmailPayload | null {
  const x = (p.payload ?? {}) as Record<string, unknown>;
  const to = strs(x.to), cc = strs(x.cc) ?? [], bcc = strs(x.bcc) ?? [];
  const subject = str(x.subject), body = str(x.body), account = str(x.account_address);
  if (!to || subject === null || body === null || account === null) return null;
  return {
    account_id: str(x.account_id) ?? "", account_address: account, to, cc, bcc, subject, body,
    in_reply_to: str(x.in_reply_to), thread_key: str(x.thread_key), draft_id: str(x.draft_id) ?? "",
    new_addresses: strs(x.new_addresses) ?? [], tainted: x.tainted === true,
  };
}

export function playbookOf(p: Proposal): PlaybookPayload | null {
  const x = (p.payload ?? {}) as Record<string, unknown>;
  const text = str(x.text), agent = str(x.agent);
  if (text === null || agent === null) return null;
  return {
    agent_key: str(x.agent_key) ?? "", agent, integration_id: str(x.integration_id) ?? "", profile_key: str(x.profile_key) ?? "",
    playbook_id: str(x.playbook_id) ?? "", text, base_version: typeof x.base_version === "number" ? x.base_version : null,
    previous_text: str(x.previous_text),
  };
}

export function planOf(p: Proposal): MorningPlanPayload | null {
  const x = (p.payload ?? {}) as Record<string, unknown>;
  if (!Array.isArray(x.agents) || typeof x.date !== "string") return null;
  const agents = x.agents.filter((a): a is MorningPlanPayload["agents"][number] =>
    typeof a === "object" && a !== null && typeof (a as { agent_key?: unknown }).agent_key === "string"
    && Array.isArray((a as { diff_items?: unknown }).diff_items));
  return { date: x.date, agents, separate_cards: strs(x.separate_cards) ?? [] };
}

/** Release 3.3: the Weekly plan card's payload, or null when it is not the expected shape (it cannot be approved). */
export function weeklyOf(p: Proposal): WeeklyPlanPayload | null {
  const x = (p.payload ?? {}) as Record<string, unknown>;
  if (!Array.isArray(x.ventures) || typeof x.week_start !== "string") return null;
  const ventures = x.ventures.filter((v): v is WeeklyVenture => typeof v === "object" && v !== null
    && typeof (v as { venture_id?: unknown }).venture_id === "string" && typeof (v as { title?: unknown }).title === "string"
    && Array.isArray((v as { items?: unknown }).items));
  return { week_start: x.week_start, drafted_by: x.drafted_by === "planner" ? "planner" : "loki", ventures,
    separate_cards: strs(x.separate_cards) ?? [], notes: strs(x.notes) ?? [],
    // Older cards stored `unplanned` as titles only: kept for the "no items proposed" line, with no venture id
    // (so "Add items" cannot pick them).
    unplanned: Array.isArray(x.unplanned) ? x.unplanned.map((u) => typeof u === "string" ? { venture_id: "", title: u } : u)
      .filter((u): u is { venture_id: string; title: string } =>
        typeof u === "object" && u !== null && typeof (u as { venture_id?: unknown }).venture_id === "string"
        && typeof (u as { title?: unknown }).title === "string") : [] };
}

export const kindOf = (p: Proposal) => p.kind ?? "agent_message";

export const KIND_LABEL: Record<string, string> = {
  agent_message: "Approval", email_send: "Send email", playbook: "Playbook", morning_plan: "Morning plan", reminder: "Reminder",
  weekly_plan: "Weekly plan", connect: "Connect", calendar_event: "Calendar", calendar_share: "Calendar",
  pond_agent: "Pond agent", pond_skill: "Skill",
};

const expiresIn = (p: Proposal) => {
  const left = p.expires_in_s ?? Math.max(0, (new Date(p.expires_at).getTime() - Date.now()) / 1000);
  return left >= 3600 ? `${Math.round(left / 3600)}h` : `${Math.max(1, Math.round(left / 60))}m`;
};

const itemCount = (plan: MorningPlanPayload) => plan.agents.reduce((n, a) => n + a.diff_items.length, 0);
const plural = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;

/** The eyebrow, title and one line under it, for a row in Decisions. */
export function cardSummary(p: Proposal, integrations: Integration[]): { eyebrow: string; title: string; sub: string } {
  const kind = kindOf(p);
  if (kind === "email_send") {
    const e = emailOf(p);
    if (!e) return { eyebrow: "Send email", title: p.title, sub: "" };
    const all = [...e.to, ...e.cc, ...e.bcc];
    return { eyebrow: `Send email · ${e.account_address}`, title: e.subject || "(no subject)",
      sub: `To ${all[0] ?? "nobody"}${all.length > 1 ? ` and ${all.length - 1} more` : ""}` };
  }
  if (kind === "morning_plan") {
    const plan = planOf(p);
    if (!plan) return { eyebrow: "Morning plan · 07:00", title: p.title, sub: "" };
    const names = planAgentNames(plan.agents);  // Release 3.7 Task 5: a shared agent's entries name it once
    return { eyebrow: "Morning plan · 07:00", title: `Today's changes for ${plural(names.length, "agent")}`,
      sub: `${names.join(", ")} · ${plural(itemCount(plan), "change")}` };
  }
  if (kind === "weekly_plan") {
    const w = weeklyOf(p);
    const items = w ? w.ventures.reduce((n, v) => n + v.items.length, 0) : 0;
    return { eyebrow: "Weekly plan · Fri 17:00", title: p.title,
      sub: w ? `${w.drafted_by === "planner" ? "Proposed by the planner" : `Drafted by ${orchName()}; planner not available`} · ${plural(w.ventures.length, "venture")} · ${plural(items, "item")}` : "" };
  }
  if (kind === "playbook") {
    const pb = playbookOf(p);
    if (!pb) return { eyebrow: "Playbook", title: p.title, sub: "" };
    const company = companyOf(pb.integration_id, integrations);
    return { eyebrow: `Playbook · ${pb.agent}${company ? ` · ${company}` : ""}`,
      title: pb.previous_text === null ? `Approve ${pb.agent}'s normal day` : `Change ${pb.agent}'s normal day`,
      sub: `${pb.base_version === null ? "Version 1" : `Replaces version ${pb.base_version}`} · drafted by ${orchName()}` };
  }
  if (kind === "calendar_event" || kind === "calendar_share") return calendarSummary(kind, p.payload, p.title);  // Release 3.8
  if (kind === "pond_agent" || kind === "pond_skill") {  // Release 3.9 Task 10: the orchestrator's drafts; nothing leaves Pond
    const widen = kind === "pond_agent" && agentWidening(p.payload).length > 0;
    return { eyebrow: `${KIND_LABEL[kind]} · drafted by ${orchName()}`, title: p.title,
      sub: `${widen ? "Asks for your passkey · " : ""}Expires in ${expiresIn(p)}` };
  }
  if (kind === "connect") {  // Release 3.4: a Connect card names a service, never an agent
    const left = p.expires_in_s ?? Math.max(0, (new Date(p.expires_at).getTime() - Date.now()) / 1000);
    return { eyebrow: "Connect · outside service", title: p.title,
      sub: `Needs your API key and a passkey check · expires in ${left >= 3600 ? `${Math.round(left / 3600)}h` : `${Math.max(1, Math.round(left / 60))}m`}` };
  }
  const { agent, company } = agentOf(p, integrations);
  const left = p.expires_in_s ?? Math.max(0, (new Date(p.expires_at).getTime() - Date.now()) / 1000);
  return { eyebrow: `${KIND_LABEL[kind] ?? "Card"} · ${agent}${company ? ` · ${company}` : ""}`, title: p.title,
    sub: `Expires in ${left >= 3600 ? `${Math.round(left / 3600)}h` : `${Math.max(1, Math.round(left / 60))}m`}` };
}

/** Today's date in local as "YYYY-MM-DD" (the morning plan's `date`). */
export const localToday = (now = Date.now()) => new Date(now + localOffsetMs()).toISOString().slice(0, 10);

/** What "Ask again" asks the orchestrator for an expired card: a fresh card for the same thing. Only the card id is named, never
 * its (model-written) title, so no card text becomes the owner's own words. */
export const askAgainText = (p: Proposal) =>
  `Card ${p.id} expired before I decided. Make a fresh card for the same thing with today's details.`;
