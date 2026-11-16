// Focused check for agent sessions in Chat (Release 3.7 Task 8): `node scripts/check-sessions.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import {
  asksToWait, draftFirst, editInChat, headerLine, waitFor, mergeStepQuote, sessionAnnouncement, stepLabel, markerLine, pickerNote, sessionLive, stepState, stopBody, taggedAgents, typedMode,
  type SessionNoteMeta, type ChatSession,
} from "../src/sessionText.ts";

const NAMES = ["Atlas", "Juno", "Echo"];

// Tags as the server reads them: in order, once each, never inside a quoted line or inline code.
assert.deepEqual(taggedAgents("@atlas @juno discuss: pricing", NAMES), ["Atlas", "Juno"]);
assert.deepEqual(taggedAgents("@Juno and @atlas, then @juno again", NAMES), ["Juno", "Atlas"]);
assert.deepEqual(taggedAgents("> @juno said this\n@atlas what now", NAMES), ["Atlas"]);
assert.deepEqual(taggedAgents("`@juno` @atlas", NAMES), ["Atlas"]);
assert.deepEqual(taggedAgents("mail me@juno.example @nobody", NAMES), []);
assert.deepEqual(taggedAgents("@orchestrator @claude", NAMES), []);

// The mode word right after the tags.
assert.equal(typedMode("@atlas @juno discuss: pricing", NAMES), "discuss");
assert.equal(typedMode("@atlas, @juno Plan : the launch", NAMES), "plan");
assert.equal(typedMode("@atlas @juno let's brainstorm: names", NAMES), null);
assert.equal(typedMode("@atlas @juno pricing", NAMES), null);

// The picker's note: one agent explains; two say what happens; a running session refuses.
assert.equal(pickerNote(null, ["Atlas"], false), null);
const one = pickerNote("discuss", ["Atlas"], false)!;
assert.equal(one.warn, true);
assert.match(one.text, /^Pick two or more agents for a Discuss session/);
assert.match(one.text, /With only Atlas, this is a normal tag\./);
assert.match(pickerNote("plan", [], false)!.text, /^Pick two or more agents/);
const two = pickerNote("brainstorm", ["Atlas", "Juno", "Echo"], false)!;
assert.equal(two.warn, false);
assert.equal(two.text, "Brainstorm session with Atlas, Juno and Echo, up to 3 rounds. Round 1 goes out as cards: one tap approves them all.");
assert.match(pickerNote("discuss", ["Atlas", "Juno"], true)!.text, /Stop it before/);

// The header line.
const NOW = Date.parse("2026-11-15T10:00:00Z");
const base: ChatSession = {
  id: "s1", mode: "discuss", round: 2, of: 3, state: "running", agents: ["Atlas", "Juno"],
  round_started_at: "2026-11-15T09:54:00Z", wait_until: "2026-11-15T10:14:00Z", end_reason: null, ended_at: null,
  wrapup_state: null,
};
assert.deepEqual(headerLine(base, NOW), { text: "Discuss · round 2 of 3 · waiting for replies, 14 min left", stop: true, live: true });
assert.equal(headerLine({ ...base, wait_until: "2026-11-15T09:59:00Z" }, NOW).text, "Discuss · round 2 of 3 · waiting for replies, 0 min left");
assert.equal(headerLine({ ...base, round: 1, round_started_at: null, wait_until: null }, NOW).text,
  "Discuss · round 1 of 3 · waiting for your approval");
const stopped = { ...base, state: "stopped" as const, end_reason: "stopped", wrapup_state: "writing" as const };
assert.deepEqual(headerLine(stopped, NOW), { text: "Discuss · stopped in round 2 · Orchestrator is writing the wrap-up", stop: false, live: true });
assert.equal(headerLine({ ...base, mode: "plan", round: 3, state: "ended", end_reason: "rounds_done", wrapup_state: "done" }, NOW).text,
  "Plan · ended after round 3 · wrapped up");
assert.equal(headerLine({ ...base, state: "ended", end_reason: "nothing_to_add", wrapup_state: "waiting" }, NOW).text,
  "Discuss · ended in round 2: nothing to add · the wrap-up waits for Orchestrator");
assert.equal(headerLine({ ...base, state: "ended", end_reason: "no_replies", wrapup_state: null }, NOW).text,
  "Discuss · ended in round 2: no replies");

// Polling: while a round is open or the wrap-up is on its way; not once it is done.
assert.equal(sessionLive(base), true);
assert.equal(sessionLive(stopped), true);
assert.equal(sessionLive({ ...base, state: "ended", wrapup_state: "done" }), false);
assert.equal(sessionLive({ ...base, state: "ended", wrapup_state: "failed" }), false);
assert.equal(sessionLive(null), false);

