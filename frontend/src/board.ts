// The "What's happening" board (release 3.1, spec 15.2-15.4): the wording of the three indicator chips, the four
// stages and the item lines. Pure helpers (no React), checked by scripts/check-release3.ts. Every time is local.
// An agent's own words (reply excerpts) are never parsed here: they are passed through as plain text.
import type {
  Board, BoardAgent, BoardCanSend, BoardInstruction, BoardPlan, BoardPlanItem, BoardStuck, CanSend, SendCheck, Stages, TrustLabel,
} from "./api";
import type { IconName } from "./icons";
import { localDay, localDaysAhead, localTime, untilLabel } from "./localtime.ts";
import { orchName } from "./orchestrator.ts";

// The four trust labels (spec 6.7 item 7): icon, style and what each one means.
export const TRUST_CHIP: Record<TrustLabel, { icon: IconName; cls: string; hint: string }> = {
  "VERIFIED": { icon: "chipCheck", cls: "verified", hint: "Matched a live record the command center observed" },
  "OWNER-CONFIRMED": { icon: "chipUser", cls: "owner", hint: "You said or accepted this" },
  "AGENT-REPORTED": { icon: "chipBubble", cls: "agent", hint: "The agent says so; not checked" },
  "UNKNOWN": { icon: "chipAlert", cls: "unknown", hint: "No matching record: unverified" },
};

const lc = (s: string) => s.replace(/^./, (x: string) => x.toLowerCase());

export type ChipTone = "ok" | "warn" | "bad" | "idle" | "neutral";

/** "10:12" today, "Sun 16:40" this week, "Mon 9 Nov" before that (local). */
export function dayTime(iso: string | null | undefined, now: number): string {
  if (!iso) return "";
  const d = localDaysAhead(iso, now);
  if (d === 0) return localTime(iso);
  if (d >= -6 && d < 0) return `${localDay(iso).split(" ")[0]} ${localTime(iso)}`;
  return localDay(iso);
}

/** "4 min ago", "just now", "3 h ago": how long since a check. */
export function since(iso: string | null | undefined, now: number): string {
  if (!iso) return "never";
  const s = Math.round((now - new Date(iso).getTime()) / 1000);
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}

/** "2 days", "5 hours", "40 min": how long something has been stuck. */
export function spanWords(iso: string | null | undefined, now: number): string {
  if (!iso) return "";
  const s = Math.max(0, (now - new Date(iso).getTime()) / 1000);
  if (s >= 86400) { const d = Math.floor(s / 86400); return `${d} day${d === 1 ? "" : "s"}`; }
  if (s >= 3600) { const h = Math.floor(s / 3600); return `${h} hour${h === 1 ? "" : "s"}`; }
  return `${Math.max(1, Math.round(s / 60))} min`;
}

const TIMES = ["never", "once", "twice"];
export const nudgedWords = (n: number) => (n <= 0 ? "not nudged" : `nudged ${TIMES[n] ?? `${n} times`}`);

export const RUNTIME_NAME: Record<string, string> = { hermes: "Hermes", openclaw: "OpenClaw" };
export const runtimeName = (kind: string | null | undefined) => (kind ? RUNTIME_NAME[kind] ?? kind : "");

// --- the three chips -----------------------------------------------------------------------------------------

export interface Chip { key: "online" | "can_send" | "authorized"; title: string; value: string; tone: ChipTone }

export function onlineChip(a: Pick<BoardAgent, "online">, now: number): Chip {
  const s = a.online.state;
  const tone: ChipTone = s === "online" ? "ok" : s === "degraded" ? "warn" : s === "unknown" ? "idle" : "bad";
  return { key: "online", title: "Online", tone,
    value: `${a.online.label}${a.online.checked ? ` · checked ${since(a.online.checked, now)}` : " · not checked yet"}` };
}

