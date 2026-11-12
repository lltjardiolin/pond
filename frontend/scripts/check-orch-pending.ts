// Focused check for the orchestrator follow-up helpers: `node scripts/check-orch-pending.ts` (Node 24 strips the types).
import assert from "node:assert/strict";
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
