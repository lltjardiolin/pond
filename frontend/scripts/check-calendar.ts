// Focused check for the Calendar screen's pure helpers (Release 3.8 Task 7): `node scripts/check-calendar.ts`.
import assert from "node:assert/strict";
import { setLocalZone } from "../src/localtime.ts";
setLocalZone(8 * 60);  // the checks below use a UTC+8 instance
import {
  addDaysIso, attendeeCount, splitDay, calendarName, chipsFor, chipText, connectErrorText, dayLabel, defaultEnd, eventBody, eventDays,
  formProblem, groupAgenda, inviteLine, layoutDay, localIsoDate, monthGrid, nextLine, periodTitle, rangeFor, safeLink, shiftAnchor,
  splitGuests, statusText, timeRange, weekDays, whenLine, type CalEvent,
  calendarCardOf, cardWhen, changeRows, eventCardLines, guestsSeeLine, shareCardLine, shareOf, type CalChangeCard,
} from "../src/calendarText.ts";
import { sectionAllowed, tabAllowed } from "../src/peopleText.ts";

const ev = (over: Partial<CalEvent>): CalEvent => ({
  id: "e", title: "Call", start: "2026-11-17T15:00:00+08:00", end: "2026-11-17T15:30:00+08:00", all_day: false, start_date: null,
  end_date: null, location: null, description: null, attendees: [], organizer_email: null, html_link: null, ...over,
});
const allDay = (title: string, start: string, endExclusive: string): CalEvent => ev({
  id: title, title, all_day: true, start_date: start, end_date: endExclusive,
  start: `${start}T00:00:00+08:00`, end: `${endExclusive}T00:00:00+08:00`,
});

// day labels (local)
assert.equal(dayLabel("2026-11-17", "2026-11-17"), "Today");
assert.equal(dayLabel("2026-11-18", "2026-11-17"), "Tomorrow");
assert.equal(dayLabel("2026-11-19", "2026-11-17"), "Thu 19 Nov");
assert.equal(dayLabel("2026-11-16", "2026-11-17"), "Mon 16 Nov");
assert.equal(addDaysIso("2026-12-31", 1), "2027-01-01");
assert.equal(localIsoDate("2026-11-17T16:30:00Z"), "2026-11-18");  // 00:30 local the next day

// time ranges: UTC inputs shown in local, an en dash, across midnight
assert.equal(timeRange("2026-11-17T07:00:00Z", "2026-11-17T07:30:00Z"), "15:00–15:30");
assert.equal(timeRange("2026-11-17T23:00:00+08:00", "2026-11-18T00:30:00+08:00"), "23:00–00:30");

// the agenda: by day, all-day first, then by start; days without events left out; multi-day all-day on each day
const agenda = groupAgenda([
  ev({ id: "b", title: "Late", start: "2026-11-17T10:00:00Z", end: "2026-11-17T11:00:00Z" }),
  ev({ id: "a", title: "Early", start: "2026-11-17T01:00:00Z", end: "2026-11-17T02:00:00Z" }),
  allDay("Offsite", "2026-11-17", "2026-11-19"),
  ev({ id: "far", title: "Too far", start: "2026-12-20T01:00:00Z", end: "2026-12-20T02:00:00Z" }),
], "2026-11-17");
assert.deepEqual(agenda.map((g) => g.day), ["2026-11-17", "2026-11-18"]);
assert.deepEqual(agenda[0].events.map((e) => e.title), ["Offsite", "Early", "Late"]);
assert.equal(agenda[0].label, "Today");
assert.deepEqual(agenda[1].events.map((e) => e.title), ["Offsite"]);
assert.equal(agenda[1].label, "Tomorrow");

// all-day ends are Google's exclusive end: a one-day event covers one day, a three-day event three
assert.deepEqual(eventDays(allDay("One", "2026-11-20", "2026-11-21")), ["2026-11-20"]);
assert.deepEqual(eventDays(allDay("Three", "2026-11-20", "2026-11-23")), ["2026-11-20", "2026-11-21", "2026-11-22"]);
assert.equal(whenLine(allDay("Three", "2026-11-20", "2026-11-23"), "2026-11-17"), "Fri 20 Nov – Sun 22 Nov · All day");
assert.equal(whenLine(allDay("One", "2026-11-18", "2026-11-19"), "2026-11-17"), "Tomorrow · All day");
// a timed event ending at midnight does not spill into the next day; one crossing midnight does
assert.deepEqual(eventDays(ev({ start: "2026-11-17T22:00:00+08:00", end: "2026-11-18T00:00:00+08:00" })), ["2026-11-17"]);
assert.deepEqual(eventDays(ev({ start: "2026-11-17T23:00:00+08:00", end: "2026-11-18T00:30:00+08:00" })), ["2026-11-17", "2026-11-18"]);
assert.equal(whenLine(ev({}), "2026-11-17"), "Today · 15:00–15:30");

