import { orchName } from "./orchestrator.ts";
// Release 3.7 Task 8 (spec Part 2): agent sessions in Chat, the pure parts. The mode picker's note, the session
// header line, the round markers, the wrap-up's Make task states and "Edit in Chat". Every line is plain text built
// from the server's own fields; an agent's words never reach any of them (names come from the app's config).

export type SessionMode = "discuss" | "brainstorm" | "plan";
export const MODES: SessionMode[] = ["discuss", "brainstorm", "plan"];
export const MODE_NAME: Record<SessionMode, string> = { discuss: "Discuss", brainstorm: "Brainstorm", plan: "Plan" };
/** What each mode asks the agents, for the picker's menu (the spec's table, short). */
export const MODE_HINT: Record<SessionMode, string> = {
  discuss: "Views, then answers to each other",
  brainstorm: "Ideas, then building on each other's",
  plan: "Steps per agent, then one merged plan",
};
export const ROUNDS = 3;

/** The conversation's latest session (GET .../messages `session`). */
export interface ChatSession {
  id: string; mode: SessionMode; round: number; of: number; state: "running" | "stopped" | "ended"; agents: string[];
  round_started_at: string | null; wait_until: string | null; end_reason: string | null; ended_at: string | null;
  wrapup_state: "due" | "waiting" | "writing" | "done" | "failed" | null; wrapup_steps?: SessionStep[];
  /** Final fix (owner decision): the outside agents (the webhook agent) who summarize at the end, whether the rounds wait
   * for them, and the summary step ("open" while the session waits for the summary). */
  summarizers?: string[]; wait_outside?: boolean; summary_state?: "open" | "done" | "skipped" | null;
}

/** A round marker or a session note (a 'session' message's meta). */
export interface SessionNoteMeta {
  kind: "round" | "no_reply" | "skipped" | "not_sent" | "ended" | "no_wrapup" | "wrapup_failed" | "note" | "summary";
  session_id: string; mode: SessionMode; round?: number; of?: number; agents?: string[]; sent?: string[];
  cards?: { card_id: string; agent: string }[]; wait_minutes?: number; agent?: string; reason?: string;
}

/** A step of a Plan wrap-up (the orchestrator message's meta.session.steps). */
export interface SessionStep { n: number; agent: string; integration_id: string; profile_key: string; text: string; card_id: string | null }

const list = (names: string[]) => names.length <= 1 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;

/** The agents the owner's text tags, in order, each once: `@name` outside quoted lines ("> ...") and inline code, as the
 * server reads them (chat.agent_tags). `names`: the agents' names as the @ menu offers them. */
