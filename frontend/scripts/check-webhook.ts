// Focused check for a webhook agent's Test connection block (Release 3.3 Task 11): `node scripts/check-webhook.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { refusalText, testRunning, testView } from "../src/webhookTest.ts";
import { canSendChip } from "../src/board.ts";
import type { BoardWebhook, WebhookContinuity } from "../src/api.ts";

const now = Date.parse("2026-11-12T07:22:00Z");  // 15:22 local
const base: WebhookContinuity = { passed: false, passed_at: null, state: null, rounds: 0, round: null, last_at: null,
  failure: null, config_changed: false };
const w = (c: Partial<WebhookContinuity>, refused: BoardWebhook["refused"] = null): BoardWebhook =>
  ({ continuity: { ...base, ...c }, reply_public: false, refused });

// Never tested
let v = testView(w({}), "Echo", now, false);
assert.deepEqual(v.dots, ["empty", "empty", "empty", "empty", "empty"]);
assert.equal(v.count, "0 of 5");
assert.equal(v.status, "Never tested.");
assert.equal(v.button, "Test connection");
assert.equal(v.disabled, false);

// Testing: 3 passed, round 4 out for 2 minutes
v = testView(w({ state: "running", rounds: 3, round: 4, last_at: "2026-11-12T07:20:00Z" }), "Echo", now, false);
assert.deepEqual(v.dots, ["pass", "pass", "pass", "waiting", "empty"]);
assert.equal(v.count, "3 of 5 passed");
assert.equal(v.status, "Round 4 of 5 · waiting for Echo’s reply · 2 of 10 minutes");
assert.equal(v.button, "Testing · round 4 of 5");
assert.equal(v.disabled, true);
assert.equal(testRunning(w({ state: "running", rounds: 3, round: 4, last_at: "2026-11-12T07:20:00Z" }), now), true);

// A round out for over 10 minutes: shown failed, and Test connection again starts over (the server fails it first)
v = testView(w({ state: "running", rounds: 1, round: 2, last_at: "2026-11-12T07:05:00Z" }), "Echo", now, false);
assert.deepEqual(v.dots, ["pass", "fail", "empty", "empty", "empty"]);
assert.equal(v.disabled, false);
assert.match(v.status, /^No reply to round 2 within 10 minutes/);
assert.equal(testRunning(w({ state: "running", rounds: 1, round: 2, last_at: "2026-11-12T07:05:00Z" }), now), false);

// The server's deadline wins over last_at: a round queued 15 minutes ago but delivered 4 minutes ago is still waiting
const late = { state: "running" as const, rounds: 1, round: 2, last_at: "2026-11-12T07:07:00Z", deadline: "2026-11-12T07:28:00Z" };
v = testView(w(late), "Echo", now, false);
assert.equal(v.status, "Round 2 of 5 · waiting for Echo’s reply · 4 of 10 minutes");
assert.equal(testRunning(w(late), now), true);
assert.equal(testRunning(w({ ...late, deadline: "2026-11-12T07:21:00Z" }), now), false);
assert.match(testView(w({ ...late, deadline: "2026-11-12T07:21:00Z" }), "Echo", now, false).status, /^No reply to round 2/);

// A failed round: the server's own reason
v = testView(w({ state: "failed", rounds: 2, round: 3, last_at: "2026-11-12T07:15:00Z",
  failure: "the reply to round 3 did not say OK with the number 3" }), "Echo", now, false);
assert.deepEqual(v.dots, ["pass", "pass", "fail", "empty", "empty"]);
assert.equal(v.count, "2 of 5 passed");
assert.equal(v.status, "Round 3 failed: the reply to round 3 did not say OK with the number 3. Start again; five passes in a row are needed.");
assert.equal(v.button, "Test connection again");
assert.equal(v.frame, "bad");

// URL refused: off, whatever the last test was
v = testView(w({ state: "failed", rounds: 2, round: 3 }, { title: "Check refused: address not allowed", text: "x" }), "Echo", now, false);
assert.equal(v.disabled, true);
assert.equal(v.status, "Testing is off until the address is allowed.");
assert.deepEqual(v.dots, ["empty", "empty", "empty", "empty", "empty"]);

// Passed 5 of 5; sending still off in config
v = testView(w({ state: "passed", passed: true, rounds: 5, passed_at: "2026-11-12T07:20:00Z", last_at: "2026-11-12T07:20:00Z" }), "Echo", now, false);
assert.deepEqual(v.dots, ["pass", "pass", "pass", "pass", "pass"]);
assert.equal(v.count, "5 of 5 passed");
assert.equal(v.status, "Continuity test passed 15:20. Sending stays off until it is turned on in config.");
assert.equal(v.buttonKind, "secondary");
assert.equal(testView(w({ state: "passed", passed: true, rounds: 5, passed_at: "2026-11-12T07:20:00Z" }), "Echo", now, true).status,
  "Continuity test passed 15:20.");
// ... and a pass that no longer holds for the current webhook block
v = testView(w({ state: "passed", passed: false, config_changed: true, rounds: 5, passed_at: "2026-11-12T07:20:00Z" }), "Echo", now, false);
assert.match(v.status, /config has changed since/);
assert.equal(v.count, "0 of 5");

assert.equal(refusalText("a connection test is already running (round 2 of 5)"), "A connection test is already running (round 2 of 5).");
assert.equal(testRunning(null, now), false);
// "Sending not enabled in config" is amber (a setup state), like Figma row 11; the cap stays red.
const cs = { ok: false, code: "not_enabled" as const, reason: "Sending not enabled in config", sent_today: 0, cap: 30, busy_since: null };
assert.deepEqual(canSendChip(cs), { key: "can_send", title: "Can send", tone: "warn", value: "No · Sending not enabled in config" });
console.log("check-webhook: ok");