/** Can send: will a new message go now. Busy only waits; the cap and a closed gate refuse. */
export function canSendChip(c: CanSend): Chip {
  const base = { key: "can_send" as const, title: "Can send" };
  if (c.ok) return { ...base, tone: "ok", value: `Yes · ${c.sent_today} of ${c.cap} today` };
  if (c.code === "busy") return { ...base, tone: "warn", value: c.busy_since ? `Busy since ${localTime(c.busy_since)}` : "Busy" };
  if (c.code === "cap") return { ...base, tone: "bad", value: `Daily limit · ${c.sent_today} of ${c.cap}` };
  // Release 3.3 (Figma row 11): an agent not yet enabled in config is a setup state, not a fault: amber, not red.
  if (c.code === "not_enabled") return { ...base, tone: "warn", value: `No · ${c.reason ?? "Sending not enabled in config"}` };
  return { ...base, tone: "bad", value: `No · ${c.reason ?? "can't send"}` };
}

/** Authorized: always the neutral border, so the three never read as one green light (the owner's ruling). */
export const authorizedChip = (a: Pick<BoardAgent, "authorized">): Chip =>
  ({ key: "authorized", title: "Authorized", tone: "neutral", value: a.authorized.text || "Fixed requests" });

export const chipsOf = (a: BoardAgent, now: number): Chip[] => [onlineChip(a, now), canSendChip(a.can_send), authorizedChip(a)];

/** The Can send sheet's headline. */
export function canSendTitle(c: CanSend): string {
  if (c.ok) return `Yes: ${c.sent_today} of ${c.cap} sent today`;
  if (c.code === "busy") return `Not right now: busy${c.busy_since ? ` since ${localTime(c.busy_since)}` : ""}`;
  if (c.code === "cap") return `No: daily limit reached (${c.sent_today} of ${c.cap})`;
  return `No: ${(c.reason ?? "can't send").replace(/^./, (x: string) => x.toLowerCase())}`;
}

/** What the Can send code means for new requests and cards (under the checks). */
export function canSendNote(name: string, c: CanSend): string {
  const others = "Other reasons you may see: “Sending not enabled in config”, “Version differs from the tested contract”, “Daily limit reached”.";
  if (c.ok) return `A new request goes to ${name} now. ${others}`;
  if (c.code === "busy") return `New requests and cards you approve wait, then go when ${name} is free. ${others}`;
  if (c.code === "cap") return `Nothing more goes to ${name} today. The limit resets at midnight (local).`;
  return `Nothing is sent to ${name} until this clears. A card still waits in Decisions; approving it is refused until then.`;
}

/** A check line with the runtime's name in place of "Version" ("Hermes 0.21.5 matches the tested contract"). */
export function checkText(ch: SendCheck, kind: string | null | undefined): string {
  const rt = runtimeName(kind);
  if (ch.key === "contract" && rt && ch.text.startsWith("Version ")) return `${rt} ${ch.text.slice("Version ".length)}`;
  return ch.text;
}

/** The checks to list in the sheet; an older server without `checks` gets one line from the reason. */
export function checksOf(c: BoardCanSend): SendCheck[] {
  if (c.checks?.length) return c.checks;
  if (c.ok) return [{ key: "cap", ok: true, text: `Under today's limit: ${c.sent_today} of ${c.cap}` }];
  return [{ key: (c.code ?? "enabled") as SendCheck["key"], ok: false, text: c.reason ?? "Can't send" }];
}

export const FREE_REQUEST_WORDS: Record<string, string> = {
  status: "Status check", today: "Today's work", open_items: "Open items", draft_followup: "A DRAFT follow-up",
  draft_lead_email: "A DRAFT email to a named lead",
};