export function taggedAgents(text: string, names: string[]): string[] {
  const known = new Map(names.map((n) => [n.toLowerCase(), n]));
  const found: string[] = [];
  for (const line of text.split("\n")) {
    if (/^\s*>/.test(line)) continue;
    const bare = line.replace(/`[^`\n]*`/g, " ");
    for (const m of bare.matchAll(/(^|[^\w@./-])@([a-z0-9_-]+)(?![\w-])/gi)) {
      const name = known.get(m[2].toLowerCase());
      if (name && !found.includes(name)) found.push(name);
    }
  }
  return found;
}

/** The mode word right after the tags (`@atlas @juno discuss: ...`), as the server reads it; null when none. */
export function typedMode(text: string, names: string[]): SessionMode | null {
  const rx = new RegExp(`@(${names.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})(?![\\w-])`, "gi");
  const rest = (names.length ? text.replace(rx, " ") : text).replace(/^[\s,:;]+/, "");
  const m = /^(discuss|brainstorm|plan)\s*:/i.exec(rest);
  return m ? (m[1].toLowerCase() as SessionMode) : null;
}

/** The mode picker's line under the composer: what Send will do. `mode`: the picked mode (null: none), `tagged` the
 * agents the text tags, `running` whether a session already runs in this conversation. Final fix: `outside` the
 * tagged agents hosted outside the company (the webhook agent), `wait` whether the rounds wait for them (waitFor). */
export function pickerNote(mode: SessionMode | null, tagged: string[], running: boolean, outside: string[] = [],
  wait = false): { text: string; warn: boolean } | null {
  if (!mode) return null;
  if (running) return { text: "A session is running in this chat. Stop it before you start another.", warn: true };
  if (tagged.length < 2) {
    return { text: `Pick two or more agents for a ${MODE_NAME[mode]} session: type @ to tag them.${tagged.length === 1
      ? ` With only ${tagged[0]}, this is a normal tag.` : ""}`, warn: true };
  }
  const out = tagged.filter((a) => outside.includes(a));
  const tail = "Round 1 goes out as cards: one tap approves them all.";
  if (!out.length) return { text: `${MODE_NAME[mode]} session with ${list(tagged)}, up to ${ROUNDS} rounds. ${tail}`, warn: false };
  if (wait) {
    return { text: `${MODE_NAME[mode]} session with ${list(tagged)}, up to ${ROUNDS} rounds, waiting for ${list(out)} each `
      + `round; ${list(out)} also ${out.length === 1 ? "summarizes" : "summarize"} at the end. ${tail}`, warn: false };
  }
  return { text: `${MODE_NAME[mode]} session with ${list(tagged.filter((a) => !out.includes(a)))}, up to ${ROUNDS} rounds; `
    + `${list(out)} ${out.length === 1 ? "summarizes" : "summarize"} at the end. ${tail}`, warn: false };
}

/** Whether the topic tells the agents to wait for this outside agent ("wait for the webhook agent", any case, whole words), as the
 * server reads it (sessions.asks_to_wait). */
export function asksToWait(text: string, name: string): boolean {
  const n = name.trim().split(/\s+/).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join(" ");
  return n !== "" && new RegExp(`(?<!\\w)wait\\s+for\\s+${n}(?!\\w)`, "i").test(text);
}

/** The composer's "Wait for the webhook agent" toggle (final fix, the owner's decision): shown only when a mode is chosen and an
 * outside agent is tagged; null otherwise. `on`: the owner's toggle. With fewer than two company agents tagged the session
 * waits for their anyway (`forced`), and "wait for <name>" in the text turns it on too (`typed`); either way `checked`. */
export function waitFor(mode: SessionMode | null, tagged: string[], outside: string[], on: boolean, text: string):
  { label: string; checked: boolean; forced: boolean; typed: boolean } | null {
  const out = tagged.filter((a) => outside.includes(a));
  if (!mode || tagged.length < 2 || !out.length) return null;
  const forced = tagged.length - out.length < 2;
  const typed = out.some((a) => asksToWait(text, a));
  return { label: `Wait for ${list(out)}`, checked: on || forced || typed, forced, typed };
}

const minutes = (ms: number) => Math.max(0, Math.ceil(ms / 60000));

/** The session line in the conversation header, e.g. "Discuss · round 2 of 3 · waiting, 14 min left". `stop`: whether
 * Stop session is offered (only while it runs). */
export function headerLine(s: ChatSession, now: number): { text: string; stop: boolean; live: boolean } {
  const head = `${MODE_NAME[s.mode] ?? "Session"} · round ${s.round} of ${s.of}`;
  if (s.state === "running") {
    if (s.summary_state === "open") {  // final fix: the rounds are over; the outside agent's summary is awaited
      const left = s.wait_until ? minutes(Date.parse(s.wait_until) - now) : null;
      const who = list(s.summarizers?.length ? s.summarizers : ["the outside agent"]);
      return { text: `${head} · waiting for ${who}'s summary${left !== null ? `, ${left} min left` : ""}`, stop: true, live: true };
    }
    if (!s.round_started_at) return { text: `${head} · waiting for your approval`, stop: true, live: true };
    const left = s.wait_until ? minutes(Date.parse(s.wait_until) - now) : null;
    return { text: `${head} · waiting for replies${left !== null ? `, ${left} min left` : ""}`, stop: true, live: true };
  }
  const end = s.state === "stopped" ? `stopped in round ${s.round}` : endWords(s);
  const wrap = s.wrapup_state === "writing" || s.wrapup_state === "due" ? ` · ${orchName()} is writing the wrap-up`
    : s.wrapup_state === "waiting" ? ` · the wrap-up waits for ${orchName()}`
    : s.wrapup_state === "done" ? " · wrapped up" : "";
  return { text: `${MODE_NAME[s.mode] ?? "Session"} · ${end}${wrap}`, stop: false, live: wrap !== "" && s.wrapup_state !== "done" };
}

function endWords(s: ChatSession): string {
  switch (s.end_reason) {
    case "rounds_done": return `ended after round ${s.of}`;
    case "nothing_to_add": return `ended in round ${s.round}: nothing to add`;
    case "no_replies": return `ended in round ${s.round}: no replies`;
    default: return `ended in round ${s.round}`;
  }
}

/** Whether the screen should keep polling for this session: a round is open, or the wrap-up is on its way. */
export const sessionLive = (s: ChatSession | null | undefined): boolean =>
  !!s && (s.state === "running" || s.wrapup_state === "due" || s.wrapup_state === "waiting" || s.wrapup_state === "writing");

/** A round marker's line, e.g. "Round 2 of 3: Atlas, Juno · waiting for Juno". `replied`: the agents whose
 * reply to this round is in the conversation. */
export function markerLine(meta: SessionNoteMeta, s: ChatSession | null | undefined, replied: string[]): string {
  const n = meta.round ?? 1;
  const who = meta.agents ?? [];
  const head = `Round ${n} of ${meta.of ?? ROUNDS}: ${who.length ? who.join(", ") : "nobody"}`;
  if (!who.length) return head;
  const missing = who.filter((a) => !replied.includes(a));
  if (!missing.length) return `${head} · all replied`;
  const current = s && s.id === meta.session_id && s.round === n;
  if (current && s.state === "running") {
    if (n === 1 && !s.round_started_at) return `${head} · waiting for your approval`;
    return `${head} · waiting${missing.length < who.length ? ` for ${list(missing)}` : ""}`;
  }
  if (current && s.state === "stopped") return `${head} · stopped`;
  return `${head} · ${who.length - missing.length} of ${who.length} replied`;
}