// the Add form
assert.equal(defaultEnd("09:45"), "10:15");
assert.equal(defaultEnd("23:45"), "00:15");
assert.equal(inviteLine(["a@example.com", "b@example.org"]), "Google will email the invitation to: a@example.com, b@example.org");
assert.deepEqual(splitGuests("A@example.com, b@example.org; a@example.com\nc@example.net"), ["a@example.com", "b@example.org", "c@example.net"]);
const form = { title: " Call with Ana ", date: "2026-11-19", start: "23:00", end: "00:30", allDay: false, location: "", notes: "",
  guests: "ana@example.com", emailGuests: false };
assert.equal(formProblem(form), null);
assert.deepEqual(eventBody(form, "11111111-2222-4333-8444-555555555555"), {
  title: "Call with Ana", start: "2026-11-19T23:00:00+08:00", end: "2026-11-20T00:30:00+08:00", all_day: false, location: "",
  notes: "", guests: ["ana@example.com"], email_guests: false, request_id: "11111111-2222-4333-8444-555555555555" });
assert.equal(eventBody({ ...form, guests: "", emailGuests: true }, "r").email_guests, false);  // no guests, nobody emailed
assert.deepEqual(eventBody({ ...form, allDay: true }, "r").end, "2026-11-20");
assert.equal(formProblem({ ...form, title: " " }), "Give the event a title.");
assert.equal(formProblem({ ...form, end: "23:00" }), "The event must end after it starts.");
assert.equal(formProblem({ ...form, guests: "ana@example.com, not-an-email" }), "\"not-an-email\" is not an email address.");

// status words
assert.equal(statusText("reconnect"), "Google access ended. Connect again");
assert.equal(statusText("partial"), "Some calendars didn't answer.");
assert.equal(statusText("error"), "Google didn't answer; showing what Pond had.");
assert.equal(statusText("ok"), "");
assert.equal(connectErrorText("denied"), "Google Calendar was not connected: the Google page was cancelled.");
assert.equal(connectErrorText("<script>"), "Google Calendar was not connected. Try Connect again.");
assert.equal(attendeeCount(3), "3 guests");
assert.equal(attendeeCount(1), "1 guest");
assert.equal(attendeeCount(0), "");

// the month grid: Mon first, six weeks; Nov 2026 starts Mon 26 Oct and ends Sun 6 Dec
const grid = monthGrid("2026-11", "2026-11-17");
assert.equal(grid.length, 42);
assert.equal(grid[0].day, "2026-10-26");
assert.equal(grid[41].day, "2026-12-06");
assert.equal(grid[0].inMonth, false);
assert.equal(grid.find((c) => c.day === "2026-11-01")?.inMonth, true);
assert.equal(grid.filter((c) => c.isToday).map((c) => c.day).join(), "2026-11-17");
assert.equal(monthGrid("2026-11-17", "2026-11-17")[0].day, "2026-10-26");  // any day of the month
assert.equal(monthGrid("2026-06", "2026-11-17")[0].day, "2026-06-01");  // a month starting on a Monday

