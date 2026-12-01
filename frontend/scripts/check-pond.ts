// Focused check for the Pond agent page's words (Release 3.9 Task 9) and the New agent sheet's and cards' (Task 10): `node scripts/check-pond.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { readFileSync } from "node:fs";
import * as text from "../src/pondText.ts";
import {
  BANNED, bytesLabel, DEFAULT_MODEL, emptyAgents, MODELS, GROUPS, groupLabel, nameProblem, NOT_SET_UP, savedText, skillNames, statusLabel, stepText,
  usageLine, versionLine,
} from "../src/pondText.ts";
import {
  agentCardLines, agentWidening, approveWord, draftedFrom, draftQuestion, howProblem, orchStepText, pondApproved, redraftQuestion,
  skillCardLines, skillNameProblem, wideningLine, agentsFullLine, changeDraftText,
} from "../src/pondText.ts";

// "Saved as version N"
assert.equal(savedText(3), "Saved as version 3");

// a version line: who, when (local), what changed
assert.equal(versionLine({ version: 3, changed_by_name: "Sam", changed_at: "2026-11-24T06:05:00Z", change_note: "How it works, Tools" }),
  "Version 3 · Sam · Tue 24 Nov 14:05 · How it works, Tools");
assert.equal(versionLine({ version: 1, changed_by_name: null, changed_at: "2026-11-23T16:30:00Z", change_note: "Created" }),
  "Version 1 · Pond · Tue 24 Nov 00:30 · Created");

// the ten tool groups, in the spec's order and words (Release 3.10: Studio last, with the spec's hint)
assert.equal(groupLabel("read_pond"), "Read Pond");
assert.deepEqual(GROUPS.map((g) => g.label), ["Read Pond", "Save notes and documents", "Reminders", "Leads and ideas",
  "Read email", "Draft emails", "Calendar", "Apollo lookups", "Sandbox", "Studio"]);
assert.deepEqual(GROUPS.map((g) => g.id), ["read_pond", "save", "reminders", "leads_ideas", "read_email", "draft_email",
  "calendar", "apollo", "sandbox", "studio"]);
assert.deepEqual(GROUPS[9], { id: "studio", label: "Studio", hint: "Makes real files in its sandbox: decks (.pptx), documents (.docx), PDFs and videos (.mp4), and hands them to you to save to Google Drive." });
assert.ok(GROUPS.every((g) => g.hint.length > 0));
assert.equal(groupLabel("nope"), "nope");

// names: the server's rules, the server's words
const RULE = "The name is one word of 2 to 40 letters, numbers and dashes, starting with a letter.";
assert.equal(nameProblem("Lead chaser", []), RULE);
assert.equal(nameProblem("C", []), RULE);
assert.equal(nameProblem("9lives", []), RULE);
assert.equal(nameProblem("Chaser", ["chaser"]), "The name Chaser is taken. Pick another.");
assert.equal(nameProblem("Orchestrator", []), "The name Orchestrator is taken. Pick another.");
assert.equal(nameProblem("Sandbox-bot", []), "The name cannot start with email, apollo, calendar or sandbox.");
assert.equal(nameProblem("Lead-Chaser", ["chaser"]), null);
assert.equal(nameProblem("  Chaser ", []), null);

// status words and sizes
assert.equal(statusLabel("active"), "Active");
assert.equal(statusLabel("paused"), "Paused");
assert.equal(statusLabel("archived"), "Archived");
assert.equal(bytesLabel(1_200_000), "1.2 MB");
assert.equal(bytesLabel(0), "0 bytes");
assert.equal(bytesLabel(1), "1 byte");
assert.equal(bytesLabel(950), "950 bytes");
assert.equal(bytesLabel(2_000), "2 KB");
assert.equal(bytesLabel(120_000_000), "120 MB");
assert.equal(bytesLabel(3_400_000_000), "3.4 GB");
// the helper's cap is 500 MiB and it calls it "500 MB": the usage line uses the helper's words for the cap
assert.equal(usageLine(120_000_000, 500 * 2 ** 20), "120 MB of 500 MB");
assert.equal(usageLine(0, null), "0 bytes");

// a Talk step in plain words
assert.equal(stepText({ tool: "run_command", ok: true, summary: "command exit 0" }), "Ran a command: command exit 0");
assert.equal(stepText({ tool: "read_file", ok: true, summary: "" }), "Read a file");
assert.equal(stepText({ tool: "write_file", ok: true, summary: "wrote drafts/a.txt" }), "Wrote drafts/a.txt");
assert.equal(stepText({ tool: "read_file", ok: true, summary: "read a file of 300 characters" }), "Read a file of 300 characters");
assert.equal(stepText({ tool: "some_new_tool", ok: false, summary: "error: nope" }), "some new tool: error: nope");
assert.equal(stepText({ tool: "list_files", ok: true, summary: "" }, true), "Listing files…");

