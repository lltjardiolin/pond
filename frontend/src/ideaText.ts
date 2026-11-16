// Ideas words (Release 3.4, Figma row 12: 116:13436, 116:13701, 116:13849), kept apart from the screen so `npm run check`
// can test them. Every string here is shown as React text, never HTML. A pending idea was saved by the orchestrator from a turn that
// read outside text (mail, Apollo, a document from Claude or ChatGPT): untrusted until an owner saves it.
import type { Idea, IdeaKind, IdeaStatus } from "./api.ts";
import { localDay } from "./localtime.ts";

import { orchName } from "./orchestrator.ts";
/** ideas.PARK_AFTER on the server (days). Pending ideas are deleted after leadText.PENDING_DAYS, the same 7 days. */
export const PARK_DAYS = 30;
const DAY_MS = 86400_000;

export const IDEA_STATUSES: IdeaStatus[] = ["active", "parked", "done"];
export const IDEA_STATUS_LABEL: Record<IdeaStatus, string> = { active: "Active", parked: "Parked", done: "Done" };
export const KINDS: IdeaKind[] = ["money", "webapp"];
/** Figma's words: "Money idea" is a kind of idea (a way to earn), never a figure. */
export const KIND_LABEL: Record<IdeaKind, string> = { money: "Money idea", webapp: "Web app" };
export const KIND_FILTER: Record<IdeaKind, string> = { money: "Money ideas", webapp: "Web apps" };
export const kindLabel = (k: string) => KIND_LABEL[k as IdeaKind] ?? k;

const days = (n: number) => `${n} day${n === 1 ? "" : "s"}`;

/** The row's second line after the kind: "touched 3 days ago", "untouched 31 days", "done Fri 6 Nov". */
export function touchedText(i: Pick<Idea, "status" | "days_untouched" | "touched_at">): string {
  const d = i.days_untouched;
  if (i.status === "done") return `done ${localDay(i.touched_at)}`;  // setting it done touched it
  if (i.status === "parked") return d >= 1 ? `untouched ${days(d)}` : "parked today";
  return d === 0 ? "touched today" : d === 1 ? "touched yesterday" : `touched ${d} days ago`;
}

/** "Money idea · touched 3 days ago". */
export const ideaSub = (i: Pick<Idea, "kind" | "status" | "days_untouched" | "touched_at">) => `${kindLabel(i.kind)} · ${touchedText(i)}`;

/** The amber row on an open parked idea. Editing a parked idea keeps it parked: only Active wakes it. */
export function parkedLine(i: Pick<Idea, "status" | "parked_by" | "parked_note" | "touched_at">): string | null {
  if (i.status !== "parked") return null;
  if (i.parked_note) {  // the hourly job parks it within the hour after 30 days untouched
    const on = localDay(new Date(i.touched_at).getTime() + PARK_DAYS * DAY_MS);
    return `Parked by the app on ${on} after ${PARK_DAYS} days untouched. Pick Active to wake it.`;
  }
  if (i.parked_by === "app") return "Parked by the app after 30 days untouched, and edited since. It stays parked: pick Active to wake it.";
  return "Parked by an owner. Pick Active to wake it.";
}

/** Where a pending idea came from: "the orchestrator suggested it after reading outside text · Money idea · ORBIT". */
export const pendingIdeaFrom = (i: Pick<Idea, "kind" | "venture">) =>
  `${orchName()} suggested it after reading outside text · ${kindLabel(i.kind)} · ${i.venture?.title ?? "No venture"}`;

/** Active first, then parked, then done; most recently touched first within each (the server's order). */
export function ordered(ideas: Idea[]): Idea[] {
  const rank: Record<IdeaStatus, number> = { active: 0, parked: 1, done: 2 };
  return ideas.map((x, n) => ({ x, n })).sort((a, b) => rank[a.x.status] - rank[b.x.status] || a.n - b.n).map((e) => e.x);
}

export type IdeaField = "title" | "kind" | "venture" | "next_step" | "document" | "form";

/** Which field a 422 rule text is about (the server's wording from ideas.py / policy.py). */
export function ideaFieldOf(message: string): IdeaField {
  const m = message.trim().toLowerCase();
  if (m.startsWith("a title")) return "title";
  if (m.startsWith("kind")) return "kind";
  if (m.startsWith("a next step")) return "next_step";
  if (m.includes("venture")) return "venture";
  if (m.includes("document")) return "document";
  return "form";
}

/** The rule text as a sentence. An amount gets the Figma words. */
export function ideaRefusal(message: string): string {
  const m = message.trim();
  if (/amount/i.test(m) && ["title", "next_step"].includes(ideaFieldOf(m))) return "Leave amounts out. Ideas carry no prices or figures.";
  if (!m) return m;
  const head = m[0].toUpperCase() + m.slice(1);
  return /[.!?]$/.test(head) ? head : `${head}.`;
}

/** "23", or "50+" when the documents page is full. */
export const docCount = (n: number, limit: number) => (n >= limit ? `${limit}+` : String(n));
