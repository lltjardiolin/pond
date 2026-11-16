// Focused check for the orchestrator live-run helpers (Release 3.6 Task 4): `node scripts/check-orch-stream.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { CITE, prefixLabel } from "../src/citations.ts";
import { newRun, parseSse, reconnectDelay, reduce, refusedAfterStop, resumeElsewhere, SSE_START, stoppedShows, type LiveRun,
  type RunEvent } from "../src/orchStream.ts";

const frame = (e: Record<string, unknown>) => `id: ${e.seq}\nevent: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`;
const feed = (chunks: string[]) => {
  let state = SSE_START;
  const out: RunEvent[] = [];
  for (const c of chunks) {
    const r = parseSse(c, state);
    out.push(...r.events);
    state = r.state;
  }
  return out;
};

// SSE parsing: a frame split across chunks is one event; keepalive comments yield nothing; CRLF; multi-line data.
{
  const f = frame({ seq: 1, type: "RUN_STARTED", threadId: "th", runId: "tu" });
  assert.deepEqual(feed([f]).map((e) => e.seq), [1]);
  for (let cut = 1; cut < f.length; cut++) {
    const evs = feed([f.slice(0, cut), f.slice(cut)]);
    assert.equal(evs.length, 1, `cut at ${cut}`);
    assert.equal(evs[0].type, "RUN_STARTED");
  }
  assert.deepEqual(feed([": keepalive\n\n"]), []);
  assert.deepEqual(feed([": keep", "alive\n\n"]), []);
  const crlf = f.replace(/\n/g, "\r\n");
  assert.equal(feed([crlf]).length, 1);
  assert.equal(feed([crlf.slice(0, crlf.indexOf("\r") + 1), crlf.slice(crlf.indexOf("\r") + 1)]).length, 1);  // \r | \n split
  const multi = `event: CUSTOM\ndata: {"seq": 4, "type": "CUSTOM",\ndata:  "name": "x"}\n\n`;
  const m = feed([multi]);
  assert.equal(m.length, 1);
  assert.equal(m[0].seq, 4);
  assert.equal((m[0] as { name?: string }).name, "x");
  // two frames in one chunk, then a keepalive, then a third
  const two = feed([frame({ seq: 2, type: "STEP_STARTED", stepName: "tracker" }) + frame({ seq: 3, type: "TEXT_MESSAGE_START", messageId: "m" })
    + ": keepalive\n\n", frame({ seq: 4, type: "TEXT_MESSAGE_CONTENT", messageId: "m", delta: "Hi" })]);
  assert.deepEqual(two.map((e) => e.seq), [2, 3, 4]);
  // a frame with no data, or data that is not JSON, is skipped
  assert.deepEqual(feed(["event: X\n\n", "data: not json\n\n"]), []);
  console.log("orchestrator sse parser: ok");
}

// The run reducer.
{
  let r: LiveRun = newRun("tu", "th");
  const ev = (e: Record<string, unknown>) => { r = reduce(r, e as RunEvent); };
  ev({ seq: 1, type: "RUN_STARTED", threadId: "th", runId: "tu" });
  ev({ seq: 2, type: "STEP_STARTED", stepName: "agents_status" });
  assert.equal(r.running, "agents_status");
  assert.equal(r.steps.length, 0);
  ev({ seq: 3, type: "STEP_FINISHED", stepName: "agents_status", step: { tool: "agents_status", ok: true, summary: "4 agents" } });
  assert.equal(r.running, null);
  assert.deepEqual(r.steps.map((s) => s.tool), ["agents_status"]);
  // replayed events (seq <= lastSeq) are ignored: a reconnect from after=0 never doubles a step
  ev({ seq: 3, type: "STEP_FINISHED", stepName: "agents_status", step: { tool: "agents_status", ok: true, summary: "4 agents" } });
  ev({ seq: 2, type: "STEP_STARTED", stepName: "agents_status" });
  assert.equal(r.steps.length, 1);
  assert.equal(r.running, null);
  assert.equal(r.lastSeq, 3);
  // text deltas join
  ev({ seq: 4, type: "TEXT_MESSAGE_START", messageId: "m1" });
  ev({ seq: 5, type: "TEXT_MESSAGE_CONTENT", messageId: "m1", delta: "Atlas sent " });
  ev({ seq: 6, type: "TEXT_MESSAGE_CONTENT", messageId: "m1", delta: "the quote." });
  assert.equal(r.text, "Atlas sent the quote.");
  ev({ seq: 7, type: "TEXT_MESSAGE_END", messageId: "m1" });
  assert.equal(r.text, "Atlas sent the quote.");
  // Review Focus 5: the main model fails after text, the backup answers: only the new text shows, never glued
  ev({ seq: 8, type: "CUSTOM", name: "text_reset", value: { reason: "backup" } });
  assert.equal(r.text, "");
  ev({ seq: 9, type: "CUSTOM", name: "backup_switch", value: { notice: "Claude failed; answered by ChatGPT." } });
  assert.equal(r.notice, "Claude failed; answered by ChatGPT.");
  ev({ seq: 10, type: "TEXT_MESSAGE_START", messageId: "m2" });
  ev({ seq: 11, type: "TEXT_MESSAGE_CONTENT", messageId: "m2", delta: "Backup: sent Tuesday." });
  assert.equal(r.text, "Backup: sent Tuesday.");
  // a new round's TEXT_MESSAGE_START replaces the previous round's text even without a reset
  ev({ seq: 12, type: "TEXT_MESSAGE_START", messageId: "m3" });
  assert.equal(r.text, "");
  ev({ seq: 13, type: "TEXT_MESSAGE_CONTENT", messageId: "m3", delta: "Round two." });
  assert.equal(r.text, "Round two.");
  // a STEP_STARTED with no STEP_FINISHED is dropped at the terminal event
  ev({ seq: 14, type: "STEP_STARTED", stepName: "read_session" });
  assert.equal(r.running, "read_session");
  const turn = { id: "tu", question: "q", answer: "Final answer." };
  ev({ seq: 15, type: "RUN_FINISHED", threadId: "th", runId: "tu", result: { turn } });
  assert.equal(r.running, null);
  assert.equal(r.final?.answer, "Final answer.");
  assert.equal(r.error, null);
  // nothing after the terminal event changes it
  ev({ seq: 16, type: "TEXT_MESSAGE_CONTENT", messageId: "m3", delta: "late" });
  assert.equal(r.text, "Round two.");
  // other CUSTOM names and unknown types change nothing but the seq
  let s = reduce(newRun("a", "b"), { seq: 1, type: "CUSTOM", name: "other", value: {} } as RunEvent);
  assert.equal(s.lastSeq, 1);
  s = reduce(s, { seq: 2, type: "SOMETHING_NEW" } as RunEvent);
  assert.equal(s.lastSeq, 2);
  console.log("orchestrator run reducer: ok");
}

