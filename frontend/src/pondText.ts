// The Pond agent page's words (Release 3.9 Task 9) and the New agent sheet's and the orchestrator's agent and skill
// cards' (Task 10), kept apart from components so `npm run check` can test them
// (scripts/check-pond.ts). The owner never needs to read "system prompt", "container", "toolset" or "MCP": no string
// here says them (BANNED), and the check proves it. Tool group labels are the spec's words.
import { modelName } from "./api.ts";
import { localDay, localTime } from "./localtime.ts";
import { orchName, orchTag } from "./orchestrator.ts";

/** Words the app never shows (spec: "the owner never needs to know the words"). */
export const BANNED = ["system prompt", "container", "toolset", "MCP", "image", "scope", "OAuth", "pptxgenjs", "Remotion"];

export const emptyAgents = () => `No agents yet. Tell ${orchName()} what you need, or tap New agent.`;
export const NOT_SET_UP = "Sandbox not set up yet";
/** The server's words for an archived agent's Files changes (pond_routes.ARCHIVED_FILES). */
export const BRING_BACK = "Bring this agent back first.";
export const UNDO_SHOWN_MS = 10_000;  // the server allows 15 s (pond_agents.UNDO_S); the screen offers 10

/** The tool groups in the spec's order and words; `hint` says what turning one on lets the agent do. */
export const GROUPS: { id: string; label: string; hint: string }[] = [
  { id: "read_pond", label: "Read Pond", hint: "The board, sessions, tracker, documents and memory." },
  { id: "save", label: "Save notes and documents", hint: "Writes notes and documents into Pond, marked as its own." },
  { id: "reminders", label: "Reminders", hint: "Sets reminders for you." },
  { id: "leads_ideas", label: "Leads and ideas", hint: "Reads leads and ideas. Anything it adds waits for your OK." },
  { id: "read_email", label: "Read email", hint: "Reads your email, marked as outside content. Turning it on asks for your passkey." },
  { id: "draft_email", label: "Draft emails", hint: "Writes drafts only. You send them." },
  { id: "calendar", label: "Calendar", hint: "Sees your calendar. Turning it on asks for your passkey." },
  { id: "apollo", label: "Apollo lookups", hint: "Looks people and companies up with your Apollo key, within its daily limit. Only when you talk to it here." },
  { id: "sandbox", label: "Sandbox", hint: "Its own sealed computer for commands and files. It cannot reach the internet, Pond's data or another agent." },
  // Release 3.10: the spec's hint (decision 6). It implies Sandbox; at most 3 agents have it.
  { id: "studio", label: "Studio", hint: "Makes real files in its sandbox: decks (.pptx), documents (.docx), PDFs and videos (.mp4), and hands them to you to save to Google Drive." },
];

/** The model picker: claude_code.MODELS, the same order (scripts/check-pond.ts compares it with the backend's list).
 * The server refuses any other. */
export const MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1"];
export const DEFAULT_MODEL = "claude-sonnet-5-5";

export const groupLabel = (id: string): string => GROUPS.find((g) => g.id === id)?.label ?? id;

export type PondStatus = "active" | "paused" | "archived";
const STATUS_WORDS: Record<PondStatus, string> = { active: "Active", paused: "Paused", archived: "Archived" };
export const statusLabel = (s: PondStatus): string => STATUS_WORDS[s] ?? s;

export const savedText = (v: number): string => `Saved as version ${v}`;

/** "Version 3 · Sam · Tue 24 Nov 14:05 · How it works, Tools" (local time; the changer's name, else Pond). */
export function versionLine(v: { version: number; changed_by_name: string | null; changed_at: string; change_note: string | null }): string {
  const parts = [`Version ${v.version}`, v.changed_by_name || "Pond", `${localDay(v.changed_at)} ${localTime(v.changed_at)}`];
  if (v.change_note) parts.push(v.change_note);
  return parts.join(" · ");
}

