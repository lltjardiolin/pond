// Focused check for Settings → Connections → Outside services and Apollo in the orchestrator (Release 3.4 Task 12):
// `node scripts/check-connect.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { citedIds, prefixLabel, recordKind } from "../src/citations.ts";
import {
  actionLabel, apolloPrefill, apolloRows, callsPercent, callsText, capReached, connectedLine, creditsText, expiresText, keyEnding,
  keyShapeOk, limitsText, problemOf, problemText, purgeText, taintLabel,
} from "../src/connectText.ts";

// "Apollo" is a name: capitalised wherever a card names it (parked from Task 8)
assert.equal(taintLabel("apollo"), "Apollo");
assert.equal(taintLabel("email, apollo"), "email, Apollo");
assert.equal(taintLabel("history:apollo, chat"), "history:Apollo, From Chat");
assert.equal(taintLabel("chat"), "From Chat");
// Release 3.8 Task 8: the calendar in words; never a uuid
const U = "0f8fad5b-d9cb-469f-a165-70867728950e";
assert.equal(taintLabel(`calendar:${U}`), "Your calendar");
assert.equal(taintLabel("calendar"), "Your calendar");
assert.equal(taintLabel(`idea:calendar:${U}`), "Idea from your calendar");
assert.equal(taintLabel(`history:calendar:${U}`), "Earlier messages from your calendar");
assert.equal(taintLabel(`document:calendar:${U}`), "Document from your calendar");
assert.equal(taintLabel(`memory:calendar:${U}`), "Memory note from your calendar");
assert.equal(taintLabel(`chat:calendar:${U}`), "Chat from your calendar");
assert.equal(taintLabel("history:calendar"), "Earlier messages from your calendar");
assert.equal(taintLabel(`calendar:${U.toUpperCase()}`), "Your calendar");
assert.equal(taintLabel(`email, calendar:${U}, chat`), "email, Your calendar, From Chat");
assert.equal(taintLabel(`calendar:${U}, history:calendar:${U}`), "Your calendar, Earlier messages from your calendar");
assert.ok(!/[0-9a-f]{8}-[0-9a-f]{4}/i.test(taintLabel(`weekly:other:${U}`)));
// final fix (m1): another person's calendar reads "a teammate's", never their uuid; the viewer's own reads "your"
const V = "11111111-2222-4333-8444-555555555555";
assert.equal(taintLabel(`calendar:${U}`, V), "A teammate's calendar");
assert.equal(taintLabel(`document:calendar:${U}`, V), "Document from a teammate's calendar");
assert.equal(taintLabel(`document:calendar:${U}`, U.toUpperCase()), "Document from your calendar");
assert.equal(taintLabel("history:calendar", V), "Earlier messages from your calendar");  // a bare mark is the viewer's
assert.equal(taintLabel(`calendar:${V}, idea:calendar:${U}`, V), "Your calendar, Idea from a teammate's calendar");
assert.ok(!taintLabel(`chat:calendar:${U}`, V).includes(U));
assert.equal(taintLabel("history:apollo"), "history:Apollo");  // other labels unchanged
assert.equal(taintLabel("email:thread-7"), "email:thread-7");

assert.equal(actionLabel({ name: "apollo_search_people" }), "Search people");
assert.equal(actionLabel({ name: "Sequences and enrolment" }), "Sequences and enrolling contacts");
assert.equal(actionLabel({ name: "Emails and tasks" }), "Sending email from Apollo");
assert.equal(actionLabel({ name: "something_new" }), "something_new");

// never more than four characters of the key, whatever the server sent
assert.equal(keyEnding("1234"), "key ending …1234");
assert.equal(keyEnding("abcdefgh1234"), "key ending …1234");
assert.equal(keyEnding(null), "key stored");

const s = { calls_today: 12, cap: 50 };
assert.equal(callsText(s), "12 of 50");
assert.equal(callsPercent(s), 24);
assert.equal(capReached(s), false);
assert.equal(capReached({ calls_today: 50, cap: 50 }), true);
assert.equal(callsText({ calls_today: 51, cap: 50 }), "50 of 50");
assert.equal(callsPercent({ calls_today: 60, cap: 50 }), 100);
assert.equal(creditsText({ usage: "840", name: "Apollo" }), "840 (from Apollo)");
assert.equal(creditsText({ usage: null, name: "Apollo" }), "Not reported");
assert.equal(connectedLine({ last4: "1234", connected_at: "2026-11-10T02:00:00Z" }), "Connected · key ending …1234 · since Tue 10 Nov");
assert.match(limitsText({ hosts: ["api.apollo.io"], cap: 50, name: "Apollo" }), /^Only api\.apollo\.io, a fixed address.*50 calls a day per person/);