// RUN_ERROR: the code, message and thread are kept; the running step is dropped.
{
  let r = newRun("tu", "th");
  r = reduce(r, { seq: 1, type: "STEP_STARTED", stepName: "message_agent" } as RunEvent);
  r = reduce(r, { seq: 2, type: "RUN_ERROR", code: "stopped", message: "Stopped. Anything Orchestrator already did is shown above.", threadId: "th" } as RunEvent);
  assert.equal(r.error?.code, "stopped");
  assert.equal(r.error?.threadId, "th");
  assert.equal(r.running, null);
  assert.equal(r.final, null);
  const f = reduce(newRun("tu", "th"), { seq: 1, type: "RUN_ERROR", code: "failed", message: "bad key", threadId: null } as RunEvent);
  assert.deepEqual(f.error, { code: "failed", message: "bad key", threadId: null });
  const bare = reduce(newRun("tu", "th"), { seq: 1, type: "RUN_ERROR" } as RunEvent);
  assert.equal(bare.error?.code, "internal");
  assert.equal(bare.error?.message, "Orchestrator could not answer.");
  console.log("orchestrator run errors: ok");
}

// Reconnect after a dropped stream: 1, 2, 4, 8, 16 s, then null (fall back to polling the thread).
assert.deepEqual([0, 1, 2, 3, 4, 5, 9].map(reconnectDelay), [1000, 2000, 4000, 8000, 16000, null, null]);

// A stopped run: an existing conversation reloads; a new one opens only if the list shows it, else the words go back.
assert.equal(stoppedShows("t-1", "t-1", []), "reload");
assert.equal(stoppedShows("t-1", null, ["t-1", "t-2"]), "open");
assert.equal(stoppedShows("t-9", null, ["t-1"]), "box");
assert.equal(stoppedShows(null, null, ["t-1"]), "box");
assert.equal(stoppedShows(null, "t-1", []), "reload");   // asked in an existing conversation: it shows there
console.log("orchestrator stream helpers: ok");

// Lead and idea citations become chips like the others (the backend has cited L: and G: since Release 3.4).
assert.deepEqual("Call [L:5f1e-aa] about [G:idea_7].".split(CITE), ["Call ", "L:5f1e-aa", " about ", "G:idea_7", "."]);
assert.equal(prefixLabel("L:5f1e-aa"), "UNKNOWN");  // unlabelled: the backend labels saved leads OWNER-CONFIRMED
console.log("orchestrator citation prefixes: ok");

// Final fix I1: on opening the screen, a run still going in another (or a hidden new) conversation is opened.
assert.equal(resumeElsewhere({ turn_id: "u1", thread_id: "t-new", done: false }, "t-old"), "t-new");
assert.equal(resumeElsewhere({ turn_id: "u1", thread_id: "t-new", done: false }, null), "t-new");
assert.equal(resumeElsewhere({ turn_id: "u1", thread_id: "t-old", done: false }, "t-old"), null);  // openThread follows it
assert.equal(resumeElsewhere({ turn_id: "u1", thread_id: "t-new", done: true }, "t-old"), null);  // ended: nothing to follow
assert.equal(resumeElsewhere({ run: null }, "t-old"), null);
assert.equal(resumeElsewhere(null, null), null);
console.log("orchestrator resume on open: ok");

// Final fix M3: a call refused after Stop is no failure line; any other failure still is.
assert.equal(refusedAfterStop({ ok: false, summary: "error: Stopped by you." }), true);
assert.equal(refusedAfterStop({ ok: false, summary: "error: the agent could not be read: timeout" }), false);
assert.equal(refusedAfterStop({ ok: true, summary: "error: Stopped by you." }), false);
console.log("orchestrator refused-after-stop steps: ok");