// Round markers.
const r2: SessionNoteMeta = { kind: "round", session_id: "s1", mode: "discuss", round: 2, of: 3, agents: ["Atlas", "Juno"] };
assert.equal(markerLine(r2, base, []), "Round 2 of 3: Atlas, Juno · waiting");
assert.equal(markerLine(r2, base, ["Atlas"]), "Round 2 of 3: Atlas, Juno · waiting for Juno");
assert.equal(markerLine(r2, base, ["Atlas", "Juno"]), "Round 2 of 3: Atlas, Juno · all replied");
assert.equal(markerLine(r2, { ...base, round: 3 }, ["Atlas"]), "Round 2 of 3: Atlas, Juno · 1 of 2 replied");
assert.equal(markerLine(r2, stopped, ["Atlas"]), "Round 2 of 3: Atlas, Juno · stopped");
assert.equal(markerLine({ ...r2, round: 1 }, { ...base, round: 1, round_started_at: null }, []),
  "Round 1 of 3: Atlas, Juno · waiting for your approval");
assert.equal(markerLine({ ...r2, agents: [] }, base, []), "Round 2 of 3: nobody");
assert.equal(markerLine(r2, { ...base, id: "other" }, []), "Round 2 of 3: Atlas, Juno · 0 of 2 replied");

assert.equal(stopBody(base), "Nothing more is sent to Atlas and Juno. Replies already on their way still show here. "
  + "Orchestrator then writes the wrap-up from the replies so far.");

// Make task states (one open card per step; dismissed or expired: again).
assert.deepEqual(stepState(null, NOW), { label: "Make task", can: true });
assert.deepEqual(stepState({ status: "proposed", expires_at: "2026-11-16T00:00:00Z" }, NOW), { label: "Card open", can: false });
assert.deepEqual(stepState({ status: "proposed", expires_at: "2026-11-15T09:00:00Z" }, NOW), { label: "Make task again", can: true });
assert.deepEqual(stepState({ status: "approved" }, NOW), { label: "Task sent", can: false });
assert.deepEqual(stepState({ status: "dismissed" }, NOW), { label: "Make task again", can: true });

// A draft-first refusal is told apart from any other 409.
assert.deepEqual(draftFirst({ message: "Ask the agent for a draft first", draft_first: true, agent: "Juno", text: "Email the client the quote",
  prefill: "@juno Email the client the quote" }), { agent: "Juno", text: "Email the client the quote", message: "Ask the agent for a draft first" });
assert.equal(draftFirst("this step already has an open card"), null);
assert.equal(draftFirst({ message: "x", draft_first: false, agent: "Juno", text: "t" }), null);
assert.equal(draftFirst(null), null);

// Edit in Chat (review M-6): the step is a QUOTE (the orchestrator's words, "> " lines Send posts first); the text box gets only
// the tag, so an unedited Send carries the step as quoted text, never as the owner's own.
const e = editInChat({ agent: "Juno", text: "Email the client the quote" });
assert.deepEqual(e, { tag: "@juno ", quote: "> Email the client the quote\n" });
assert.equal(taggedAgents(`${e.quote}${e.tag}`, NAMES).join(), "Juno");  // the tag still routes
assert.ok(!e.tag.includes("Email"));  // none of the step's words are typed text
assert.equal(editInChat({ agent: "Echo", text: "Line one\n\nline two" }).quote, "> Line one\n>\n> line two\n");

// Fix round 1: two Edit in Chat taps on one wrap-up keep both steps; the same step twice adds nothing; the owner's own
// Quote of the whole wrap-up already holds every step and is kept.
const first = mergeStepQuote(null, { agent: "Juno", text: "Email the quote" });
assert.deepEqual(first, { text: "> Email the quote\n", steps: ["Juno"], who: "Orchestrator's plan step (Juno)" });
const both = mergeStepQuote(first as { text: string; steps: string[] }, { agent: "Echo", text: "Draft the overview" });
assert.deepEqual(both, { text: "> Email the quote\n> Draft the overview\n", steps: ["Juno", "Echo"], who: "Orchestrator's plan steps (Juno, Echo)" });
assert.deepEqual(mergeStepQuote(both as { text: string; steps: string[] }, { agent: "Echo", text: "Draft the overview" }),
  { text: "> Email the quote\n> Draft the overview\n", steps: ["Juno", "Echo"], who: "Orchestrator's plan steps (Juno, Echo)" });
assert.deepEqual(mergeStepQuote({ text: "> the whole wrap-up\n" }, { agent: "Echo", text: "x" }), { keep: true });
assert.equal(stepLabel("Make task", { n: 2, agent: "Juno" }), "Make task: Juno, step 2");
assert.equal(stepLabel("Edit in Chat", { n: 2, agent: "Juno" }), "Edit in Chat: Juno, step 2");