assert.equal(keyShapeOk("short"), false);
assert.equal(keyShapeOk("fake-test-key-0000"), true);
assert.equal(keyShapeOk("has a space in it"), false);
assert.equal(keyShapeOk("x".repeat(201)), false);

assert.equal(problemOf(422, false), "refused");
assert.equal(problemOf(502, false), "unreachable");
assert.equal(problemOf(null, false), "unreachable");
assert.equal(problemOf(401, true), "passkey");
assert.equal(problemOf(409, false), "closed");
assert.equal(problemOf(403, false), "other");
for (const k of ["shape", "refused", "unreachable", "passkey", "closed", "other"] as const) {
  assert.match(problemText(k, "Apollo"), /cleared/);
}
assert.equal(problemText("refused", "Apollo"), "Apollo refused this key. Nothing was stored, and the field was cleared.");
assert.equal(problemText("other", "Apollo", "this passkey was added recently; use an older device"),
  "this passkey was added recently; use an older device. Nothing was stored, and the field was cleared.");

const now = new Date("2026-11-13T02:00:00Z").getTime();
assert.equal(expiresText("2026-11-13T02:10:00Z", now), "expires in 10 min");
assert.equal(expiresText("2026-11-14T01:00:00Z", now), "expires in 23 h");

// rows: only checked A: citations, one per record, the line without its chips and bullets
const cites = [
  { id: "A:p1", kind: "apollo", record: "person" }, { id: "A:p2", kind: "apollo", record: "person" },
  { id: "A:c1", kind: "apollo", record: "company" }, { id: "I:9", kind: "instruction" },
];
const answer = [
  "Apollo found 3 people:",
  "- **Owen Hart**, Head of IT at Ridge Dental Group [A:p1]",
  "- Priya Nair — IT Manager · Lakeshore Dental [A:p2]",
  "- Leo Grant, Systems Lead [A:p9]",  // not a checked citation: no row (Save would be refused)
  "- Owen Hart again [A:p1]",
  "* Ridge Dental Group (dental clinics, 40 staff) [A:c1] [I:9]",
].join("\n");
const rows = apolloRows(answer, cites);
assert.deepEqual(rows.map((r) => r.id), ["A:p1", "A:p2", "A:c1"]);
assert.equal(rows[0].text, "Owen Hart, Head of IT at Ridge Dental Group");
assert.equal(rows[0].name, "Owen Hart");
assert.equal(rows[0].company, "Ridge Dental Group");
assert.equal(rows[1].name, "Priya Nair");
assert.equal(rows[1].company, "Lakeshore Dental");
assert.equal(rows[2].record, "company");
assert.equal(rows[2].name, "Ridge Dental Group");
assert.equal(rows[2].company, "Ridge Dental Group");
// Task 12 M-3: a company row does not prefill the lead's name with the company's
assert.deepEqual(apolloPrefill(rows[2]), { name: "", company: "Ridge Dental Group" });
assert.deepEqual(apolloPrefill(rows[0]), { name: "Owen Hart", company: "Ridge Dental Group" });
const conn = (await import("node:fs")).readFileSync(new URL("../src/screens/Connections.tsx", import.meta.url), "utf8");
assert.match(conn, /Resets at midnight \(local time\)\./);  // Task 12 M-1
assert.deepEqual(apolloRows("Apollo is not connected", []), []);
assert.deepEqual(apolloRows("Owen Hart [A:p1]", undefined), []);

assert.equal(purgeText("2026-11-11T02:44:00Z"),
  "Apollo results in this answer were removed after 24 hours (Wed 11 Nov, 10:44). Leads you saved stay in Leads.");

// A: citations are chips like any other, UNKNOWN by default
assert.deepEqual(citedIds("Owen Hart [A:p1] and [I:2]"), ["A:p1", "I:2"]);
assert.equal(prefixLabel("A:p1"), "UNKNOWN");
assert.equal(recordKind({ kind: "apollo" }), "Apollo record, not kept after 24 hours");

console.log("check-connect: ok");
