// Focused check for the Ideas screen's pure helpers (Release 3.4): `node scripts/check-ideas.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { docCount, ideaFieldOf, ideaRefusal, ideaSub, ordered, parkedLine, pendingIdeaFrom, touchedText } from "../src/ideaText.ts";
import type { Idea } from "../src/api.ts";

const base: Idea = {
  id: "1", title: "Monthly security check-up plan", kind: "money", kind_label: "Money idea", next_step: "Write a one-page outline",
  venture: { id: "v", title: "Globex" }, status: "active", parked_by: null, parked_note: null, pending: false,
  touched_at: "2026-11-06T02:00:00Z", days_untouched: 3, created_at: "2026-10-01T02:00:00Z", document_id: null,
};
assert.equal(ideaSub(base), "Money idea · touched 3 days ago");
assert.equal(touchedText({ ...base, days_untouched: 0 }), "touched today");
assert.equal(touchedText({ ...base, days_untouched: 1 }), "touched yesterday");
assert.equal(ideaSub({ ...base, kind: "webapp", status: "parked", days_untouched: 31 }), "Web app · untouched 31 days");
assert.equal(touchedText({ ...base, status: "done" }), "done Fri 6 Nov");
assert.equal(parkedLine(base), null);
const appParked = { ...base, status: "parked" as const, parked_by: "app" as const, parked_note: "Parked by the app after 30 days untouched",
  touched_at: "2026-10-02T02:00:00Z" };
assert.equal(parkedLine(appParked), "Parked by the app on Sun 1 Nov after 30 days untouched. Pick Active to wake it.");
// edited while parked: still parked (status is explicit), the app's note is gone
assert.match(parkedLine({ ...appParked, parked_note: null }) ?? "", /stays parked: pick Active to wake it\.$/);
assert.equal(parkedLine({ ...appParked, parked_by: "owner", parked_note: null }), "Parked by an owner. Pick Active to wake it.");
assert.equal(pendingIdeaFrom(base), "Orchestrator suggested it after reading outside text · Money idea · Globex");
assert.equal(pendingIdeaFrom({ ...base, venture: null }), "Orchestrator suggested it after reading outside text · Money idea · No venture");
const ids = ordered([{ ...base, id: "d", status: "done" }, { ...base, id: "p", status: "parked" }, { ...base, id: "a1" }, { ...base, id: "a2" }]).map((i) => i.id);
assert.deepEqual(ids, ["a1", "a2", "p", "d"]);
assert.equal(ideaFieldOf("a title must not contain an amount"), "title");
assert.equal(ideaFieldOf("a title is 2-120 characters on one line"), "title");
assert.equal(ideaFieldOf("a next step must not contain an amount"), "next_step");
assert.equal(ideaFieldOf("unknown or archived venture"), "venture");
assert.equal(ideaFieldOf("the linked document must be one of your own documents"), "document");
assert.equal(ideaFieldOf("kind must be one of money, webapp"), "kind");
assert.equal(ideaRefusal("a next step must not contain an amount"), "Leave amounts out. Ideas carry no prices or figures.");
assert.equal(ideaRefusal("a title must not contain an amount"), "Leave amounts out. Ideas carry no prices or figures.");
assert.equal(ideaRefusal("a title is 2-120 characters on one line"), "A title is 2-120 characters on one line.");
assert.equal(docCount(23, 50), "23");
assert.equal(docCount(50, 50), "50+");
// final review I-1: the server refuses /api/v2/ideas to the outside-hosted account; Documents only offers the Ideas
// sub-tab (and so only fetches its count) when the Ideas tab is allowed, and the count fetch swallows a refusal.
import("node:fs").then(({ readFileSync }) => {
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  assert.match(app, /<Documents [^>]*openIdeas=\{tabAllowed\("ideas", auth\) \? \(\) => go\("ideas"\) : undefined\}/s);
  const subtabs = readFileSync(new URL("../src/screens/Ideas.tsx", import.meta.url), "utf8");
  assert.match(subtabs, /api\.get<IdeasList>\("\/api\/v2\/ideas"\)\.then\([^\n]*\)\.catch\(/);
  const docs = readFileSync(new URL("../src/screens/Documents.tsx", import.meta.url), "utf8");
  assert.match(docs, /\{openIdeas && <DocsSubTabs /);
  console.log("check-ideas: ok");
});
