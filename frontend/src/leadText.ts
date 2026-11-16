// Leads words (Release 3.4, Figma row 12), kept apart from the screen so `npm run check` can test them. Every string
// here is shown as React text, never HTML. Lead names and companies may come from mail or Apollo: untrusted text.
import type { CatchupItem, Lead, LeadSource, LeadStatus } from "./api.ts";
import { localDay } from "./localtime.ts";

import { orchName } from "./orchestrator.ts";
/** leads.STALE_DAYS and leads.PENDING_DAYS on the server. */
export const STALE_DAYS = 5;
export const PENDING_DAYS = 7;
const DAY_MS = 86400_000;

export const STATUSES: LeadStatus[] = ["active", "won", "lost", "parked"];
export const STATUS_LABEL: Record<LeadStatus, string> = { active: "Active", won: "Won", lost: "Lost", parked: "Parked" };
/** "Apollo" is a name: always capitalised. */
export const SOURCE_LABEL: Record<LeadSource, string> = { mail: "Mail", apollo: "Apollo", owner: "Owner" };
export const sourceLabel = (s: string) => SOURCE_LABEL[s as LeadSource] ?? s;

/** Active, confirmed and no contact (mail or an agent's reply; else since it was saved) for 5+ days: the amber row. */
export const isStale = (l: Pick<Lead, "status" | "pending" | "days_since_contact">) =>
  l.status === "active" && !l.pending && l.days_since_contact >= STALE_DAYS;

const days = (n: number) => `${n} day${n === 1 ? "" : "s"}`;

/** The Last contact column: "No contact in 7 days" (amber), "No contact yet", "Today", "Yesterday", "2 days ago". */
export function contactText(l: Pick<Lead, "status" | "pending" | "days_since_contact" | "last_contact">): string {
  if (isStale(l)) return `No contact in ${days(l.days_since_contact)}`;
  if (!l.last_contact) return "No contact yet";
  const d = l.days_since_contact;
  return d === 0 ? "Today" : d === 1 ? "Yesterday" : `${d} days ago`;
}

/** The phone card's line: "Last contact 2 days ago", "Last contact today", or the stale / never words. */
export function contactLine(l: Pick<Lead, "status" | "pending" | "days_since_contact" | "last_contact">): string {
  const t = contactText(l);
  if (isStale(l) || !l.last_contact) return t;
  return `Last contact ${t === "Today" || t === "Yesterday" ? t.toLowerCase() : t}`;
}

/** Under Source: who saved it, for owners only (members see the source kind alone, ruling Q12). */
export function sourceDetail(l: Pick<Lead, "source" | "created_at" | "saved_by">, owner: boolean): string {
  if (!owner) return "";
  if (l.saved_by) return `saved by ${l.saved_by}`;
  return `saved ${localDay(l.created_at)}`;
}

/** "Deleted in 6 days if not saved": a pending lead is deleted PENDING_DAYS after it was found. */
export function pendingExpiry(createdAt: string, now: number): string {
  const left = PENDING_DAYS - Math.floor(Math.max(0, now - new Date(createdAt).getTime()) / DAY_MS);
  return left <= 0 ? "Deleted today if not saved" : `Deleted in ${days(left)} if not saved`;
}

/** Where a pending lead came from: "From mail · ORBIT", "From an Apollo search in the orchestrator · Globex". */
export function pendingFrom(l: Pick<Lead, "source" | "venture">): string {
  const where = l.source === "apollo" ? `From an Apollo search in ${orchName()}` : l.source === "mail" ? "From mail" : "Added in Pond";
  return `${where} · ${l.venture?.title ?? "No venture"}`;
}

/** "Ana Torres · Northwind Clinics", or the name alone. */
export const leadTitle = (l: Pick<Lead, "name" | "company">) => (l.company ? `${l.name} · ${l.company}` : l.name);

export type LeadField = "name" | "company" | "venture" | "next_step" | "email" | "form";

/** Which field a 422 rule text is about (the server's wording from leads.py / policy.py). */
export function fieldOf(message: string): LeadField {
  const m = message.trim().toLowerCase();
  if (m.startsWith("a lead")) return "name";
  if (m.startsWith("a company")) return "company";
  if (m.startsWith("a next step")) return "next_step";
  if (m.startsWith("the mail address")) return "email";
  if (m.includes("venture")) return "venture";
  return "form";
}

/** The rule text as a sentence. An amount in the next step gets the Figma words. */
export function refusalText(message: string): string {
  const m = message.trim();
  if (fieldOf(m) === "next_step" && /amount/i.test(m)) return "Leave amounts out. Leads carry no prices or deal values.";
  if (!m) return m;
  const head = m[0].toUpperCase() + m.slice(1);
  return /[.!?]$/.test(head) ? head : `${head}.`;
}

/** The 409 under Name: "Ana Torres at Northwind Clinics is already a lead in ORBIT. Open it instead." */
export function duplicateText(existing: Pick<Lead, "name" | "company" | "venture"> | null, fallback: string): string {
  if (!existing) return refusalText(fallback);
  const who = existing.company ? `${existing.name} at ${existing.company}` : existing.name;
  return `${who} is already a lead${existing.venture ? ` in ${existing.venture.title}` : ""}.`;
}

/** Same name and company, any case: the lead a 409 names (from the list the owner already has). */
export const sameLead = (leads: Lead[], name: string, company: string) => {
  const n = name.trim().replace(/\s+/g, " ").toLowerCase();
  const c = company.trim().replace(/\s+/g, " ").toLowerCase();
  return leads.find((l) => l.name.toLowerCase() === n && l.company.toLowerCase() === c) ?? null;
};

/** What "Ask the orchestrator to draft a follow-up" asks: the orchestrator's draft request takes the name from this list; nothing is sent. */
export const followUpAsk = (l: Pick<Lead, "name" | "venture">) =>
  `Ask ${l.venture ? `the ${l.venture.title} agent` : "the right agent"} to draft a follow-up to the lead "${l.name}". ` +
  "Don't send anything: I check the draft first.";

/** The banner when Leads opens from Catch me up: the line it showed. */
export const staleBanner = (n: number) => `Catch me up said: “${n} lead${n === 1 ? "" : "s"}, no contact in ${STALE_DAYS}+ days.”`;

/** Catch me up's stale-leads line ({tab: "leads", stale: 5}) as the link that opens Leads with that filter on. */
export function catchupLeadsLink(i: Pick<CatchupItem, "kind" | "link">): string | null {
  if (i.kind !== "stale_leads" || typeof i.link !== "object" || i.link?.tab !== "leads") return null;
  const n = i.link.stale;
  return `#leads?stale=${typeof n === "number" && Number.isInteger(n) && n >= 1 && n <= 365 ? n : STALE_DAYS}&from=catchup`;
}

/** "Mon 9 Nov" for a fact or a history row. */
export const leadDay = (iso: string) => localDay(iso);