// the week: Mon..Sun around any day
assert.deepEqual(weekDays("2026-11-19"), ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-21", "2026-11-22"]);
assert.deepEqual(weekDays("2026-11-22")[0], "2026-11-16");  // a Sunday belongs to the week before
assert.deepEqual(rangeFor("month", "2026-11-17"), { from: "2026-10-26", days: 42 });
assert.deepEqual(rangeFor("week", "2026-11-19"), { from: "2026-11-16", days: 7 });
assert.deepEqual(rangeFor("agenda", "2026-11-17"), { from: "2026-11-17", days: 15 });
assert.equal(shiftAnchor("month", "2026-01-31", 1), "2026-02-01");
assert.equal(shiftAnchor("month", "2026-01-15", -1), "2025-12-01");
assert.equal(shiftAnchor("week", "2026-11-19", 1), "2026-11-26");
assert.equal(shiftAnchor("agenda", "2026-11-17", 1), "2026-12-02");
assert.equal(periodTitle("month", "2026-11-17"), "November 2026");
assert.equal(periodTitle("week", "2026-11-19"), "16–22 Nov 2026");
assert.equal(periodTitle("week", "2026-12-30"), "28 Dec 2026 – 3 Jan 2027");
assert.equal(periodTitle("week", "2026-11-30"), "30 Nov – 6 Dec 2026");

// the hour grid: two overlapping events side by side, a third after them full width
const laid = layoutDay([
  ev({ id: "x", start: "2026-11-17T09:00:00+08:00", end: "2026-11-17T10:00:00+08:00" }),
  ev({ id: "y", start: "2026-11-17T09:30:00+08:00", end: "2026-11-17T10:30:00+08:00" }),
  ev({ id: "z", start: "2026-11-17T11:00:00+08:00", end: "2026-11-17T11:10:00+08:00" }),
], "2026-11-17");
const pos = Object.fromEntries(laid.map((l) => [l.event.id, l]));
assert.deepEqual([pos.x.col, pos.x.cols, pos.y.col, pos.y.cols], [0, 2, 1, 2]);
assert.deepEqual([pos.z.col, pos.z.cols], [0, 1]);
assert.equal(pos.x.top, 9 * 60);
assert.equal(pos.x.height, 60);
assert.equal(pos.z.height, 20);  // a short event still has room for its title
// the Week grid's rows are chosen on real times: 06:50–06:55 stays in Before (not drawn as 06:50–07:10 on the grid);
// a Before-row event does not take an overlap column from a grid event; 23:00 goes to After
const sp = splitDay([
  ev({ id: "b1", start: "2026-11-17T06:50:00+08:00", end: "2026-11-17T06:55:00+08:00" }),
  ev({ id: "b2", start: "2026-11-17T06:00:00+08:00", end: "2026-11-17T06:45:00+08:00" }),
  ev({ id: "g1", start: "2026-11-17T06:30:00+08:00", end: "2026-11-17T07:30:00+08:00" }),
  ev({ id: "a1", start: "2026-11-17T23:00:00+08:00", end: "2026-11-17T23:30:00+08:00" }),
], "2026-11-17");
assert.deepEqual(sp.before.map((e) => e.id).sort(), ["b1", "b2"]);
assert.deepEqual(sp.after.map((e) => e.id), ["a1"]);
assert.deepEqual(sp.grid.map((l) => [l.event.id, l.col, l.cols]), [["g1", 0, 1]]);
// a midnight-crossing event's next-day part (00:00–00:30) is a Before-row event there
assert.deepEqual(splitDay([ev({ id: "n", start: "2026-11-20T23:00:00+08:00", end: "2026-11-21T00:30:00+08:00" })], "2026-11-21").before.length, 1);
// an event from the evening before is clipped to the day
const night = layoutDay([ev({ id: "n", start: "2026-11-16T23:00:00+08:00", end: "2026-11-17T01:00:00+08:00" })], "2026-11-17")[0];
assert.deepEqual([night.top, night.height], [0, 60]);

// month chips: at most three, then "+N more"; all-day first
const five = [1, 2, 3, 4, 5].map((n) => ev({ id: `c${n}`, title: `T${n}`, start: `2026-11-17T0${n}:00:00Z`, end: `2026-11-17T0${n}:30:00Z` }));
const chips = chipsFor([...five, allDay("Holiday", "2026-11-16", "2026-11-18")], "2026-11-17");
assert.equal(chips.shown.length, 3);
assert.equal(chips.more, 3);
assert.equal(chips.shown[0].title, "Holiday");
const c5 = chipsFor(five, "2026-11-17");
assert.deepEqual([c5.shown.length, c5.more], [3, 2]);
assert.equal(chipText(five[0]), "09:00 T1");
assert.equal(chipText(allDay("Holiday", "2026-11-16", "2026-11-18")), "Holiday");
assert.equal(chipsFor(five, "2026-11-18").shown.length, 0);
// a cross-midnight timed event: its start time on the first day, a cue on the next
const cross = ev({ title: "Night deploy", start: "2026-11-20T23:00:00+08:00", end: "2026-11-21T00:30:00+08:00" });
assert.equal(chipText(cross, "2026-11-20"), "23:00 Night deploy");
assert.equal(chipText(cross, "2026-11-21"), "↳ until 00:30 Night deploy");
assert.equal(chipsFor([cross], "2026-11-21").shown.length, 1);
const long = ev({ title: "Trip", start: "2026-11-20T20:00:00+08:00", end: "2026-11-22T08:00:00+08:00" });
assert.equal(chipText(long, "2026-11-21"), "↳ Trip");
assert.equal(chipText(long, "2026-11-22"), "↳ until 08:00 Trip");

// the Overview's "Next:" line
const now = Date.parse("2026-11-17T06:00:00Z");  // 14:00 local
assert.equal(nextLine([ev({ title: "Call with Ana" })], now, "2026-11-17"), "Next: 15:00 Call with Ana");
assert.equal(nextLine([ev({ title: "Done", start: "2026-11-17T09:00:00+08:00", end: "2026-11-17T10:00:00+08:00" }),
  ev({ title: "Demo", start: "2026-11-18T09:00:00+08:00", end: "2026-11-18T10:00:00+08:00" })], now, "2026-11-17"), "Next: Tomorrow 09:00 Demo");
assert.equal(nextLine([allDay("Holiday", "2026-11-17", "2026-11-18")], now, "2026-11-17"), null);
assert.equal(nextLine([ev({ title: "" })], now, "2026-11-17"), "Next: 15:00 (no title)");

// calendar names never show an id
assert.equal(calendarName({ id: "primary", name: "owner@example.com", primary: true }, 0), "owner@example.com");
assert.equal(calendarName({ id: "abc123@group.calendar.google.com", name: "abc123@group.calendar.google.com", primary: false }, 1), "Calendar 2");
assert.equal(calendarName({ id: "x", name: "Team 0f8fad5b-d9cb-469f-a165-70867728950e", primary: false }, 2), "Calendar 3");
assert.equal(calendarName({ id: "x", name: "Holidays in Ireland", primary: false }, 2), "Holidays in Ireland");

// links: https only
assert.equal(safeLink("https://www.google.com/calendar/event?eid=x"), "https://www.google.com/calendar/event?eid=x");
assert.equal(safeLink("https://calendar.google.com/calendar/event?eid=x"), "https://calendar.google.com/calendar/event?eid=x");
assert.equal(safeLink("javascript:alert(1)"), null);
assert.equal(safeLink("http://www.google.com/calendar/event?eid=x"), null);
assert.equal(safeLink("https://evil.example/calendar"), null);
assert.equal(safeLink("https://www.google.com.evil.example/calendar"), null);
assert.equal(safeLink("https://www.google.com/search?q=x"), null);
assert.equal(safeLink("https://www.google.com/calendarx.evil/"), null);
assert.equal(safeLink("https://calendar.google.com.evil.example/"), null);
assert.equal(safeLink(null), null);

// who gets the Calendar: everyone signed in, except the outside-hosted member (it never connects a calendar)
assert.equal(tabAllowed("calendar", { role: "owner" }), true);
assert.equal(tabAllowed("calendar", { role: "member" }), true);
assert.equal(tabAllowed("calendar", { role: "member", outside_hosted: true }), false);
assert.equal(sectionAllowed("calendar", { role: "member" }), true);
assert.equal(sectionAllowed("calendar", { role: "member", outside_hosted: true }), false);

// --- Release 3.8 Task 8: the calendar cards (Chat, the orchestrator, Decisions) --------------------------------------
const addCard = {
  op: "add", event_id: "abc", title: "Lunch with Ana", start: "2026-11-18T12:00:00+08:00", end: "2026-11-18T13:00:00+08:00",
  all_day: false, location: "Cafe Uno", notes: "Bring the deck", guests: ["ana@example.com", "ben@example.com"],
  email_guests: false, seen_by_guests: true, tainted: false,
};
// an add: title, local day and time, where, notes, guests; nobody emailed unless asked
assert.deepEqual(eventCardLines(addCard), [
  "Lunch with Ana", "Wed 18 Nov, 12:00–13:00", "Where: Cafe Uno", "Notes: Bring the deck",
  "Guests: ana@example.com, ben@example.com", "Google emails nobody: the guests are only added to the event.",
]);
// with emailing: the invite line names every guest
assert.deepEqual(eventCardLines({ ...addCard, email_guests: true }).slice(-1),
  ["Google will email the invitation to: ana@example.com, ben@example.com"]);
// no guests, no location, no notes: only what will be written
assert.deepEqual(eventCardLines({ ...addCard, location: "", notes: "", guests: [], seen_by_guests: false }),
  ["Lunch with Ana", "Wed 18 Nov, 12:00–13:00"]);
assert.deepEqual(eventCardLines({ ...addCard, title: "  ", guests: [] }).slice(0, 1), ["(no title)"]);
// UTC input still shows local
assert.equal(cardWhen("2026-11-18T04:00:00Z", "2026-11-18T05:00:00Z", false), "Wed 18 Nov, 12:00–13:00");
// across midnight names both days
assert.equal(cardWhen("2026-11-19T22:00:00+08:00", "2026-11-20T01:00:00+08:00", false), "Thu 19 Nov 22:00 – Fri 20 Nov 01:00");
// all-day: Google's end is exclusive, so a one-day event on 20 Nov ends 21 Nov and reads as one day
assert.equal(cardWhen("2026-11-20", "2026-11-21", true), "Fri 20 Nov, all day");
assert.equal(cardWhen("2026-11-19", "2026-11-22", true), "Thu 19 Nov – Sat 21 Nov, all day");
assert.equal(cardWhen("2026-11-20", "2026-11-20", true), "Fri 20 Nov, all day");  // a bad end still shows one day
assert.equal(cardWhen("2026-11-20T09:00:00+08:00", null, false), "Fri 20 Nov, 09:00");
// a change: "Before → After" per changed field, only the fields that change
const changeCard = {
  op: "change", google_id: "g1", etag: "\"3\"",
  before: { title: "Lunch", all_day: false, start: "2026-11-18T12:00:00+08:00", end: "2026-11-18T13:00:00+08:00",
    location: "Cafe Uno", notes: "Bring the deck" },
  after: { start: "2026-11-18T13:00:00+08:00", end: "2026-11-18T14:00:00+08:00", all_day: false, location: "" },
  seen_by_guests: false, tainted: false,
};
assert.deepEqual(eventCardLines(changeCard), [
  "When: Wed 18 Nov, 12:00–13:00 → Wed 18 Nov, 13:00–14:00",
  "Where: Cafe Uno → (removed)",
]);
assert.deepEqual(eventCardLines({ ...changeCard, after: { title: "Lunch with Ana", notes: "New notes" } }), [
  "Title: Lunch → Lunch with Ana", "Notes: Bring the deck → New notes",
]);
assert.deepEqual(eventCardLines({ ...changeCard, before: { ...changeCard.before, location: "" }, after: { location: "Cafe Dos" } }),
  ["Where: (none) → Cafe Dos"]);
// final fix (m3): placeholders are flagged, so a payload that reads "(removed)" is not shown as one
{
  const rows = changeRows(calendarCardOf(changeCard) as CalChangeCard);
  assert.deepEqual(rows.map((r) => [r.label, r.beforeEmpty, r.afterEmpty]), [["When", false, false], ["Where", false, true]]);
  const literal = changeRows(calendarCardOf({ ...changeCard, after: { location: "(removed)" } }) as CalChangeCard);
  assert.deepEqual(literal.map((r) => [r.after, r.afterEmpty]), [["(removed)", false]]);
}
// timed → all-day, exclusive end
assert.deepEqual(eventCardLines({ ...changeCard, after: { start: "2026-11-20", end: "2026-11-21", all_day: true } }),
  ["When: Wed 18 Nov, 12:00–13:00 → Fri 20 Nov, all day"]);
// guests see it
assert.equal(guestsSeeLine("add"), "Guests will see this in their calendars.");
assert.equal(guestsSeeLine("change"), "Guests will see this change in their calendars.");
// payload parsing: tainted when true or missing; a change's seen_by_guests missing counts as true
assert.equal(calendarCardOf({ ...addCard, tainted: undefined })?.tainted, true);
assert.equal(calendarCardOf(addCard)?.tainted, false);
const { seen_by_guests: _s, ...noSeen } = changeCard; void _s;
assert.equal(calendarCardOf(noSeen)?.seen_by_guests, true);
assert.equal(calendarCardOf({ op: "add", title: 3 }), null);
assert.equal(calendarCardOf({ op: "delete" }), null);
assert.equal(calendarCardOf(null), null);
assert.deepEqual(eventCardLines({ op: "nope" }), []);
// the share card: a company agent, and the webhook agent (hosted outside Pond)
assert.equal(shareCardLine("Atlas", false), "Let Atlas see your calendar?");
assert.equal(shareCardLine("Echo", true), "Let Echo see your calendar? Echo is hosted outside Pond; your events will leave this server.");
assert.deepEqual(shareOf({ integration_id: "i", profile_key: "k", agent: "Echo", outside: true, tainted: false }),
  { agent: "Echo", outside: true, tainted: false });
assert.equal(shareOf({ agent: "Wren" })?.tainted, true);
assert.equal(shareOf({ outside: true }), null);

console.log("check-calendar: ok");
