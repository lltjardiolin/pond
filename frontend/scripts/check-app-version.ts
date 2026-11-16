// Focused check for "A new version of Pond is ready." (Release 3.6.2 Task 2): `node scripts/check-app-version.ts`.
// The build id from a script src, when the bar shows (never when equal or null), the 60 s throttle, the label.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { buildFromSrc, createVersionCheck, newVersion, updateLabel, CHECK_EVERY_MS } from "../src/appVersion.ts";

// --- the running page's build id, from its module script's src
const ORIGIN = "https://pond.example.com";
assert.equal(buildFromSrc(`${ORIGIN}/assets/index-j3SkuQoE.js`, ORIGIN), "index-j3SkuQoE.js");
assert.equal(buildFromSrc("/assets/index-A_b-9.js", ORIGIN), "index-A_b-9.js");
assert.equal(buildFromSrc(`${ORIGIN}/assets/index-Q.js?x=1#y`, ORIGIN), "index-Q.js");
assert.equal(buildFromSrc(`${ORIGIN}/src/main.tsx`, ORIGIN), null);          // the dev page
assert.equal(buildFromSrc(`${ORIGIN}/assets/sub/index-Q.js`, ORIGIN), null);  // not a plain asset name
assert.equal(buildFromSrc("https://cdn.example/assets/index-Q.js", ORIGIN), null);  // another origin
assert.equal(buildFromSrc("", ORIGIN), null);
assert.equal(buildFromSrc(null, ORIGIN), null);
assert.equal(buildFromSrc("::not a url", "nope"), null);

// --- when the bar shows: only a known build on both sides, and a different one
assert.equal(newVersion("index-A.js", "index-B.js"), true);
assert.equal(newVersion("index-A.js", "index-A.js"), false);  // a reload never brings the bar back
assert.equal(newVersion("index-A.js", null), false);          // no dist on the server (dev)
assert.equal(newVersion(null, "index-B.js"), false);          // the dev page knows no build of its own
assert.equal(newVersion(null, null), false);
assert.equal(newVersion("index-A.js", undefined), false);
assert.equal(newVersion("index-A.js", 42 as unknown), false);  // a malformed answer
assert.equal(newVersion("index-A.js", ""), false);

// --- the Update button
assert.equal(updateLabel(false), "Update");
assert.equal(updateLabel(true), "Update (Orchestrator keeps working)");

// --- the throttle: at most one check per 60 s, the first one right away; a failed fetch counts as a check
assert.equal(CHECK_EVERY_MS, 60_000);
let now = 1_000_000;
let answer: unknown = { build: "index-B.js" };
let fails = false;
const asked: number[] = [];
const check = createVersionCheck({
  own: "index-A.js",
  now: () => now,
  fetchBuild: async () => { asked.push(now); if (fails) throw new Error("offline"); return answer; },
});
assert.equal(await check(), true);            // first visible/focus: asks
assert.equal(await check(), null);            // focus right after visibilitychange: throttled, no answer
now += 59_999;
assert.equal(await check(), null);
now += 1;
answer = { build: "index-A.js" };
assert.equal(await check(), false);           // 60 s later: asks again; same build now → no bar
now += 60_000;
fails = true;
assert.equal(await check(), null);            // offline: no answer, the bar stays as it was
now += 1_000;
fails = false;
assert.equal(await check(), null);            // the failed one still counted
assert.equal(asked.length, 3);
now += 60_000;
answer = { build: null };
assert.equal(await check(), false);           // server without a dist: never a bar
answer = "garbage";
now += 60_000;
assert.equal(await check(), false);

// two events at the same moment (visibilitychange and focus together): one request
now += 60_000;
answer = { build: "index-C.js" };
const before = asked.length;
const [a, b] = await Promise.all([check(), check()]);
assert.deepEqual([a, b], [true, null]);
assert.equal(asked.length, before + 1);

// a page that knows no build of its own (dev) never asks
const devAsked: number[] = [];
const dev = createVersionCheck({ own: null, now: () => now, fetchBuild: async () => { devAsked.push(1); return { build: "x.js" }; } });
assert.equal(await dev(), null);
assert.equal(devAsked.length, 0);

console.log("check-app-version: ok");