// the model picker is the backend's claude_code.MODELS, in its order; the default is pond_agents.DEFAULT_MODEL
const backend = (f: string) => readFileSync(new URL(`../../backend/uacc/${f}`, import.meta.url), "utf8");
const listed = /^MODELS = \[(.*)\]$/m.exec(backend("claude_code.py"));
assert.ok(listed, "claude_code.MODELS found");
assert.deepEqual(MODELS, [...listed[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]));
assert.equal(`DEFAULT_MODEL = "${DEFAULT_MODEL}"`, /^DEFAULT_MODEL = "[^"]+"$/m.exec(backend("pond_agents.py"))?.[0]);

// skill names for an owner (attachments; a gone skill says so) and for a member (names)
assert.deepEqual(skillNames({ skills: [{ name: "follow-up" }, { name: null }] }), ["follow-up", "archived or gone"]);
assert.deepEqual(skillNames({ skills: ["follow-up"] }), ["follow-up"]);

// fixed words
assert.equal(emptyAgents(), "No agents yet. Tell Orchestrator what you need, or tap New agent.");
assert.equal(NOT_SET_UP, "Sandbox not set up yet");
// final review: "not set up" only when there is no helper; a slow or busy one says its own words
const slow = { ready: false, set_up: true, words: "The sandbox did not answer. Try again in a minute." };
assert.equal(text.sandboxDownLine({ ready: false, set_up: false, words: NOT_SET_UP }, false), NOT_SET_UP);
assert.equal(text.sandboxDownLine({ ready: false, set_up: false, words: NOT_SET_UP }, true), text.WORDS.sandboxOnNotSetUp);
assert.equal(text.sandboxDownLine({ ready: false, words: "" }, false), NOT_SET_UP);  // the status could not be read
assert.equal(text.sandboxDownLine(slow, false), slow.words);
assert.equal(text.sandboxDownLine(slow, true), `${slow.words} The agent works without it until it answers; you can still turn it off.`);
assert.equal(text.filesDownLine({ set_up: false, words: "" }), "Sandbox not set up yet. Until it is, the agent works without files.");
assert.equal(text.filesDownLine(slow), slow.words);
assert.ok(text.STALE_REFRESHED.includes("latest version") && text.STALE_REFRESHED_DRAFT.includes("Your edits are kept"));
assert.deepEqual(BANNED, ["system prompt", "container", "toolset", "MCP", "image", "scope", "OAuth", "pptxgenjs", "Remotion"]);

// no exported string (or string inside an exported list or object) says a banned word
const strings: string[] = [];
const collect = (v: unknown) => {
  if (typeof v === "string") strings.push(v);
  else if (Array.isArray(v)) v.forEach(collect);
  else if (v && typeof v === "object") Object.values(v).forEach(collect);
};
for (const [k, v] of Object.entries(text)) if (k !== "BANNED") collect(v);
assert.ok(strings.length > 20, "the module's words were collected");
for (const s of strings) for (const w of BANNED) assert.ok(!s.toLowerCase().includes(w.toLowerCase()), `"${s}" says ${w}`);
// the words the functions make too
const made = [savedText(2), versionLine({ version: 2, changed_by_name: "Sam", changed_at: "2026-11-24T06:05:00Z", change_note: "Tools" }),
  nameProblem("x", []) ?? "", nameProblem("Emailer", []) ?? "", ...GROUPS.map((g) => groupLabel(g.id))];
for (const s of made) for (const w of BANNED) assert.ok(!s.toLowerCase().includes(w.toLowerCase()), `"${s}" says ${w}`);

console.log("check-pond: ok");

// --- Release 3.9 Task 10: the New agent sheet, the orchestrator's agent and skill cards ------------------------------

assert.equal(draftQuestion("chase leads 3 days after a call"),
  "Draft a new Pond agent for me, following the build-an-agent skill. What it should do: chase leads 3 days after a call");
assert.equal(redraftQuestion("call it Chaser"), "Change the draft agent: call it Chaser");

const SKILL_A = "11111111-1111-4111-8111-111111111111";
const createCard = {
  op: "create", agent_id: null, name: "Chaser", base_version: null, before: null,
  fields: { name: "Chaser", description: "Chases leads three days after a call.", instructions: "1. Read the notes.\n2. Draft.",
    model: "claude-sonnet-5-5", tools: ["read_pond", "sandbox", "save"],
    skills: [{ skill_id: SKILL_A, name: "follow-up-email", pin: null }, { skill_id: SKILL_A, name: "call-notes", pin: 2 }] },
};
// a create: five lines, tools as their labels (chips), skills by name and pin; the instructions are folded, not a line
const lines = agentCardLines(createCard);
assert.deepEqual(lines.map((l) => l.label), ["Name", "What it does", "Model", "Tools", "Skills"]);
assert.deepEqual(lines.map((l) => l.value), ["Chaser", "Chases leads three days after a call.", "Sonnet 5.5",
  ["Read Pond", "Save notes and documents", "Sandbox"], ["follow-up-email", "call-notes (version 2)"]]);
