// Focused check for the Release 3.4 role helpers (Settings → People, member navigation): `node scripts/check-people.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import {
  filterLine, invitesWaiting, mineLine, personChanges, sectionAllowed, tabAllowed, venturesLine,
} from "../src/peopleText.ts";

const owner = { role: "owner" };
const member = { role: "member" };
const bot = { role: "member", outside_hosted: true };

// Owners get every tab; a member has no the orchestrator, Chat, Decisions, Mail or Tasks.
for (const t of ["mission", "orchestrator", "chat", "decisions", "mail", "tasks", "leads", "ideas", "sessions", "documents"]) {
  assert.equal(tabAllowed(t, owner), true, t);
}
for (const t of ["mission", "week", "agents", "sessions", "documents", "leads", "ideas", "inbox", "settings"]) {
  assert.equal(tabAllowed(t, member), true, t);
}
for (const t of ["orchestrator", "chat", "decisions", "mail", "tasks"]) assert.equal(tabAllowed(t, member), false, t);
// The outside-hosted member: no Leads, Ideas, Sessions or Documents either.
for (const t of ["sessions", "documents", "leads", "ideas", "orchestrator"]) assert.equal(tabAllowed(t, bot), false, t);
for (const t of ["mission", "week", "agents", "inbox", "settings"]) assert.equal(tabAllowed(t, bot), true, t);
// A member's Settings: Account, Devices and Notifications only; People is the owners'.
assert.deepEqual(["account", "people", "devices", "private", "notifications", "email"].filter((s) => sectionAllowed(s, member)),
  ["account", "devices", "notifications"]);
assert.equal(sectionAllowed("people", owner), true);

const all = [{ id: "a", title: "ORBIT" }, { id: "b", title: "NORTHWIND" }, { id: "c", title: "Initech" }];
assert.deepEqual(venturesLine("owner", [], all), { text: "All ventures (owner)", chips: [] });
assert.deepEqual(venturesLine("member", ["a"], all), { text: "", chips: ["ORBIT"] });
assert.deepEqual(venturesLine("member", ["a", "b", "c"], all), { text: "All three ventures", chips: [] });
assert.deepEqual(venturesLine("member", [], all), { text: "No ventures yet: sees nothing", chips: [] });
assert.deepEqual(venturesLine("member", ["gone"], all), { text: "No ventures yet: sees nothing", chips: [] });  // archived
assert.equal(filterLine(["a", "c"], all), "My ventures filter: ORBIT, Initech (hides, never blocks).");
assert.equal(filterLine([], all), "My ventures filter: none chosen yet. Pick them in Edit.");
assert.equal(mineLine(["ORBIT", "Globex", "Initech"], 7), "Showing ORBIT, Globex, Initech · 3 of 7. It only hides; turn it off to see all.");
assert.equal(mineLine([], 7), "");
assert.equal(invitesWaiting(1), "1 invite waiting");
assert.equal(invitesWaiting(2), "2 invites waiting");

// Only what changed goes to PATCH /people/{id}.
const dana = { role: "member", venture_ids: ["a"], outside_hosted: false };
assert.equal(personChanges(dana, { ...dana }), null);
assert.equal(personChanges(dana, { ...dana, venture_ids: ["a"] }), null);
assert.deepEqual(personChanges(dana, { ...dana, venture_ids: ["b", "a"] }), { venture_ids: ["b", "a"] });
assert.deepEqual(personChanges(dana, { ...dana, outside_hosted: true }), { outside_hosted: true });
assert.deepEqual(personChanges(dana, { ...dana, role: "owner", venture_ids: ["b"] }), { role: "owner" });
const botRow = { role: "member", venture_ids: ["a"], outside_hosted: true };
// Making the outside-hosted member an owner turns outside-hosted off (an owner never is).
assert.deepEqual(personChanges(botRow, { ...botRow, role: "owner" }), { role: "owner", outside_hosted: false });
assert.deepEqual(personChanges({ role: "owner", venture_ids: [], outside_hosted: false },
  { role: "member", venture_ids: [], outside_hosted: false }), { role: "member" });
console.log("check-people: ok");