// The server's name rules and words (pond_agents._check_name); the server checks again and has the final say.
const NAME_RE = /^[A-Za-z][A-Za-z0-9-]{1,39}$/;
const NAME_RULE = "The name is one word of 2 to 40 letters, numbers and dashes, starting with a letter.";
const NAME_PREFIXES = ["email", "apollo", "calendar", "sandbox"];
/** The orchestrator's name and Chat tag (instance settings), the chat engines, Pond itself and the Studio. */
const reserved = () => [orchName().toLowerCase(), orchTag(), "orchestrator", "claude", "chatgpt", "pond", "studio"];
export const NAME_HINT = "One word: letters, numbers and dashes. People tag it as @name in Chat.";

/** What is wrong with a name, in the server's words, or null. `taken`: lower-case names already in use. */
export function nameProblem(raw: string, taken: string[]): string | null {
  const name = raw.trim();
  if (!NAME_RE.test(name)) return NAME_RULE;
  const low = name.toLowerCase();
  if (NAME_PREFIXES.some((p) => low.startsWith(p))) return "The name cannot start with email, apollo, calendar or sandbox.";
  if (reserved().includes(low) || taken.includes(low)) return `The name ${name} is taken. Pick another.`;
  return null;
}

/** "1.2 MB", "950 bytes", "2 KB" (decimal units, one decimal at most). */
export function bytesLabel(n: number): string {
  if (n < 1000) return `${n} byte${n === 1 ? "" : "s"}`;
  const units = ["KB", "MB", "GB", "TB"];
  let v = n / 1000;
  let u = 0;
  while (v >= 1000 && u < units.length - 1) { v /= 1000; u += 1; }
  const shown = v >= 100 ? Math.round(v).toString() : (Math.round(v * 10) / 10).toString();
  return `${shown} ${units[u]}`;
}

/** "120 MB of 500 MB". The helper's cap is a whole number of MiB that it calls "500 MB": the cap is shown in those
 * words, so this line and the helper's "files are full (500 MB)" agree. */
export function usageLine(used: number, cap: number | null | undefined): string {
  if (!cap) return bytesLabel(used);
  const capWords = cap % 2 ** 20 === 0 ? `${cap / 2 ** 20} MB` : bytesLabel(cap);
  return `${bytesLabel(used)} of ${capWords}`;
}

const STEP_WORDS: Record<string, [string, string]> = {
  run_command: ["Ran a command", "Running a command"],
  read_file: ["Read a file", "Reading a file"],
  write_file: ["Wrote a file", "Writing a file"],
  edit_file: ["Changed a file", "Changing a file"],
  list_files: ["Listed files", "Listing files"],
  search_files: ["Searched files", "Searching files"],
  read_skill: ["Read a skill", "Reading a skill"],
  agents_status: ["Read the board", "Reading the board"],
  tracker: ["Read the tracker", "Reading the tracker"],
  recent_sessions: ["Read recent sessions", "Reading recent sessions"],
  read_session: ["Read a session", "Reading a session"],
  read_agent_reply: ["Read an agent's reply", "Reading an agent's reply"],
  search_documents: ["Searched documents", "Searching documents"],
  read_document: ["Read a document", "Reading a document"],
  search_memory: ["Searched memory", "Searching memory"],
  memory_links: ["Read memory links", "Reading memory links"],
  save_document: ["Saved a document", "Saving a document"],
  remember: ["Saved a note", "Saving a note"],
  create_reminder: ["Set a reminder", "Setting a reminder"],
  list_leads: ["Read leads", "Reading leads"],
  save_lead: ["Added a lead for your OK", "Adding a lead"],
  list_ideas: ["Read ideas", "Reading ideas"],
  save_idea: ["Added an idea for your OK", "Adding an idea"],
  search_email: ["Searched email", "Searching email"],
  read_email: ["Read an email", "Reading an email"],
  draft_email: ["Drafted an email", "Drafting an email"],
  draft_reply: ["Drafted a reply", "Drafting a reply"],
  calendar_events: ["Read the calendar", "Reading the calendar"],
};

/** One step of the agent's turn in plain words: done ("Ran a command: command exit 0") or running ("Running a
 * command…"). An unknown tool shows its name with spaces. */
