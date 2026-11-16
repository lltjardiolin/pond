// Focused check for the Leads screen's pure helpers (Release 3.4): `node scripts/check-leads.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import {
  contactLine, contactText, duplicateText, fieldOf, followUpAsk, isStale, pendingExpiry, pendingFrom, refusalText, sameLead, sourceDetail,
  sourceLabel, staleBanner, catchupLeadsLink,
} from "../src/leadText.ts";
import type { Lead } from "../src/api.ts";

const base: Lead = {
  id: "1", name: "Ana Torres", company: "Northwind Clinics", venture: { id: "v", title: "ORBIT" }, source: "mail", next_step: "Send the outline",
  status: "active", pending: false, last_contact: { at: "2026-11-09T02:00:00Z", by: "mail", label: "VERIFIED" }, days_since_contact: 2,
  created_at: "2026-11-05T02:00:00Z", email: "ana@northwind.example",
};
assert.equal(contactText(base), "2 days ago");
assert.equal(contactLine(base), "Last contact 2 days ago");
assert.equal(contactLine({ ...base, days_since_contact: 0 }), "Last contact today");
assert.equal(contactText({ ...base, days_since_contact: 1 }), "Yesterday");
assert.equal(contactText({ ...base, days_since_contact: 7 }), "No contact in 7 days");
assert.equal(isStale({ ...base, days_since_contact: 5 }), true);
assert.equal(isStale({ ...base, days_since_contact: 9, status: "won" }), false);  // only active leads go amber
assert.equal(isStale({ ...base, days_since_contact: 9, pending: true }), false);
assert.equal(contactText({ ...base, last_contact: null, days_since_contact: 1 }), "No contact yet");
assert.equal(contactText({ ...base, last_contact: null, days_since_contact: 6 }), "No contact in 6 days");  // counts from saving
assert.equal(sourceLabel("apollo"), "Apollo");
assert.equal(sourceDetail(base, false), "");  // members see the source kind only
assert.equal(sourceDetail({ ...base, saved_by: "Kim" }, true), "saved by Kim");
assert.equal(sourceDetail(base, true), "saved Thu 5 Nov");
const now = new Date("2026-11-06T03:00:00Z").getTime();
assert.equal(pendingExpiry("2026-11-05T02:00:00Z", now), "Deleted in 6 days if not saved");
assert.equal(pendingExpiry("2026-11-06T02:00:00Z", now), "Deleted in 7 days if not saved");
assert.equal(pendingExpiry("2026-10-01T02:00:00Z", now), "Deleted today if not saved");
assert.equal(pendingExpiry(new Date(now - 6 * 86400_000).toISOString(), now), "Deleted in 1 day if not saved");
assert.equal(pendingFrom({ ...base, source: "apollo" }), "From an Apollo search in Orchestrator · ORBIT");
assert.equal(pendingFrom({ ...base, venture: null }), "From mail · No venture");
assert.equal(fieldOf("a next step must not contain an amount"), "next_step");
assert.equal(fieldOf("a lead name must not contain a phone number"), "name");
assert.equal(fieldOf("a company is at most 120 characters on one line"), "company");
assert.equal(fieldOf("the mail address must look like name@example.com"), "email");
assert.equal(fieldOf("unknown or archived venture"), "venture");
assert.equal(refusalText("a next step must not contain an amount"), "Leave amounts out. Leads carry no prices or deal values.");
assert.equal(refusalText("a lead name must not contain a phone number"), "A lead name must not contain a phone number.");
assert.equal(duplicateText(base, "already a lead: Ana Torres, Northwind Clinics"), "Ana Torres at Northwind Clinics is already a lead in ORBIT.");
assert.equal(duplicateText(null, "already a lead: Ana Torres, Northwind Clinics"), "Already a lead: Ana Torres, Northwind Clinics.");
assert.equal(sameLead([base], "  ana   torres ", "NORTHWIND clinics")?.id, "1");
assert.equal(sameLead([base], "Ana Torres", ""), null);
assert.match(followUpAsk(base), /^Ask the ORBIT agent to draft a follow-up to the lead "Ana Torres"\. Don't send anything/);
assert.equal(staleBanner(2), "Catch me up said: “2 leads, no contact in 5+ days.”");
assert.equal(staleBanner(1), "Catch me up said: “1 lead, no contact in 5+ days.”");
assert.equal(catchupLeadsLink({ kind: "stale_leads", link: { tab: "leads", stale: 5 } }), "#leads?stale=5&from=catchup");
assert.equal(catchupLeadsLink({ kind: "stale_leads", link: { tab: "leads", stale: -3 } }), "#leads?stale=5&from=catchup");
assert.equal(catchupLeadsLink({ kind: "stale_leads", link: "#agents?item=x" }), null);
assert.equal(catchupLeadsLink({ kind: "card", link: { tab: "leads", stale: 5 } }), null);
console.log("check-leads: ok");