assert.ok(lines.every((l) => l.before === undefined));
assert.equal(lines[3].chips, true);
assert.deepEqual(agentWidening(createCard), []);
assert.deepEqual(agentCardLines({ ...createCard, fields: { ...createCard.fields, tools: [], skills: [] } }).slice(3).map((l) => l.value),
  ["None", "None"]);

// a change: only the changed fields, each with its value before and after; Read email turning on needs the passkey
const changeCard = {
  op: "change", agent_id: "a", name: "Chaser", base_version: 3,
  fields: { model: "claude-opus-5-5", tools: ["read_email", "read_pond", "save"], instructions: "new" },
  before: { model: "claude-sonnet-5-5", tools: ["read_pond", "sandbox", "save"], instructions: "old" },
};
const changed = agentCardLines(changeCard);
assert.deepEqual(changed.map((l) => l.label), ["Model", "Tools"]);
assert.deepEqual(changed.map((l) => [l.before, l.value]), [["Sonnet 5.5", "Opus 5.5"],
  [["Read Pond", "Save notes and documents", "Sandbox"], ["Read Pond", "Save notes and documents", "Read email"]]]);
assert.deepEqual(agentWidening(changeCard), ["Read email"]);
assert.deepEqual(agentWidening({ ...changeCard, before: { tools: ["read_email"] }, fields: { tools: ["read_email", "calendar"] } }), ["Calendar"]);
// attach a skill to an agent, or re-pin one
assert.deepEqual(agentCardLines({ op: "attach", name: "Chaser", fields: { skill_id: SKILL_A, skill: "call-notes", pin: 2 }, before: { pin: null } })
  .map((l) => [l.label, l.before, l.value]), [["Agent", undefined, "Chaser"], ["Skill", undefined, "call-notes"], ["Version", "Latest", "Version 2"]]);
assert.deepEqual(agentCardLines({ op: "attach_loki", name: "Orchestrator", fields: { skill_id: SKILL_A, skill: "call-notes", pin: null }, before: null })
  .map((l) => [l.label, l.value]), [["Agent", "Orchestrator"], ["Skill", "call-notes"], ["Version", "Latest"]]);
assert.deepEqual(agentCardLines({ op: "nonsense" }), []);
assert.deepEqual(agentCardLines(null), []);

// skill cards: paths and sizes of the files, never their text; a change shows only what changed
const newSkill = { op: "create", skill_id: null, name: "follow-up", base_version: null, before: null,
  fields: { name: "follow-up", description: "After a call.", body: "1. Say thanks.\n2. Name the next step.",
    files: [{ path: "templates/email.md", text: "x".repeat(1500) }, { path: "run.sh", text: "echo é" }] } };
const sl = skillCardLines(newSkill);
assert.deepEqual(sl.map((l) => l.label), ["Name", "When to use it", "Steps", "Files"]);
assert.deepEqual(sl.map((l) => l.value), ["follow-up", "After a call.", "37 characters", ["templates/email.md · 1.5 KB", "run.sh · 7 bytes"]]);
assert.ok(!JSON.stringify(sl).includes("xxxx"), "no file text in the lines");
assert.equal(skillCardLines({ ...newSkill, fields: { ...newSkill.fields, files: [] } })[3].value, "None");
const skillChange = { op: "change", skill_id: "s", name: "follow-up", base_version: 2,
  fields: { description: "After a sales call.", files: [{ path: "run.sh", text: "echo hi" }] },
  before: { description: "After a call.", files: [{ path: "run.sh", size: 6 }, { path: "old.txt", size: 2_000 }] } };
assert.deepEqual(skillCardLines(skillChange).map((l) => [l.label, l.before, l.value]), [
  ["When to use it", "After a call.", "After a sales call."], ["Files", ["run.sh · 6 bytes", "old.txt · 2 KB"], ["run.sh · 7 bytes"]]]);
assert.deepEqual(skillCardLines({ op: "change", fields: { body: "abcd" }, before: { body: "ab" } }).map((l) => [l.before, l.value]),
  [["2 characters", "4 characters"]]);

// where a draft came from: "" when the orchestrator had read nothing from outside
assert.equal(draftedFrom("history:email"), "Drafted from: an email (earlier in this conversation)");
assert.equal(draftedFrom("email:abc123"), "Drafted from: an email");
assert.equal(draftedFrom("email, history:apollo"), "Drafted from: an email; Apollo results (earlier in this conversation)");
assert.equal(draftedFrom("calendar:11111111-1111-4111-8111-111111111111"), "Drafted from: your calendar");
assert.equal(draftedFrom("pond-agent:sandbox"), "Drafted from: an agent's sandbox (a Pond agent)");
assert.equal(draftedFrom("connector"), "Drafted from: the connector");
assert.equal(draftedFrom(""), "");
assert.equal(draftedFrom(null), "");
assert.equal(draftedFrom(undefined), "");