export function stepText(s: { tool: string; ok: boolean; summary: string }, running = false): string {
  const w = STEP_WORDS[s.tool];
  if (running) return `${w ? w[1] : s.tool.replace(/_/g, " ")}…`;
  const head = w ? w[0] : s.tool.replace(/_/g, " ");
  if (!s.summary) return head;
  // "wrote drafts/a.txt" under "Wrote a file": the summary already says it, once is enough
  const verb = head.split(" ")[0].toLowerCase();
  if (w && s.summary.toLowerCase().startsWith(`${verb} `)) return s.summary[0].toUpperCase() + s.summary.slice(1);
  return `${head}: ${s.summary}`;
}

/** An agent's skill names, whichever shape the server sent: an owner's attachments ({name}; null when the skill was
 * archived or is gone) or a member's plain names. */
export const skillNames = (a: { skills: ({ name: string | null } | string)[] }): string[] =>
  a.skills.map((s) => (typeof s === "string" ? s : s.name ?? WORDS.skillMissing));

/** A sandbox that is not ready, in a group switch's line: NOT_SET_UP only when there is no helper (or its state is
 * unknown); a helper that is there but slow or busy says its own words. `on`: the switch is on. */
export function sandboxDownLine(s: { set_up?: boolean; words: string }, on: boolean): string {
  const missing = s.set_up === false || !s.words;
  if (!on) return missing ? NOT_SET_UP : s.words;
  return missing ? WORDS.sandboxOnNotSetUp : `${s.words} The agent works without it until it answers; you can still turn it off.`;
}

/** The Files tab while the sandbox is not ready. */
export const filesDownLine = (s: { set_up?: boolean; words: string }): string =>
  s.set_up === false || !s.words ? `${NOT_SET_UP}. Until it is, the agent works without files.` : s.words;

/** A save refused because the agent changed elsewhere: the page now shows the newest version. */
export const STALE_REFRESHED = "This agent was changed somewhere else, so the page now shows the latest version. Check it and try again.";
export const STALE_REFRESHED_DRAFT = "This agent was changed somewhere else, so the page now shows the latest version. Your edits are kept: check them and save again.";

/** The page's fixed words, in one place. */
export const WORDS = {
  talkHead: "Talk",
  talkPlaceholder: "Tell it what you need…",
  newTalk: "New conversation",
  working: "Working…",
  stop: "Stop",
  emptyTalk: "Nothing said yet. Ask it something to start.",
  // Release 3.10 Task 12: the same rule as a delivery's mark (its own sandbox is not outside content)
  talkMarked: "It read outside content for this answer (email, the calendar, Apollo, a brand answer or another agent's words).",
  archivedBanner: "Archived: it takes no new work and is hidden from the board. Its history and files are kept.",
  archivedEdit: "Bring this agent back to change it.",
  archivedTalk: "Archived: bring it back to talk.",
  discardTitle: "Discard your changes to How it works?",
  discardBody: "Your edits are not saved yet. Leaving now drops them.",
  sandboxOnNotSetUp: "Sandbox not set up yet. The agent works without it until it is; you can still turn it off.",
  pausedBanner: "Paused: it takes no new work until you resume it.",
  archiveTitle: "Archive this agent?",
  archiveBody: "It stops taking new work and leaves the board. Its versions, conversations and files are kept, and you can bring it back.",
  deleteTitle: "Delete this file?",
  deleteBody: "The agent's copy is removed. This cannot be undone.",
  wipeTitle: "Wipe all files?",
  wipeBody: "Everything in this agent's sandbox is removed. This cannot be undone. Your passkey is needed.",
  restoreTitle: "Restore this version?",
  restoreBody: "A new version is made, copying this one. Nothing is lost: the current version stays in the list.",
  noSkills: "No skills attached. Attach one from the library below.",
  get noLibrary() { return `No other skills in the library yet. Add one in Settings, or ask ${orchName()} to write one.`; },
  noFiles: "No files yet. Upload one, or ask the agent to make one.",
  memberNote: "Read only: an owner changes how this agent works.",
  skillMissing: "archived or gone",
} as const;

// --- Release 3.9 Task 10: the New agent sheet and the orchestrator's agent and skill cards ---------------------------

/** What "Draft it" asks the orchestrator (the app writes it around the owner's words: sent as composed by the app). */
export const draftQuestion = (text: string): string =>
  `Draft a new Pond agent for me, following the build-an-agent skill. What it should do: ${text.trim()}`;