export function planTodayWords(a: Pick<BoardAgent, "authorized">): string {
  const z = a.authorized;
  if (z.paused) return "Automations are paused: no plan goes out until you resume them.";
  if (z.plan_today === "approved") return `You approved today's plan${z.plan_at ? ` at ${localTime(z.plan_at)}` : ""}.`;
  if (z.plan_today === "waiting") return "Today's plan is waiting for you in Decisions.";
  if (z.plan_today === "skipped") return "Today's plan was skipped for this agent.";
  return "No plan today.";
}

/** "Juno can't be sent to now: busy since 09:12" (a Decisions row, Figma 67:8940). */
export function cantSendShort(name: string, c: CanSend | null | undefined): string | null {
  if (!c || c.ok) return null;
  if (c.code === "busy") return `${name} can't be sent to now: busy${c.busy_since ? ` since ${localTime(c.busy_since)}` : ""}`;
  if (c.code === "cap") return `${name} can't be sent to now: daily limit reached`;
  return `${name} can't be sent to now: ${(c.reason ?? "not reachable").replace(/^./, (x: string) => x.toLowerCase())}`;
}

/** The longer line on the open card (Figma 67:9026). */
export function cantSendLong(name: string, c: CanSend | null | undefined): string | null {
  const s = cantSendShort(name, c);
  if (!s || !c) return null;
  const head = s.replace("can't be sent to now", "can't be sent to right now");
  if (c.code === "busy") return `${head}. If you approve, it waits and goes when ${name} is free.`;
  if (c.code === "cap") return `${head}. Approving is refused until tomorrow.`;
  return `${head}. Approving is refused until ${name} can be sent to again.`;
}

// --- items -----------------------------------------------------------------------------------------------------

// Who an item came from. A card-less "loki" instruction is the orchestrator's own fixed request (no tap needed, the thing the
// Authorized chip allows); only a card or a Chat tag is the owner's word (review I-4).
const FROM: Record<string, string> = { chat: "From you in Chat", plan: "From the 07:00 plan", app: "From the app · status check" };
export const fromWords = (from: string | null | undefined, card?: boolean) =>
  from === "loki" ? (card ? `From you in ${orchName()}` : `From ${orchName()} · fixed request`) : FROM[from ?? ""] ?? `From ${orchName()}`;

/** "at 10:12" today, "on Sun 16:40" on another day. */
export const atWords = (iso: string, now: number) => (localDaysAhead(iso, now) === 0 ? `at ${dayTime(iso, now)}` : `on ${dayTime(iso, now)}`);

/** The Planned stage in words: whose word it is. */
export function plannedWords(r: { plan?: unknown; from: string | null | undefined; card?: boolean; at: string | null }, now: number): string {
  const when = r.at ? ` ${atWords(r.at, now)}` : "";
  if (r.plan) return `In the 07:00 plan.${r.at ? ` You approved it ${atWords(r.at, now)}.` : ""}`;
  if (r.card) return `You approved the card${when}.`;
  if (r.from === "loki") return `${orchName()} sent a fixed request (no card needed)${when}.`;
  if (r.from === "chat") return `You asked for it in Chat${when}.`;
  return `The app sent it${when}.`;
}

/** The Reported stage in words; a quote is the agent's own text, passed through. */
export function reportedWords(agent: string, status: string | null, at: string | null, quote: string | null | undefined, now: number): string {
  const head = at ? `${dayTime(at, now)} ` : "";
  if (quote) return `${head}${agent}: “${quote}”`;
  const words: Record<string, string> = { replied: `${agent} replied`, in_progress: `${agent} reports in progress` };
  return `${head}${words[status ?? ""] ?? `${agent} reports ${status ?? "back"}`}`;
}

/** "From you in the orchestrator · delivered Sun 16:40 · replied 10:31 · snoozed until 18:00 today". */
export function metaLine(i: { from: string; card?: boolean; sent_at: string | null; replied_at?: string | null; delivered: boolean | null;
  snoozed_until?: string | null }, now: number): string {
  const out = [fromWords(i.from, i.card)];
  if (i.delivered && i.sent_at) out.push(`delivered ${dayTime(i.sent_at, now)}`);
  if (i.replied_at) out.push(`replied ${dayTime(i.replied_at, now)}`);
  if (i.snoozed_until && Date.parse(i.snoozed_until) > now) out.push(`snoozed until ${untilLabel(i.snoozed_until, now)}`);
  return out.join(" · ");
}

