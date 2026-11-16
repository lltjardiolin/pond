// Focused check for the orchestrator feedback helpers: `node scripts/check-orch-feedback.ts` (Node 24 strips the types).
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { canRate, feedbackBody, noteOut, tapped, threadLink, thumb } from "../src/orchFeedback.ts";

// only finished orchestrator answers get the thumbs
assert.equal(canRate({ answer: "ORBIT is up.", model: "claude" }), true);
assert.equal(canRate({ answer: "ORBIT is up.", model: "claude", error: null, stopped: false }), true);
assert.equal(canRate({ answer: "ORBIT is up.", model: "claude" }, true), false);  // still being written
assert.equal(canRate({ answer: "", model: "claude" }), false);
assert.equal(canRate({ answer: "(error: overloaded)", model: "claude", error: "overloaded" }), false);
assert.equal(canRate({ answer: "", model: "claude", error: "Stopped.", stopped: true }), false);
assert.equal(canRate({ answer: "x", model: "claude", stopped: true }), false);
assert.equal(canRate({ answer: "Remy says…", model: "app" }), false);
// the same thumb clears, the other switches
assert.equal(tapped(null, 1), 1);
assert.equal(tapped(undefined, -1), -1);
assert.equal(tapped(1, 1), 0);
assert.equal(tapped(1, -1), -1);
assert.equal(tapped(-1, -1), 0);
// notes are trimmed, empty is none, capped
assert.equal(noteOut("  Wrong agent.  "), "Wrong agent.");
assert.equal(noteOut("   "), null);
assert.equal(noteOut("x".repeat(600))?.length, 500);
assert.deepEqual(feedbackBody(-1, "Wrong agent."), { rating: -1, note: "Wrong agent." });
assert.deepEqual(feedbackBody(1, null), { rating: 1 });
assert.deepEqual(feedbackBody(0, "kept?"), { rating: 0 });
// the list's link opens the conversation
assert.equal(threadLink("a-1"), "#orchestrator?thread=a-1");
assert.equal(threadLink(null), null);
assert.equal(thumb(1), "👍");
assert.equal(thumb(-1), "👎");
console.log("orchestrator feedback helpers: ok");