/** What "Change something" asks the orchestrator, in the same conversation (the old card is dismissed first). */
export const redraftQuestion = (text: string): string => `Change the draft agent: ${text.trim()}`;

/** One line of a card's preview. `before` is set on a change: the field's value before, `value` after. `chips`: the
 * value is a list shown as chips (tool group labels). Everything is plain text. */
export interface CardLine { label: string; value: string | string[]; before?: string | string[]; chips?: boolean }

type Rec = Record<string, unknown>;
const rec = (v: unknown): Rec | null => (v && typeof v === "object" && !Array.isArray(v) ? v as Rec : null);
const text = (v: unknown): string => (typeof v === "string" ? v : "");
const NONE = "None";
const pinWords = (pin: unknown): string => (typeof pin === "number" ? `Version ${pin}` : "Latest");
const toolLabels = (v: unknown): string[] => {
  const ids = Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
  // the spec's order, whatever order the card holds them in
  return [...GROUPS.filter((g) => ids.includes(g.id)).map((g) => g.label), ...ids.filter((id) => !GROUPS.some((g) => g.id === id))];
};
const skillLabels = (v: unknown): string[] => (Array.isArray(v) ? v : []).map((x) => {
  const s = rec(x) ?? {};
  const name = text(s.name) || WORDS.skillMissing;
  return typeof s.pin === "number" ? `${name} (version ${s.pin})` : name;
});
const orNone = (xs: string[]): string | string[] => (xs.length ? xs : NONE);

/** A Pond agent field as a card line's value. */
function agentValue(field: string, v: unknown): string | string[] {
  if (field === "model") return modelName(text(v)) || text(v);
  if (field === "tools") return orNone(toolLabels(v));
  if (field === "skills") return orNone(skillLabels(v));
  return text(v);
}
const AGENT_LINES: [string, string][] = [["name", "Name"], ["description", "What it does"], ["model", "Model"], ["tools", "Tools"],
  ["skills", "Skills"]];

/** A pond_agent card's preview (its payload, as Task 8 builds it): a new agent's Name, What it does, Model, Tools (as
 * chips) and Skills; a change's changed fields only, each before and after; an attach's agent, skill and version. How
 * it works is never a line: it is folded under "Show instructions" (instructionsOf). */
export function agentCardLines(payload: unknown): CardLine[] {
  const p = rec(payload);
  const fields = rec(p?.fields);
  if (!p || !fields) return [];
  if (p.op === "create") {
    return AGENT_LINES.map(([f, label]) => ({ label, value: agentValue(f, fields[f]), ...(f === "tools" ? { chips: true } : {}) }));
  }
  if (p.op === "change") {
    const before = rec(p.before) ?? {};
    return AGENT_LINES.filter(([f]) => f in fields).map(([f, label]) => ({
      label, before: agentValue(f, before[f]), value: agentValue(f, fields[f]), ...(f === "tools" ? { chips: true } : {}) }));
  }
  if (p.op === "attach" || p.op === "attach_loki") {
    const before = rec(p.before);
    return [{ label: "Agent", value: text(p.name) }, { label: "Skill", value: text(fields.skill) || WORDS.skillMissing },
      { label: "Version", value: pinWords(fields.pin), ...(before ? { before: pinWords(before.pin) } : {}) }];
  }
  return [];
}

/** How it works on a pond_agent card: the new text, and on a change the text before (null on a create). Null when the
 * card does not set it. */
export function instructionsOf(payload: unknown): { after: string; before: string | null } | null {
  const p = rec(payload);
  const fields = rec(p?.fields);
  if (!p || !fields || !("instructions" in fields) || (p.op !== "create" && p.op !== "change")) return null;
  return { after: text(fields.instructions), before: p.op === "change" ? text(rec(p.before)?.instructions) : null };
}

/** The labels of Read email and Calendar that approving this pond_agent card turns on: Approve then asks for the
 * passkey (the server's 401 step-up), as the agent page does. */
export function agentWidening(payload: unknown): string[] {
  const p = rec(payload);
  const fields = rec(p?.fields);
  if (!p || !fields || !Array.isArray(fields.tools)) return [];
  const before = p.op === "change" ? rec(p.before)?.tools : [];
  const was = new Set(Array.isArray(before) ? before : []);
  const after: unknown[] = fields.tools;
  return GROUPS.filter((g) => (g.id === "read_email" || g.id === "calendar") && after.includes(g.id) && !was.has(g.id))
    .map((g) => g.label);
}

