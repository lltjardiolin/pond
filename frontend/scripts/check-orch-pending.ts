// Focused check for the orchestrator follow-up helpers: `node scripts/check-orch-pending.ts` (Node 24 strips the types).
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { channelsGate, failedThreadId, hasPendingWork, PENDING_POLL_MS } from "../src/screens/orchPending.ts";

// D1: a 502 that names the conversation the turn acted in opens it; anything else does not.
assert.equal(failedThreadId(502, { message: "bad key", thread_id: "t-1" }), "t-1");
assert.equal(failedThreadId(502, { message: "bad key", thread_id: null }), null);
assert.equal(failedThreadId(502, "plain text"), null);
assert.equal(failedThreadId(429, { thread_id: "t-1" }), null);
assert.equal(failedThreadId(undefined, null), null);

// D2: poll while an instruction is queued or sent, or a card is open; stop once everything settled.
assert.equal(hasPendingWork([{ tracker_state: null }], []), true);
assert.equal(hasPendingWork([{ tracker_state: "sent" }], []), true);
assert.equal(hasPendingWork([], [{ status: "proposed" }]), true);
assert.equal(hasPendingWork([{ tracker_state: "replied" }, { tracker_state: "failed" }, { tracker_state: "stuck" },
  { tracker_state: "done" }, { tracker_state: "declined" }], [{ status: "approved" }, { status: "dismissed" }]), false);
assert.equal(hasPendingWork([], []), false);
assert.equal(PENDING_POLL_MS, 15_000);
// F3: after the first 403 from /channels the screen stops asking for the rest of the session; other errors retry.
const gate = channelsGate();
assert.equal(gate.enabled(), true);
gate.failed(500);
assert.equal(gate.enabled(), true);
gate.failed(undefined);
assert.equal(gate.enabled(), true);
gate.failed(403);
assert.equal(gate.enabled(), false);
assert.equal(channelsGate().enabled(), true);  // each session starts open
console.log("orchestrator pending helpers: ok");

// Release 3.4 Task 15: a sent question shows at once, in the conversation it was asked in only.
{
  const { sendingShown, savedAs, doneSending, backToBox, elapsedLabel, spokenToBox } =
    await import("../src/screens/orchPending.ts");
  const p = { id: 1, q: "Where is the Metro quote?", thread: "t-1", view: 3, startedAt: 1_000 };
  const ids = (xs: { id: number }[]) => xs.map((x) => x.id);
  assert.deepEqual(sendingShown([], "t-1", 3, [], false), []);
  assert.deepEqual(ids(sendingShown([p], "t-1", 3, [], false)), [1]);
  assert.deepEqual(ids(sendingShown([p], "t-1", 9, [], false)), [1]);   // back in its conversation after looking elsewhere
  assert.deepEqual(sendingShown([p], "t-2", 3, [], false), []);         // moved to another conversation
  assert.deepEqual(sendingShown([p], null, 3, [], false), []);
  const fresh = { ...p, thread: null };
  assert.deepEqual(ids(sendingShown([fresh], null, 3, [], false)), [1]);
  assert.deepEqual(sendingShown([fresh], null, 4, [], false), []);      // another new conversation opened meanwhile
  assert.deepEqual(sendingShown([fresh], "t-2", 3, [], false), []);
  // A refresh that loaded the server's running turn for it: that turn shows it, never two bubbles.
  const saved = [{ question: "older", answer: "done" }, { question: " Where is the Metro quote? ", answer: "" }];
  assert.equal(savedAs(p, saved, true), true);
  assert.deepEqual(sendingShown([p], "t-1", 3, saved, true), []);
  assert.deepEqual(ids(sendingShown([p], "t-1", 3, [{ question: "Where is the Metro quote?", answer: "Sent Tuesday." }], true)), [1]);
  assert.equal(savedAs(null, saved, true), false);
  // Fix 1 (I1): the same words sent again after a failure always show. An unanswered turn of the same text only
  // hides the bubble while the thread reports it running, and a failed turn (error set) never does.
  assert.equal(savedAs(p, saved, false), false);
  assert.deepEqual(ids(sendingShown([p], "t-1", 3, saved, false)), [1]);   // orphaned / old unanswered turn
  const failed = [{ question: "Where is the Metro quote?", answer: null, error: "bad key" }];
  assert.equal(savedAs(p, failed, true), false);
  assert.deepEqual(ids(sendingShown([p], "t-1", 3, failed, false)), [1]);
  assert.deepEqual(ids(sendingShown([p], "t-1", 3, failed, true)), [1]);   // exactly one pending bubble
  const failedShown = [{ question: "Where is the Metro quote?", answer: "(error: bad key)" }];  // as GET returns it
  assert.deepEqual(ids(sendingShown([p], "t-1", 3, failedShown, true)), [1]);
  // M1: a second question while one is on its way: both show, each cleared by its own finish only.
  const q2 = { ...p, id: 2, q: "Catch me up" };
  assert.deepEqual(ids(sendingShown([p, q2], "t-1", 3, [], false)), [1, 2]);
  assert.deepEqual(ids(doneSending(1)([p, q2])), [2]);
  assert.deepEqual(ids(doneSending(3)([p, q2])), [1, 2]);
  assert.deepEqual(doneSending(1)([]), []);
  // A failed question goes back into the box, once, before words put there meanwhile.
  assert.equal(backToBox("", "hello"), "hello");
  assert.equal(backToBox("  ", "hello"), "hello");
  assert.equal(backToBox("held words", "hello"), "hello held words");
  assert.equal(backToBox("hello held words", "hello"), "hello held words");
  assert.equal(backToBox("Note for Atlas: call", "No"), "No Note for Atlas: call");
  assert.equal(elapsedLabel(1_000, 1_999), "0 s");
  assert.equal(elapsedLabel(1_000, 13_500), "12 s");
  assert.equal(elapsedLabel(5_000, 1_000), "0 s");
  // Final review Minor 1: spoken words go to the box while any ask runs (the live count) or one is held.
  assert.equal(spokenToBox(0, null), false);
  assert.equal(spokenToBox(1, null), true);   // an ask started this tick, before the render that sets busy
  assert.equal(spokenToBox(2, null), true);
  assert.equal(spokenToBox(0, { q: "held", composed: "" }), true);
  assert.equal(spokenToBox(0, undefined), false);
  console.log("orchestrator sending helpers: ok");
}