// Fix round 1 (M3): only a new note or a state change is announced; a first look and a poll with nothing new are not.
const seen = { note: "n1", state: "running" };
assert.equal(sessionAnnouncement(null, { note: "n1", noteText: "Round 1", state: "running", stateText: "x" }), null);
assert.equal(sessionAnnouncement(seen, { note: "n1", noteText: "Round 1", state: "running", stateText: "x" }), null);
assert.equal(sessionAnnouncement(seen, { note: "n2", noteText: "Round 2 of 3: Atlas, Juno · waiting", state: "running", stateText: "x" }),
  "Round 2 of 3: Atlas, Juno · waiting");
assert.equal(sessionAnnouncement(seen, { note: "n1", noteText: "Round 1", state: "stopped|writing", stateText: "Discuss · stopped" }), "Discuss · stopped");

// Final fix (owner decision): the webhook agent tagged summarizes at the end unless the rounds wait for them.
const OUT = ["Echo"];
assert.equal(pickerNote("discuss", ["Atlas", "Juno", "Echo"], false, OUT)!.text,
  "Discuss session with Atlas and Juno, up to 3 rounds; Echo summarizes at the end. Round 1 goes out as cards: one tap approves them all.");
assert.equal(pickerNote("plan", ["Atlas", "Juno", "Echo"], false, OUT, true)!.text,
  "Plan session with Atlas, Juno and Echo, up to 3 rounds, waiting for Echo each round; Echo also summarizes at the end. "
  + "Round 1 goes out as cards: one tap approves them all.");
assert.equal(pickerNote("discuss", ["Atlas", "Juno"], false, OUT)!.text,
  "Discuss session with Atlas and Juno, up to 3 rounds. Round 1 goes out as cards: one tap approves them all.");
// The toggle: only with a mode and an outside agent tagged; forced with fewer than two company agents; typed phrase.
assert.equal(waitFor(null, ["Atlas", "Juno", "Echo"], OUT, false, ""), null);
assert.equal(waitFor("discuss", ["Atlas", "Juno"], OUT, true, ""), null);
assert.equal(waitFor("discuss", ["Echo"], OUT, false, ""), null);
assert.deepEqual(waitFor("discuss", ["Atlas", "Juno", "Echo"], OUT, false, "@atlas @juno @echo discuss: x"),
  { label: "Wait for Echo", checked: false, forced: false, typed: false });
assert.equal(waitFor("discuss", ["Atlas", "Juno", "Echo"], OUT, true, "")!.checked, true);
assert.deepEqual(waitFor("discuss", ["Atlas", "Echo"], OUT, false, ""), { label: "Wait for Echo", checked: true, forced: true, typed: false });
assert.deepEqual(waitFor("plan", ["Atlas", "Juno", "Echo"], OUT, false, "plan: launch, wait for Echo first"),
  { label: "Wait for Echo", checked: true, forced: false, typed: true });
assert.equal(asksToWait("Please WAIT FOR echo first", "Echo"), true);
assert.equal(asksToWait("wait for echoes", "Echo"), false);
assert.equal(asksToWait("await forecho", "Echo"), false);
// The header while their summary is awaited (Stop still offered), and Stop's confirm then.
const summ: ChatSession = { ...base, round: 3, agents: ["Atlas", "Juno", "Echo"], summarizers: ["Echo"], summary_state: "open",
  wait_until: "2026-11-15T10:14:00Z" };
assert.deepEqual(headerLine(summ, NOW), { text: "Discuss · round 3 of 3 · waiting for Echo's summary, 14 min left", stop: true, live: true });
assert.equal(stopBody(summ), "Echo's summary card closes and nothing more is sent. A summary already on its way still shows "
  + "here. Orchestrator then writes the wrap-up from the replies so far.");
// Stop during the rounds (polish, M-F): the webhook agent takes no round by default, so they are not named; in wait mode they are.
const rounds: ChatSession = { ...summ, round: 2, summary_state: null, wait_until: null };
assert.equal(stopBody(rounds), "Nothing more is sent to Atlas and Juno. Replies already on their way still show here. "
  + "Orchestrator then writes the wrap-up from the replies so far.");
assert.equal(stopBody({ ...rounds, wait_outside: true }), "Nothing more is sent to Atlas, Juno and Echo. Replies already on "
  + "their way still show here. Orchestrator then writes the wrap-up from the replies so far.");
assert.equal(headerLine({ ...summ, summary_state: "done", state: "ended", end_reason: "rounds_done", wrapup_state: "writing" }, NOW).text,
  "Discuss · ended after round 3 · Orchestrator is writing the wrap-up");

console.log("check-sessions: ok");