/** "Approve asks for your passkey: it turns on Read email." ("" when nothing widens.) */
export function wideningLine(labels: string[], approve = "Approve"): string {
  if (!labels.length) return "";
  const what = labels.join(" and ");
  const cal = labels.includes("Calendar") ? " Calendar also lets it read your calendar." : "";
  return `${approve} asks for your passkey: it turns on ${what}.${cal}`;
}

const bytesOf = (s: string): number => new TextEncoder().encode(s).length;
/** Skill files as card lines show them: "path · size", from file texts ({path, text}) or sizes ({path, size}). */
const fileLabels = (v: unknown): string[] => (Array.isArray(v) ? v : []).map((x) => {
  const f = rec(x) ?? {};
  const size = typeof f.size === "number" ? f.size : bytesOf(text(f.text));
  return `${text(f.path)} · ${bytesLabel(size)}`;
});
const charsLabel = (s: string): string => `${s.length.toLocaleString("en-US")} character${s.length === 1 ? "" : "s"}`;
function skillValue(field: string, v: unknown): string | string[] {
  if (field === "body") return charsLabel(text(v));
  if (field === "files") return orNone(fileLabels(v));
  return text(v);
}
const SKILL_LINES: [string, string][] = [["name", "Name"], ["description", "When to use it"], ["body", "Steps"], ["files", "Files"]];

/** A pond_skill card's preview: a new skill's Name, When to use it, Steps (its length) and Files (paths and sizes);
 * a change's changed fields only, before and after. File texts and the steps themselves are never in a line: they
 * stay folded on the card, as plain text. */
export function skillCardLines(payload: unknown): CardLine[] {
  const p = rec(payload);
  const fields = rec(p?.fields);
  if (!p || !fields) return [];
  if (p.op === "create") return SKILL_LINES.map(([f, label]) => ({ label, value: skillValue(f, fields[f]) }));
  if (p.op === "change") {
    const before = rec(p.before) ?? {};
    return SKILL_LINES.filter(([f]) => f in fields).map(([f, label]) => ({ label, before: skillValue(f, before[f]), value: skillValue(f, fields[f]) }));
  }
  return [];
}

// Where marked text came from, in words (agent_tools._ORIGIN_WORDS / _CARRIER_WORDS): fixed phrases only.
const ORIGIN_WORDS: [string, string][] = [["email", "an email"], ["apollo", "Apollo results"], ["calendar", "your calendar"],
  ["sandbox", "an agent's sandbox"]];
const CARRIER_WORDS: Record<string, string> = {
  history: "earlier in this conversation", filing: "this conversation's filed topic", channels: "a filed topic",
  memory: "a memory note", tracker: "the tracker", card: "a card", lead: "the Leads list", idea: "the Ideas list",
  document: "a document", weekly_plan: "a weekly plan", connector: "the connector", chat: "a Chat conversation",
  session: "an agent session", skill: "a skill", "pond-agent": "a Pond agent",
};
function labelWords(label: string): string {
  const parts = label.trim().toLowerCase().split(":");
  // follow-up 3 (N7): whole parts only ("agent:emailer" is not an email), as agent_tools._label_origins
  const at = parts.findIndex((x) => ORIGIN_WORDS.some(([o]) => x === o));
  if (at < 0) return CARRIER_WORDS[parts[0]] ?? "text read in this run";
  const origin = ORIGIN_WORDS.find(([o]) => parts[at] === o)![1];
  const via = parts.slice(0, at).map((c) => CARRIER_WORDS[c] ?? "text read in this run");
  return via.length ? `${origin} (${[...new Set(via)].join(", ")})` : origin;
}

/** The provenance line of a card the orchestrator drafted after reading outside text (the card's taint_source, ", "-joined
 * labels): "Drafted from: an email (earlier in this conversation)". "" when the turn had read nothing marked. */
export function draftedFrom(taint: string | null | undefined): string {
  const labels = (taint ?? "").split(",").map((l) => l.trim()).filter(Boolean);
  if (!labels.length) return "";
  return `Drafted from: ${[...new Set(labels.map(labelWords))].join("; ")}`;
}