/** "Stuck 2 days · nudged once · no reply after a status check". */
export const stuckLine = (s: Pick<BoardStuck, "since" | "nudges" | "reason">, now: number) =>
  [`Stuck${s.since ? ` ${spanWords(s.since, now)}` : ""}`, nudgedWords(s.nudges), s.reason].filter(Boolean).join(" · ");

/** The plan heading: "1 of 3 confirmed · 1 reports done · 1 blocked · 1 not delivered". */
export function planHeading(p: BoardPlan): string {
  const out = [`${p.confirmed} of ${p.total} confirmed`];
  if (p.reported_done) out.push(`${p.reported_done} reports done`);
  if (p.blocked) out.push(`${p.blocked} blocked`);
  if (p.not_delivered) out.push(`${p.not_delivered} not delivered`);
  return out.join(" · ");
}

/** Stage dots: what the track shows for each stage. */
export type StageState = "done" | "pending" | "failed";
export function stageStates(s: Stages): Record<keyof Stages, StageState> {
  return {
    planned: s.planned.done ? "done" : "pending",
    delivered: s.delivered.done ? "done" : s.delivered.done === false || s.delivered.reason ? "failed" : "pending",
    reported: s.reported.done ? "done" : "pending",
    confirmed: s.confirmed.done ? "done" : "pending",
  };
}

/** The line under an item: what the app knows, in "reports" words until the owner confirms. Quotes are the agent's own. */
export function instructionBody(i: BoardInstruction, agent: string, now: number): { text: string; tone?: "warn" | "bad" } {
  const quote = i.reply_excerpt_untrusted ? `: “${i.reply_excerpt_untrusted}”` : "";
  if (i.by === "owner") {
    return i.state === "done" ? { text: `You confirmed done${i.confirmed_at ? ` at ${dayTime(i.confirmed_at, now)}` : ""}` }
      : { text: "You marked it not done", tone: "warn" };
  }
  if (i.delivered === false || (i.delivered === null && i.delivered_reason)) {
    return { text: `Not delivered: ${lc(i.delivered_reason ?? "the app has no record of it reaching the agent")}`, tone: "bad" };
  }
  if (i.state === "done") return { text: `${agent} reports done${quote}` };
  if (i.state === "replied") return { text: `${agent} reports${quote || ": replied"}` };
  if (i.state === "stuck") return { text: `${agent} reports stuck${quote}`, tone: "warn" };
  if (i.state === "failed") return { text: "The run failed after it was delivered", tone: "bad" };
  if (i.state === "queued") return { text: "Waiting to send" };
  return { text: "Sent, no reply yet" };
}

export function planItemBody(i: BoardPlanItem, plan: BoardPlan, now: number): { text: string; tone?: "warn" | "bad" } {
  if (i.by === "owner") {
    return i.status === "done" ? { text: `You confirmed done${i.confirmed_at ? ` at ${dayTime(i.confirmed_at, now)}` : ""}` }
      : { text: "You marked it not done", tone: "warn" };
  }
  if (plan.delivered !== true && (plan.delivered === false || plan.delivered_reason)) {
    return { text: `Not delivered: ${lc(plan.delivered_reason ?? "the app has no record of it reaching the agent")}`, tone: "bad" };
  }
  if (i.line) return { text: i.line, tone: i.status === "blocked" ? "warn" : undefined };
  return { text: plan.delivered ? "No reply yet" : "Waiting to send" };
}

/** Confirm done / Not done on the card itself: only where the agent reports done and the owner has not decided. */
export const reportsDone = (x: { by: string | null; state?: string; status?: string }) =>
  x.by === "agent" && (x.state ?? x.status) === "done";

