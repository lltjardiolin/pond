// Focused check for the Review screen's and Weekly plan card's pure helpers (Release 3.3): `node scripts/check-week.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import {
  addDays, agentReport, countedLine, dayWithYear, errorVenture, historySub, itemChip, metricText, stageSummary, stagesOf,
  sharedLine, unescapeOnce, unmappedLine, ventureSub, weekOf, weeklyEditProblem,
} from "../src/weekText.ts";

assert.equal(weekOf("2026-11-09"), "Week of Mon 9 Nov");
assert.equal(dayWithYear("2026-11-16"), "Mon 16 Nov 2026");
assert.equal(addDays("2026-11-09", 7), "2026-11-16");
assert.equal(addDays("2026-12-28", 7), "2027-01-04");
assert.equal(metricText(null), "—");
assert.equal(metricText(0), "0");
assert.equal(ventureSub({ agents: ["Remy"], addresses: ["owner@initech.example"], mail_accounts: 1 }), "Remy · owner@initech.example");
assert.equal(ventureSub({ agents: [], addresses: [], mail_accounts: 0 }), "Nothing mapped");
assert.equal(ventureSub({ agents: [], addresses: [], mail_accounts: 2 }), "2 mail addresses");  // a viewer sees counts only
assert.equal(unmappedLine({ agents: ["Echo"], addresses: 1 }), "Not mapped: Echo (agent) · 1 mail account");
assert.equal(unmappedLine({ agents: [], addresses: 3 }), "Not mapped: 3 mail accounts");
assert.equal(unmappedLine({ agents: [], addresses: 0 }), null);
assert.equal(sharedLine({ agent: "Echo", agent_key: "k", delivered: 3, replied: 0, confirmed: 0 }), "Echo, shared: 3 tasks");
assert.equal(sharedLine({ agent: "Echo", agent_key: "k", delivered: 1, replied: 0, confirmed: 0 }), "Echo, shared: 1 task");
assert.equal(sharedLine({ agent: "Wren", agent_key: "k", delivered: 3, replied: 1, confirmed: 1 }), "Wren, shared: 3 tasks (1 replied, 1 confirmed)");
assert.equal(sharedLine({ agent: "Wren", agent_key: "k", delivered: 0, replied: 0, confirmed: 2 }), "Wren, shared: 0 tasks (2 confirmed)");
assert.deepEqual(stagesOf("not delivered").delivered.done, false);
assert.equal(stagesOf("planned").delivered.done, null);  // pending, never "not delivered"
assert.equal(stagesOf("confirmed").confirmed.done, true);
assert.equal(stagesOf("confirmed").reported.done, false);  // only an agent's report fills "reported"
assert.equal(stageSummary([{ stage: "confirmed" }, { stage: "reported" }, { stage: "delivered" }]),
  "3 items · 1 confirmed · 1 reported · 1 delivered");
assert.equal(stageSummary([{ stage: "planned" }]), "1 item · 1 planned");
const card = { id: "c", expires_at: "2026-11-16T07:00:00+08:00", decided_at: "2026-11-14T09:40:00+08:00" };
assert.equal(historySub({ week_start: "2026-11-09", drafted_by: "planner", has_card: true, stored: true, scorecard_doc_id: null,
  card: { ...card, status: "approved" } }), "The planner · plan approved Sat 14 Nov");
assert.equal(historySub({ week_start: "2026-10-26", drafted_by: "loki", has_card: true, stored: true, scorecard_doc_id: null,
  card: { ...card, status: "expired" } }), "Drafted by Orchestrator; planner not available · card expired");
assert.equal(historySub({ week_start: "2026-10-19", drafted_by: null, has_card: false, stored: true, scorecard_doc_id: null,
  card: null }), "scorecard only");
assert.equal(countedLine(false, "2026-11-13T09:00:00Z"), "Counted from Mon 00:00 to Fri 13 Nov 17:00 from the app's own records. Counts only.");
assert.equal(countedLine(true, "2026-11-13T09:24:00Z"), "This week, counted live to now (Fri 13 Nov 17:24). Counts only.");
// the planner's stored words: the wrapper goes, entities are undone once, the result is text (React never parses it)
assert.equal(unescapeOnce("&lt;b&gt; &amp;amp; &quot;x&quot; &#x27;y&#x27;"), "<b> &amp; \"x\" 'y'");
assert.equal(agentReport("What Remy reports, week of Mon 9 Nov 2026 [T:abc]:\n<agent_content>ORBIT: &lt;b&gt;done&lt;/b&gt; &amp; ok</agent_content>"),
  "ORBIT: <b>done</b> & ok");
assert.equal(agentReport("<agent_content>a &lt;/agent_content&gt; b</agent_content>"), "a </agent_content> b");
assert.equal(agentReport("plain Orchestrator text"), null);
assert.equal(errorVenture("item 3 for ORBIT reaches outside the company; ask Orchestrator to make it its own card", ["ORBIT", "Initech"]), "ORBIT");
assert.equal(errorVenture("item 1 for Initech contains card_number; nothing was saved", ["ORBIT", "Initech"]), "Initech");
assert.equal(errorVenture("something else", ["ORBIT"]), null);
assert.equal(weeklyEditProblem("ORBIT", Array(8).fill("x")), "Up to 7 items for ORBIT; this has 8.");
assert.equal(weeklyEditProblem("ORBIT", ["x".repeat(201)]), "Item 1 is 201 characters; keep each under 200.");
assert.equal(weeklyEditProblem("ORBIT", ["ok"]), null);
// Task 7 fix 1 (I2): a planned item carries no chip; other stages keep theirs
assert.equal(itemChip("planned", "OWNER-CONFIRMED"), null);
assert.equal(itemChip("planned", null), null);
assert.equal(itemChip("confirmed", "OWNER-CONFIRMED"), "OWNER-CONFIRMED");
assert.equal(itemChip("reported", "AGENT-REPORTED"), "AGENT-REPORTED");
assert.equal(itemChip("not delivered", "VERIFIED"), "VERIFIED");
console.log("check-week: ok");