// the orchestrator's steps while it drafts
assert.equal(orchStepText({ tool: "read_skill", ok: true, summary: "build-an-agent" }), "Read a skill: build-an-agent");
assert.equal(orchStepText({ tool: "propose_agent", ok: true, summary: "card 1234" }), "Drafted the agent");
assert.equal(orchStepText({ tool: "list_pond_agents", ok: true, summary: "" }, true), "Looking at your Pond agents…");
assert.equal(orchStepText({ tool: "list_skills", ok: true, summary: "3 skills" }), "Checked the skills library: 3 skills");

// skill names: the server's rule and words
const SKILL_RULE = "A skill name is lowercase letters, numbers and dashes (follow-up), at most 64 characters.";
assert.equal(skillNameProblem("Follow up"), SKILL_RULE);
assert.equal(skillNameProblem("a".repeat(65)), SKILL_RULE);
assert.equal(skillNameProblem("build-an-agent"), "build-an-agent is Pond's own skill. Pick another name.");
assert.equal(skillNameProblem("follow-up"), null);

// the passkey line, the approve button and what an approved card says
assert.equal(wideningLine(["Read email"]), "Approve asks for your passkey: it turns on Read email.");
assert.equal(wideningLine(["Read email", "Calendar"], "Create"),
  "Create asks for your passkey: it turns on Read email and Calendar. Calendar also lets it read your calendar.");
assert.equal(wideningLine([]), "");
assert.equal(approveWord({ kind: "pond_agent", payload: createCard }), "Create");
assert.equal(approveWord({ kind: "pond_agent", payload: changeCard }), "Save change");
assert.equal(approveWord({ kind: "pond_skill", payload: newSkill }), "Add skill");
assert.deepEqual(pondApproved({ kind: "pond_agent", payload: createCard }, { agent_id: "abc", version: 1 }),
  { status: "Created Chaser", detail: "Version 1. Talk to it on its page.", open: { label: "Open Chaser", hash: "agents?pond=abc" } });
assert.equal(pondApproved({ kind: "pond_agent", payload: changeCard }, { agent_id: "a", version: 4 }).status, "Saved Chaser as version 4");
assert.equal(pondApproved({ kind: "pond_skill", payload: newSkill }, { skill_id: "s", version: 1 }).status, "Added the skill follow-up");
// the editor's fields: a taken name or an empty "What it does" blocks Save
assert.equal(howProblem({ name: "Chaser", description: "x", model: "m", instructions: "" }, ["chaser"]), "The name Chaser is taken. Pick another.");
assert.equal(howProblem({ name: "Chaser", description: "x", model: "m", instructions: "" }, ["chaser"], "Chaser"), null);
assert.equal(howProblem({ name: "Chaser", description: " ", model: "m", instructions: "" }, []), "Say what it does in one line.");

// fix round 1: the agent limit, and Change in Decisions names the draft in words (never a card id)
assert.equal(agentsFullLine(20), "Pond has 20 agents. Archive one to add another.");
assert.equal(changeDraftText({ kind: "pond_agent", payload: createCard }), "Change your draft of the new agent Chaser: ");
assert.equal(changeDraftText({ kind: "pond_agent", payload: changeCard }), "Change your draft of the change to Chaser: ");
assert.equal(changeDraftText({ kind: "pond_skill", payload: newSkill }), "Change your draft of the skill follow-up: ");
assert.equal(changeDraftText({ kind: "pond_agent", payload: { op: "attach", name: "Chaser", fields: { skill: "call-notes" } } }),
  "Change your draft of attaching call-notes to Chaser: ");
for (const t of [changeDraftText({ kind: "pond_agent", payload: createCard }), changeDraftText({ kind: "pond_skill", payload: newSkill })]) {
  assert.ok(!/[0-9a-f]{8}-[0-9a-f]{4}-/.test(t), "no card id");
}

// none of the new words says a banned word
const made10 = [draftQuestion("x"), redraftQuestion("x"), draftedFrom("history:email"), draftedFrom("pond-agent:sandbox"),
  wideningLine(["Read email", "Calendar"]), pondApproved({ kind: "pond_agent", payload: createCard }, null).status,
  ...[...lines, ...changed, ...sl].flatMap((l) => [l.label, ...[l.value, l.before ?? ""].flat()])];
for (const s of made10) for (const w of BANNED) assert.ok(!s.toLowerCase().includes(w.toLowerCase()), `"${s}" says ${w}`);

console.log("check-pond (Task 10): ok");