/** Today's plan, then earlier plans still waiting on the owner's Confirm (catch me up links to them too). */
export function plansOf(a: BoardAgent): BoardPlan[] {
  return [...(a.plan_today ? [a.plan_today] : []), ...(a.plans_open ?? [])];
}

/** Something on the board the owner can confirm or ask about: an instruction, a stuck one, or one plan item. */
export interface BoardItemRef {
  agent: BoardAgent; task_id: string; n: number | null; title: string; label: string; stages: Stages;
  inst?: BoardInstruction; stuck?: BoardStuck; plan?: BoardPlan; item?: BoardPlanItem;
}

/** Every item the agent reports done and the owner has not confirmed (Decisions rows, the orchestrator's note). */
export function reportedDoneItems(b: Board | null, now: number = Date.now()): BoardItemRef[] {
  if (!b) return [];
  const awake = (s: string | null | undefined) => !s || Date.parse(s) <= now;  // snoozed ones wait (review M-2)
  const out: BoardItemRef[] = [];
  for (const a of b.agents) {
    for (const i of a.working_on ?? []) if (reportsDone(i) && awake(i.snoozed_until)) out.push({ agent: a, task_id: i.task_id, n: null, title: i.title, label: i.label, stages: i.stages, inst: i });
    for (const p of plansOf(a)) {
      if (!awake(p.snoozed_until)) continue;
      for (const it of p.items) {
        if (reportsDone(it)) out.push({ agent: a, task_id: p.task_id, n: it.n, title: it.text, label: it.label, stages: it.stages, plan: p, item: it });
      }
    }
  }
  return out;
}

export function stuckItems(b: Board | null, now: number): BoardItemRef[] {
  if (!b) return [];
  return b.agents.flatMap((a) => (a.stuck ?? []).filter((s) => !s.snoozed_until || Date.parse(s.snoozed_until) <= now)
    .map((s): BoardItemRef => ({ agent: a, task_id: s.task_id, n: null, title: s.title, label: s.label, stages: s.stages, stuck: s })));
}

/** Find an item from a deep link (#agents?item=<task>&n=<n>). */
export function findItem(b: Board | null, task: string, n: number | null): BoardItemRef | null {
  if (!b) return null;
  for (const a of b.agents) {
    for (const p of plansOf(a)) {
      if (p.task_id !== task) continue;
      const it = p.items.find((x) => x.n === n) ?? (n === null ? p.items[0] : undefined);
      if (it) return { agent: a, task_id: task, n: it.n, title: it.text, label: it.label, stages: it.stages, plan: p, item: it };
    }
    const s = (a.stuck ?? []).find((x) => x.task_id === task);
    if (s) return { agent: a, task_id: task, n: null, title: s.title, label: s.label, stages: s.stages, stuck: s };
    const i = (a.working_on ?? []).find((x) => x.task_id === task);
    if (i) return { agent: a, task_id: task, n: null, title: i.title, label: i.label, stages: i.stages, inst: i };
  }
  return null;
}

/** Not delivered lines for the Overview's catch-up (Figma 65:8701): "Not delivered: first email to Dana Hill (Juno busy)". */
export function notDelivered(b: Board | null): { key: string; agent: string; title: string; why: string; link: string }[] {
  if (!b) return [];
  const short = (a: BoardAgent) => (a.can_send.code === "busy" ? `${a.name} busy` : a.name);
  const out: { key: string; agent: string; title: string; why: string; link: string }[] = [];
  for (const a of b.agents) {
    for (const i of a.working_on ?? []) {
      if (i.delivered === false || (i.delivered === null && i.delivered_reason)) {
        out.push({ key: i.task_id, agent: a.name, title: i.title, why: short(a), link: `#agents?item=${i.task_id}` });
      }
    }
    const p = a.plan_today;
    if (p && p.delivered !== true && (p.delivered === false || p.delivered_reason)) {
      for (const it of p.items) out.push({ key: `${p.task_id}:${it.n}`, agent: a.name, title: it.text, why: short(a), link: `#agents?item=${p.task_id}&n=${it.n}` });
    }
  }
  return out;
}