/** The Stop session confirm. */
export function stopBody(s: ChatSession): string {
  if (s.state === "running" && s.summary_state === "open" && s.summarizers?.length) {  // final fix
    return `${list(s.summarizers)}'s summary card closes and nothing more is sent. A summary already on its way still `
      + `shows here. ${orchName()} then writes the wrap-up from the replies so far.`;
  }
  // polish (M-F): in default mode the summarizers take no round, so they are not named here
  const out = s.wait_outside ? [] : s.summarizers ?? [];
  const sent = s.agents.filter((a) => !out.includes(a));
  return `Nothing more is sent to ${list(sent.length ? sent : s.agents)}. Replies already on their way still show here. ${orchName()} then writes the `
    + "wrap-up from the replies so far.";
}

/** A Plan step's Make task state, from its card (null: none made yet). */
export function stepState(card: { status: string; expires_at?: string | null } | null | undefined, now: number):
  { label: string; can: boolean } {
  if (!card) return { label: "Make task", can: true };
  if (card.status === "approved") return { label: "Task sent", can: false };
  if (card.status === "proposed" && (!card.expires_at || Date.parse(card.expires_at) > now)) return { label: "Card open", can: false };
  return { label: "Make task again", can: true };
}

/** A draft-first refusal of Make task (409 detail {message, draft_first, agent, text, prefill}); null for any other. */
export function draftFirst(detail: unknown): { agent: string; text: string; message: string } | null {
  if (typeof detail !== "object" || detail === null) return null;
  const d = detail as { draft_first?: unknown; agent?: unknown; text?: unknown; message?: unknown };
  if (d.draft_first !== true || typeof d.agent !== "string" || typeof d.text !== "string") return null;
  return { agent: d.agent, text: d.text, message: typeof d.message === "string" ? d.message : "" };
}

/** Edit in Chat for a refused step (review M-6): the step's text is the orchestrator's, so it goes into the composer as a QUOTE of
 * the wrap-up message (the server keeps it in pending_quotes and taints the owner's next message with it), never as typed
 * text; the text box gets only the agent's tag, for the owner's own words. `quote` replaces the quote's text (the server's
 * is the whole wrap-up) with the one step, in the "> " lines Send posts. */
export function editInChat(step: { agent: string; text: string }): { tag: string; quote: string } {
  const lines = step.text.split("\n").map((ln) => (ln.trim() ? `> ${ln}` : ">")).join("\n");
  return { tag: `@${step.agent.toLowerCase()} `, quote: `${lines}\n` };
}

/** Why a refused step was refused, in the owner's words. */
export const DRAFT_FIRST_LINE = (): string => "This step messages someone, so the agent drafts it first. Edit in Chat puts the step "
  + `in your message as ${orchName()}'s words: write the request yourself, or ask for a draft.`;

/** Fix round 1: Edit in Chat on a second step of the same wrap-up keeps both steps quoted. Every step comes from one
 * message, so the server holds one pending quote for it; the chip shows each step quoted so far. `existing`: the
 * composer's quote of that message (null: none). A quote of the whole wrap-up (the owner's own Quote) already holds every
 * step, so it stays as it is (`keep`). */
export function mergeStepQuote(existing: { text: string; steps?: string[] } | null | undefined,
  step: { agent: string; text: string }): { text: string; steps: string[]; who: string } | { keep: true } {
  const own = editInChat(step).quote;
  if (existing && !existing.steps) return { keep: true };
  const steps = existing?.steps ?? [];
  const text = existing && existing.text.includes(own) ? existing.text : `${existing?.text ?? ""}${own}`;
  const agents = steps.includes(step.agent) ? steps : [...steps, step.agent];
  return { text, steps: agents, who: `${orchName()}'s plan step${agents.length === 1 && text === own ? "" : "s"} (${agents.join(", ")})` };
}

/** Fix round 1 (M4): each Make task button names its step for a screen reader. */
export const stepLabel = (action: string, step: { n: number; agent: string }) => `${action}: ${step.agent}, step ${step.n}`;

/** Fix round 1 (M3): the one polite announcement for a session change, or null when nothing new happened. `before`:
 * what was seen last ({note, state}); a first look at a conversation announces nothing. */
export function sessionAnnouncement(before: { note: string | null; state: string } | null,
  now: { note: string | null; noteText: string | null; state: string; stateText: string | null }): string | null {
  if (!before) return null;
  if (now.note && now.note !== before.note) return now.noteText;
  if (now.state !== before.state) return now.stateText;
  return null;
}
