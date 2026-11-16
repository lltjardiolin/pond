// Focused check for Settings → Ventures' pure helpers (Release 3.3): `node scripts/check-ventures.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import { accountCount, agentLabel, alsoIn, archivedLine, cardVenture, mapsNothing, planAgentNames, planEdits, planKey, planScope, planShared, sentence, sharedAgents, staleLine } from "../src/ventureText.ts";
import type { Integration } from "../src/api.ts";

const agents = [{ agent_key: "hermes-orbit-linux:default", agent: "Atlas" }, { agent_key: "hermes-planner:default", agent: "Remy" }];
const integrations = [{ id: "hermes-orbit-linux", display_name: "ORBIT" }, { id: "hermes-planner", display_name: "Initech" }] as Integration[];
assert.equal(agentLabel("hermes-orbit-linux:default", agents, integrations), "Atlas · ORBIT");
assert.equal(agentLabel("hermes-planner:default", agents, integrations), "Remy · Initech");  // the planner like any agent
assert.equal(agentLabel("hermes-planner:default", agents, []), "Remy");
assert.equal(agentLabel("gone:main", agents, integrations), "gone:main");
// The backend's wording, made a sentence; an address keeps its case.
assert.equal(sentence("owner@initech.example is already mapped to Initech"), "owner@initech.example is already mapped to Initech.");
assert.equal(sentence("Remy is already mapped to Initech"), "Remy is already mapped to Initech.");
assert.equal(sentence("a venture title must not contain an amount"), "A venture title must not contain an amount.");
assert.equal(sentence("Done."), "Done.");
assert.equal(archivedLine({ slug: "old-pilot-project", archived_at: "2026-11-02T03:00:00+00:00" }),
  "#old-pilot-project · archived Mon 2 Nov");
assert.equal(mapsNothing({ agent_keys: [], mail_accounts: 0 }), true);
assert.equal(mapsNothing({ agent_keys: [], mail_accounts: 1 }), false);  // a viewer's row with hidden addresses
assert.equal(accountCount(0), "None");
assert.equal(accountCount(1), "1 mail account");
assert.equal(accountCount(2), "2 mail accounts");
// Release 3.7: a shared agent's chips say where else it works; archived ventures do not count.
const vs = [
  { id: "a", title: "Alpha", agent_keys: ["k1", "k2"], archived_at: null },
  { id: "b", title: "Bravo", agent_keys: ["k1"], archived_at: null },
  { id: "c", title: "Charlie", agent_keys: ["k1"], archived_at: null },
  { id: "d", title: "Delta", agent_keys: ["k1"], archived_at: "2026-11-01T00:00:00Z" },
];
assert.equal(alsoIn("k1", vs, "a"), "also in Bravo, Charlie");
assert.equal(alsoIn("k2", vs, "a"), null);
assert.equal(alsoIn("k1", vs, "b"), "also in Alpha, Charlie");
// The "For:" picker: none for an agent in one venture, ventures + Shared for a shared one, a re-pick when stale.
const A = { id: "a", title: "Alpha" }, B = { id: "b", title: "Bravo" };
assert.equal(cardVenture({ venture_id: "a", venture_title: "Alpha", venture_options: [A] }), null);
assert.equal(cardVenture({ venture_id: null, venture_options: [] }), null);
assert.equal(cardVenture({}), null);
assert.deepEqual(cardVenture({ venture_id: null, venture_options: [A, B] }),
  { label: "Shared", stale: false, choices: [{ id: "a", title: "Alpha" }, { id: "b", title: "Bravo" }, { id: null, title: "Shared" }] });
assert.deepEqual(cardVenture({ venture_id: "b", venture_title: "Bravo", venture_options: [A, B] })?.label, "Bravo");
assert.deepEqual(cardVenture({ venture_id: "b", venture_title: "Bravo", venture_options: [A] }),
  { label: "Bravo", stale: true, choices: [{ id: "a", title: "Alpha" }] });
assert.deepEqual(cardVenture({ venture_id: "b", venture_title: "Bravo", venture_options: [] }),
  { label: "Bravo", stale: true, choices: [{ id: null, title: "Shared" }] });
assert.equal(staleLine("Wren", "Bravo"), "Wren is no longer in Bravo. Pick a venture, then approve.");
assert.equal(sharedAgents(vs), true);
assert.equal(sharedAgents([{ agent_keys: ["k1", "k1"], archived_at: null }, { agent_keys: ["k2"], archived_at: null }]), false);
assert.equal(sharedAgents([{ agent_keys: ["k1"], archived_at: null }, { agent_keys: ["k1"], archived_at: "2026-11-01" }]), false);
// Release 3.7 Task 5: a shared agent's morning plan entries are keyed by agent and venture.
const plan = [{ agent_key: "k1", agent: "Wren", venture_id: "a" }, { agent_key: "k1", agent: "Wren", venture_id: "b" },
  { agent_key: "k2", agent: "Atlas" }];
assert.deepEqual(plan.map(planKey), ["k1|a", "k1|b", "k2"]);
assert.deepEqual(planEdits(plan, { "k1|b": ["Check backups"], k2: [] }),
  [{ agent_key: "k1", venture_id: "b", items: ["Check backups"] }, { agent_key: "k2", items: [] }]);
assert.deepEqual(planEdits(plan, {}), []);
assert.deepEqual(planAgentNames(plan), ["Wren", "Atlas"]);
// Fix round 1: a shared agent's Shared entry has no venture_id; its edit names no venture.
const sharedEntry = { agent_key: "k1", agent: "Wren", venture_id: null, venture: "Shared" };
assert.equal(planShared(sharedEntry), true);
assert.equal(planShared(plan[2]), false);
assert.equal(planKey(sharedEntry), "k1");
assert.deepEqual(planEdits([...plan, sharedEntry], { k1: ["x"] }), [{ agent_key: "k1", items: ["x"] }]);
assert.equal(planScope(plan[0]), " for this venture");
assert.equal(planScope({ ...plan[0], venture: "Alpha" }), " for Alpha");
assert.equal(planScope(sharedEntry), " for Shared work");
assert.equal(planScope(plan[2]), "");
console.log("check-ventures: ok");