/** The Overview pill: "3 online · 2 can send · 3 plans approved", each with its own tone. */
export function countsPill(b: Board): { n: number; text: string; tone: ChipTone }[] {
  const c = b.counts;
  const tone = (n: number): ChipTone => (n >= c.agents ? "ok" : n === 0 ? "bad" : "warn");
  return [{ n: c.online, text: "online", tone: tone(c.online) }, { n: c.can_send, text: "can send", tone: tone(c.can_send) },
    { n: c.plans_approved, text: `plan${c.plans_approved === 1 ? "" : "s"} approved`, tone: tone(c.plans_approved) }];
}

/** "6 items · last Mon 9 Nov". */
export function doneWeekLine(done: NonNullable<BoardAgent["done_week"]>, now: number): string {
  if (!done.length) return "Nothing this week";
  const last = done[0].at;
  return `${done.length} item${done.length === 1 ? "" : "s"}${last ? ` · last ${dayTime(last, now)}` : ""}`;
}

// --- the evening report (spec 15.3): its five sections, plus "Reported, not cited" from the post-check ----------

export const REPORT_SECTIONS: { key: string; rx: RegExp; label?: TrustLabel }[] = [
  { key: "confirmed", rx: /^confirmed/i, label: "OWNER-CONFIRMED" },
  { key: "reported", rx: /^reported done/i, label: "AGENT-REPORTED" },
  { key: "stuck", rx: /^stuck/i },
  { key: "decision", rx: /^needs your decision/i },
  { key: "undelivered", rx: /^not delivered/i },
  { key: "uncited", rx: /^reported, not cited/i },
];
// The backend's section header (board._HEADER): the name, then only a count in any punctuation.
const SECTION_HEAD = /^[\s#*_>-]*(confirmed|reported done|stuck|needs your decision|not delivered|reported, not cited)(?![\w,])[^A-Za-z]*(?:items?)?[^A-Za-z]*$/i;

/** The report split at its section headers; each part keeps its citation chips (Answer). */
export function reportParts(answer: string): { head: string | null; key: string | null; count: string; body: string }[] {
  const parts: { head: string | null; key: string | null; count: string; body: string }[] = [{ head: null, key: null, count: "", body: "" }];
  for (const line of answer.split("\n")) {
    const m = SECTION_HEAD.exec(line);
    if (m) {
      const name = m[1];
      const sec = REPORT_SECTIONS.find((s) => s.rx.test(name));
      parts.push({ head: name, key: sec?.key ?? null, count: (line.slice(line.toLowerCase().indexOf(name.toLowerCase()) + name.length).match(/\d+/) ?? [""])[0], body: "" });
    } else {
      const p = parts[parts.length - 1];
      p.body += (p.body ? "\n" : "") + line;
    }
  }
  return parts.filter((p) => p.head || p.body.trim());
}


/** A report section's lines; a line that starts with a board agent's name and ":" splits into agent | text (Figma
 * 66:9053). Anything else stays one column. Deterministic: only names the board gave count. */
export function reportRows(body: string, agents: string[]): { agent: string | null; text: string }[] {
  return body.split("\n").filter((l) => l.trim()).map((line) => {
    const m = /^\s*[-*•]?\s*(?:\*\*)?([A-Za-z][\w .'-]{0,40}?)(?:\*\*)?\s*:\s*(.+)$/.exec(line);
    const name = m && agents.find((a) => a.toLowerCase() === m[1].trim().toLowerCase());
    return name && m ? { agent: name, text: m[2] } : { agent: null, text: line.trim() };
  });
}
