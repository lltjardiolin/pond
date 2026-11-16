// Focused check for the orchestrator link and panel helpers: `node scripts/check-orch-links.ts` (Node 24 strips the types).
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { leadsQuery, linkHashOk, panelLeads, panelTitle, planVenture, shownLinks } from "../src/orchLinks.ts";

const ID = "3f2a6b1c-0d4e-4f5a-8b9c-1d2e3f4a5b6c";
// exactly the ten templates
for (const ok of [`#leads?lead=${ID}`, `#documents?doc=${ID}`, `#agents?session=${ID}`, `#orchestrator?task=${ID}`,
  `#orchestrator?card=${ID}`, `#orchestrator?thread=${ID}`, "#week", "#orchestrator?panel=reminders", "#leads", "#ideas"]) {
  assert.equal(linkHashOk(ok), true, ok);
}
for (const bad of [
  "javascript:alert(1)", `javascript:#leads?lead=${ID}`, "#settings", "#mail", "#chat?c=" + ID, "#mission", "",
  "https://evil.example/#week", "#week?x=1", `#leads?lead=${ID}&x=1`, `#leads?lead=${ID}x`, "#leads?lead=12345",
  `#leads?doc=${ID}`, `#documents?lead=${ID}`, "#orchestrator?panel=memory", `#orchestrator?memory=${ID}`,
  `#agents?item=${ID}`, "#leads?stale=5", "#ideas ", " #week", "#week\n", `#orchestrator?thread=${ID}#week`,
  `#leads?lead=${ID.slice(0, 35)}`, "week", "##week", "#WEEK", "#Leads", `#leads?lead=${ID.toUpperCase()}`,
]) {
  assert.equal(linkHashOk(bad), false, JSON.stringify(bad));
}
assert.equal(linkHashOk(null), false);
assert.equal(linkHashOk(42), false);
// the buttons shown: well-formed, known hashes, at most three
assert.deepEqual(shownLinks([
  { target: "week", hash: "#week", label: "Open this week" },
  { target: "x", hash: "javascript:alert(1)", label: "Click" },
  { target: "lead", hash: `#leads?lead=${ID}`, label: "" },
  { target: "leads", hash: "#leads", label: "Open leads" },
  { target: "ideas", hash: "#ideas", label: "Open ideas" },
  { target: "reminders", hash: "#orchestrator?panel=reminders", label: "Open reminders" },
]).map((l) => l.hash), ["#week", "#leads", "#ideas"]);
assert.deepEqual(shownLinks(undefined), []);
assert.deepEqual(shownLinks("#week"), []);
// panels load from the app's own APIs with only well-formed filters
assert.equal(leadsQuery({}), "/api/v2/leads");
assert.equal(leadsQuery({ status: "active", venture_id: ID, venture: "Globex", stale_days: 5 }),
  `/api/v2/leads?status=active&venture=${ID}&stale_days=5`);
assert.equal(leadsQuery({ status: "hot" as never, venture_id: "x&admin=1", stale_days: 0 }), "/api/v2/leads");
assert.equal(panelTitle({ kind: "leads", args: { status: "active", venture: "Globex", stale_days: 5 } }),
  "Leads · Globex · active · no contact 5+ days");
assert.equal(panelTitle({ kind: "leads", args: {} }), "Leads");
assert.equal(panelTitle({ kind: "weekly_plan", args: { agent: "ORBIT" } }), "ORBIT's plan this week");
assert.deepEqual(panelLeads([{ id: 1, pending: false }, { id: 2, pending: true }]), [{ id: 1, pending: false }]);
const ventures = [{ venture_id: "v1", agents: ["ORBIT"] }, { venture_id: "v2", agents: ["Wren"] }];
assert.equal(planVenture(ventures, { agent: "wren" })?.venture_id, "v2");
assert.equal(planVenture(ventures, { agent: "ORBIT", venture_id: "v2" })?.venture_id, "v2");
assert.equal(planVenture(ventures, { agent: "Nobody" }), null);
assert.equal(planVenture(ventures, { agent: "ORBIT", venture_id: "v9" }), null);
console.log("orchestrator link helpers: ok");