const ORCH_STEP_WORDS: Record<string, [string, string]> = {
  list_pond_agents: ["Looked at your Pond agents", "Looking at your Pond agents"],
  read_pond_agent: ["Read an agent", "Reading an agent"],
  list_skills: ["Checked the skills library", "Checking the skills library"],
  propose_agent: ["Drafted the agent", "Drafting the agent"],
  propose_agent_change: ["Drafted the change", "Drafting the change"],
  propose_skill: ["Drafted a skill", "Drafting a skill"],
  propose_skill_change: ["Drafted a skill change", "Drafting a skill change"],
  attach_skill: ["Drafted attaching a skill", "Drafting attaching a skill"],
};
/** One of the orchestrator's steps while it drafts, in plain words. A drafting step's summary (its card id) is not shown: the card
 * is. Other tools read as on the agent page (stepText). */
export function orchStepText(s: { tool: string; ok: boolean; summary: string }, running = false): string {
  const w = ORCH_STEP_WORDS[s.tool];
  if (!w) return stepText(s, running);
  if (running) return `${w[1]}…`;
  if (s.tool.startsWith("propose_") || s.tool === "attach_skill" || !s.summary) return s.ok ? w[0] : `${w[0]}: ${s.summary}`;
  return `${w[0]}: ${s.summary}`;
}

// The server's skill name rules and words (skills.check_fields); the server checks again and has the final say.
const SKILL_NAME_RE = /^[a-z0-9]+(-[a-z0-9]+)*$/;
export const SKILL_NAME_HINT = "Lowercase letters, numbers and dashes, like follow-up.";
export const BUILTIN_SKILL = "build-an-agent";
/** What is wrong with a skill name, in the server's words, or null. */
export function skillNameProblem(raw: string): string | null {
  const name = raw.trim();
  if (!SKILL_NAME_RE.test(name) || name.length > 64) return "A skill name is lowercase letters, numbers and dashes (follow-up), at most 64 characters.";
  if (name === BUILTIN_SKILL) return `${BUILTIN_SKILL} is Pond's own skill. Pick another name.`;
  return null;
}

/** The New agent sheet's, the cards' and Settings → Skills' fixed words. */
export const NEW_WORDS = {
  sheetTitle: "New agent",
  ask: "What should this agent do?",
  get askHint() { return `Say it in your own words. ${orchName()} drafts the agent; nothing is made until you tap Create.`; },
  askPlaceholder: "Chase leads three days after a call and draft the follow-up email for me to send.",
  draftIt: "Draft it",
  get drafting() { return `${orchName()} is drafting…`; },
  get answerHead() { return `${orchName()} says`; },
  get replyLabel() { return `Reply to ${orchName()}`; },
  answerPlaceholder: "Your reply…",
  get redraftNoCard() { return `${orchName()} has not redrafted yet. The draft below is still the one you can create.`; },
  changeHead: "What should change?",
  changePlaceholder: "Call it Chaser, and keep it off email.",
  get noCard() { return `${orchName()} answered without a draft. Say a bit more and draft it again.`; },
  closeKeeps: "Closing keeps this card in Decisions for 24 hours.",
  get closeRunning() { return `${orchName()} keeps drafting if you close this; the card lands in Decisions.`; },
  discardTyped: "Discard what you typed?",
  get discardTypedBody() { return `It is not sent to ${orchName()} yet. Closing now drops it.`; },
  editorTitle: "New agent",
  editorPill: "Not created yet",
  get editorNote() { return `Save creates the agent as version 1. ${orchName()}'s card is closed then.`; },
  discardNewTitle: "Discard this new agent?",
  get discardNewBody() { return `It is not created yet. Leaving now drops your edits; ${orchName()}'s card stays in Decisions.`; },
  showInstructions: "Show instructions",
  showSteps: "Show steps",
  showText: "Show text",
  get skillsLead() { return `Short how-tos with steps that your agents and ${orchName()} can follow. Paste or upload a SKILL.md, or ask ${orchName()} to write one.`; },
  builtIn: "Built in",
  get builtInNote() { return `Pond's own skill for ${orchName()}. Read only: it is always on for ${orchName()} and never attached to an agent.`; },
  get noSkills() { return `No skills yet. Add one, paste or upload a SKILL.md, or ask ${orchName()} to write one.`; },
  get orchHead() { return `${orchName()}'s skills`; },
  get orchLead() { return `Skills ${orchName()} may follow when it works for you. build-an-agent is always on.`; },
  noOrchSkills: "Only build-an-agent so far. Attach one below.",
  discardSkillTitle: "Discard your changes to this skill?",
  discardSkillBody: "Your edits are not saved yet. Leaving now drops them.",
  archiveSkillTitle: "Archive this skill?",
  archiveSkillBody: "Agents that use it stop reading it. Its versions are kept, and you can bring it back.",
  restoreSkillBody: "A new version is made, copying this one. Nothing is lost: the current version stays in the list.",
  skillsFull: "20 skills attached: remove one to attach another.",
  passkeyNotDone: "The passkey check did not finish, so nothing was made or changed. Try again when you're ready.",
} as const;

