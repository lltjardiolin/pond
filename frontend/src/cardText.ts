// How each card kind is named and summarised (the orchestrator's cards, the Decisions list). Email cards are described only from
// their signed `payload` (never `instructions`, which sits outside the signed digest).
import {
  agentOf, companyOf, type EmailPayload, type Integration, type MorningPlanPayload, type PlaybookPayload, type Proposal,
} from "./api";
import { orchName } from "./orchestrator.ts";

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

export const kindOf = (p: Proposal) => p.kind ?? "agent_message";

export const KIND_LABEL: Record<string, string> = {
  agent_message: "Approval", email_send: "Send email", playbook: "Playbook", morning_plan: "Morning plan", reminder: "Reminder",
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
    return { eyebrow: "Morning plan · 07:00", title: `Today's changes for ${plural(plan.agents.length, "agent")}`,
      sub: `${plan.agents.map((a) => a.agent).join(", ")} · ${plural(itemCount(plan), "change")}` };
  }
  if (kind === "playbook") {
    const pb = playbookOf(p);
    if (!pb) return { eyebrow: "Playbook", title: p.title, sub: "" };
    const company = companyOf(pb.integration_id, integrations);
    return { eyebrow: `Playbook · ${pb.agent}${company ? ` · ${company}` : ""}`,
      title: pb.previous_text === null ? `Approve ${pb.agent}'s normal day` : `Change ${pb.agent}'s normal day`,
      sub: `${pb.base_version === null ? "Version 1" : `Replaces version ${pb.base_version}`} · drafted by ${orchName()}` };
  }
  const { agent, company } = agentOf(p, integrations);
  const left = p.expires_in_s ?? Math.max(0, (new Date(p.expires_at).getTime() - Date.now()) / 1000);
  return { eyebrow: `${KIND_LABEL[kind] ?? "Card"} · ${agent}${company ? ` · ${company}` : ""}`, title: p.title,
    sub: `Expires in ${left >= 3600 ? `${Math.round(left / 3600)}h` : `${Math.max(1, Math.round(left / 60))}m`}` };
}

/** Today's date in local as "YYYY-MM-DD" (the morning plan's `date`). */
export const localToday = (now = Date.now()) => new Date(now + 8 * 3600_000).toISOString().slice(0, 10);

/** What "Ask again" asks the orchestrator for an expired card: a fresh card for the same thing. Only the card id is named, never
 * its (model-written) title, so no card text becomes the owner's own words. */
export const askAgainText = (p: Proposal) =>
  `Card ${p.id} expired before I decided. Make a fresh card for the same thing with today's details.`;
