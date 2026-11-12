// Focused check for the Vault panel's pure helpers (Release 3.2a): `node scripts/check-vault.ts`.
import assert from "node:assert/strict";
import { CITE, citedIds, prefixLabel, recordKind } from "../src/citations.ts";
import { setLocalZone } from "../src/localtime.ts";
import { duration, graphView, refusalText, runWhen, share, since, type GraphStatus } from "../src/vaultText.ts";

setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
const M = (mo: number, d: number, h: number, mi = 0) => Date.UTC(2026, mo - 1, d, h - 8, mi);  // local wall -> instant
const iso = (t: number) => new Date(t).toISOString();
const now = M(11, 12, 14, 5);
const limits = { notes_per_run: 200, runs_per_day: 3, model: "qwen3:4b" };
const base: GraphStatus = { graphify: true, graphify_version: "0.9.106", last_import: null, last_result: null,
  today: { day: "2026-11-12", runs: 0, notes: 0 }, dirty: 0, limits };

assert.equal(runWhen(iso(M(11, 12, 3, 30)), now), "Today 03:30");
assert.equal(runWhen(iso(M(11, 11, 3, 30)), now), "Yesterday 03:30");
assert.equal(duration(41 * 60), "41 min");
assert.equal(duration(7000), "1 h 57 min");
assert.equal(duration(7200), "2 h");
assert.equal(share(1, 3), 33);
assert.equal(share(5, 3), 100);
assert.equal(since(iso(now - 70_000), now), "about a minute");

// not installed: the app's own links, no meters
let v = graphView({ ...base, graphify: false }, 208, 389, now);
assert.equal(v.pill.label, "Not installed");
assert.deepEqual(v.rows, [["Links from the app", "389"], ["Model, once installed", "qwen3:4b on this server"]]);
assert.equal(v.meters, false);
// no run yet, empty vault
v = graphView(base, 0, 0, now);
assert.equal(v.pill.label, "No run yet");
assert.equal(v.foot, "The first run is tonight at 03:30, once there are notes.");
// the nightly hour is the server's setting (local time)
v = graphView({ ...base, limits: { ...limits, nightly_hour: 2 } }, 5, 0, now);
assert.equal(v.foot, "The first run is tonight at 02:30.");
// passed
v = graphView({ ...base, today: { day: "2026-11-12", runs: 1, notes: 142 },
  last_result: { at: iso(M(11, 12, 3, 30)), ok: true, notes: 142, duration_s: 41 * 60, exit_code: 0 } }, 208, 400, now);
assert.equal(v.pill.label, "Last run passed");
assert.deepEqual(v.rows[0], ["Last run", "Today 03:30 · 142 notes · 41 min"]);
assert.equal(v.lastNotes, 142);
assert.equal(v.full, false);
// failed at the 2-hour limit, with the last good run
v = graphView({ ...base, today: { day: "2026-11-12", runs: 1, notes: 88 },
  last_result: { at: iso(M(11, 12, 3, 30)), ok: false, notes: 88, duration_s: 7000, exit_code: -15,
    last_good: { at: iso(M(11, 11, 3, 30)), notes: 138, duration_s: 2400 } } }, 208, 400, now);
assert.equal(v.pill.label, "Last run failed");
assert.equal(v.banner?.text, "Today's 03:30 run stopped at its 2-hour limit. Search still works with the app's own links and the last good graph.");
assert.deepEqual(v.rows.slice(0, 2), [["Last run", "Today 03:30 · stopped after 2 h"], ["Last good run", "Yesterday 03:30 · 138 notes"]]);
// daily limit
v = graphView({ ...base, dirty: 46, today: { day: "2026-11-12", runs: 3, notes: 200 },
  last_result: { at: iso(M(11, 12, 16, 50)), ok: false, refused_reason: "daily_run_limit",
    last_good: { at: iso(M(11, 12, 16, 10)), notes: 200, duration_s: 52 * 60 } } }, 208, 400, now);
assert.equal(v.pill.label, "Limit reached");
assert.equal(v.full, true);
assert.ok(v.banner?.text.startsWith("Today's 3 runs are used. 46 changed notes wait for the 03:30 run."));
assert.deepEqual(v.rows[0], ["Last run", "Today 16:10 · 200 notes · 52 min"]);
assert.equal(v.lastNotes, 200);  // the refused run sent none: the last run that ran
assert.ok(v.foot.endsWith("at most 3 runs a day and 200 notes a run."));

assert.equal(refusalText("password", "document").label, "Looks like a password");
assert.equal(refusalText("bank_details", "memory").advice,
  "Keep account numbers in Private details. Edit the memory to drop the number.");
assert.equal(refusalText("whatever", "document").label, "Couldn't be checked");
// final review A2: V: vault citations parse as the backend's CITATION does, and become chips
const V = "V:12345678-1234-1234-1234-123456789abc";
assert.deepEqual(`See [${V}] and [D:abc].`.split(CITE), ["See ", V, " and ", "D:abc", "."]);
assert.deepEqual(citedIds(`a [${V}] b [T:1] [X:2]`), [V, "T:1"]);
assert.equal(prefixLabel(V), "UNKNOWN");
assert.equal(prefixLabel("I:1"), "VERIFIED");
assert.equal(prefixLabel("D:1"), "AGENT-REPORTED");
assert.equal(recordKind({ kind: "vault", ref: "D:42" }), "memory vault note (from D:42)");
assert.equal(recordKind({ kind: "vault", ref: null }), "memory vault note");
assert.equal(recordKind({ kind: "message" }), "conversation");
console.log("vault helpers ok");