/** The approve button's words for this card. */
export function approveWord(p: { kind?: string; payload?: unknown }): string {
  const op = rec(p.payload)?.op;
  if (p.kind === "pond_skill") return op === "create" ? "Add skill" : "Save change";
  return op === "create" ? "Create" : op === "change" ? "Save change" : "Attach";
}

/** What an approved pond card did, and where to see it. */
export function pondApproved(p: { kind?: string; payload?: unknown }, result: Record<string, unknown> | null): { status: string; detail: string; open: { label: string; hash: string } | null } {
  const pay = rec(p.payload) ?? {};
  const fields = rec(pay.fields) ?? {};
  const name = text(pay.name) || text(fields.name);
  const version = typeof result?.version === "number" ? result.version : null;
  const agentId = text(result?.agent_id) || text(pay.agent_id);
  if (p.kind === "pond_skill") {
    return { status: pay.op === "create" ? `Added the skill ${name}` : `Saved ${name}${version ? ` as version ${version}` : ""}`,
      detail: "Settings → Skills", open: { label: "Open Skills", hash: "settings?section=skills" } };
  }
  const open = agentId ? { label: `Open ${name}`, hash: `agents?pond=${agentId}` } : null;
  if (pay.op === "create") return { status: `Created ${name}`, detail: "Version 1. Talk to it on its page.", open };
  if (pay.op === "attach_loki") return { status: `Attached ${text(fields.skill)} to ${orchName()}`, detail: "Settings → Skills", open: { label: "Open Skills", hash: "settings?section=skills" } };
  if (pay.op === "attach") return { status: `Attached ${text(fields.skill)} to ${name}`, detail: version ? `Saved as version ${version}` : "", open };
  return { status: `Saved ${name}${version ? ` as version ${version}` : ""}`, detail: "The change is on its page.", open };
}

/** How it works' fields (the agent page's tab and the new agent's editor). */
export interface HowForm { name: string; description: string; model: string; instructions: string }
/** What blocks saving these fields: the name's problem, or an empty What it does (null when they can be saved). */
export const howProblem = (form: HowForm, taken: string[], keepName?: string): string | null =>
  (form.name.trim() === keepName ? null : nameProblem(form.name, taken)) ?? (form.description.trim() ? null : "Say what it does in one line.");


/** "Pond has 20 agents. Archive one to add another." (the server's limit; no orchestrator run is started then). */
export const agentsFullLine = (max: number): string => `Pond has ${max} agents. Archive one to add another.`;

/** What Change on a pond card in Decisions puts in the orchestrator's box: the draft named in plain words, never a card id. */
export function changeDraftText(p: { kind?: string; payload?: unknown }): string {
  const pay = rec(p.payload) ?? {};
  const name = text(pay.name) || text(rec(pay.fields)?.name);
  if (p.kind === "pond_skill") return `Change your draft of the skill ${name}: `;
  if (pay.op === "attach" || pay.op === "attach_loki") return `Change your draft of attaching ${text(rec(pay.fields)?.skill)} to ${name}: `;
  return pay.op === "create" ? `Change your draft of the new agent ${name}: ` : `Change your draft of the change to ${name}: `;
}
