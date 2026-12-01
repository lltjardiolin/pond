// The Calendar screen's words, dates and layout (Release 3.8 Task 7), kept apart from components so `npm run check`
// can test them (scripts/check-calendar.ts). Every date and time is local (the instance's fixed
// UTC offset, localtime.ts).
// Event text (title, location, description, guests) is written by whoever sent the invitation: the screen shows it as
// text only, never HTML.
import { localOffsetMs, localOffsetText } from "./localtime.ts";
import { DRIVE_DENIED } from "./studioText.ts";

/** One event as GET /api/v2/calendar/events answers it. All-day events carry dates; `end_date` is Google's exclusive
 * end (the day after the last day). */
export interface CalEvent {
  id: string | null;
  title: string;
  start: string;
  end: string;
  all_day: boolean;
  start_date: string | null;
  end_date: string | null;
  location: string | null;
  description: string | null;
  attendees: { email: string; response: string | null }[];
  organizer_email: string | null;
  html_link: string | null;
}
export type CalStatus = "ok" | "partial" | "error" | "reconnect" | "not_connected";
export type CalView = "month" | "week" | "agenda";

const DAY_MS = 86400_000;
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
  "November", "December"];
export const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const pad = (n: number) => String(n).padStart(2, "0");

/** The hour grid of the Week view: 07:00 to 21:00. */
export const HOUR_FROM = 7;
export const HOUR_TO = 21;
/** The agenda: today and the next 14 days (the API's default range). */
export const AGENDA_DAYS = 15;

/** A "YYYY-MM-DD" as the UTC midnight of that date (date arithmetic only, never shown as an instant). */
const dayMs = (day: string) => Date.UTC(Number(day.slice(0, 4)), Number(day.slice(5, 7)) - 1, Number(day.slice(8, 10)));
const isoOf = (ms: number) => { const d = new Date(ms); return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`; };
export const addDaysIso = (day: string, n: number) => isoOf(dayMs(day) + n * DAY_MS);
const weekday = (day: string) => new Date(dayMs(day)).getUTCDay();

/** The local date ("YYYY-MM-DD") of an instant. */
export function localIsoDate(iso: string | number | Date): string {
  return isoOf(new Date(iso).getTime() + localOffsetMs());
}
/** "15:00": the local time of an instant. */
export function hhmm(iso: string | number | Date): string {
  const w = new Date(new Date(iso).getTime() + localOffsetMs());
  return `${pad(w.getUTCHours())}:${pad(w.getUTCMinutes())}`;
}
/** Minutes since local midnight of `day` (may be negative or past 1440). */
const minutesInto = (iso: string, day: string) => (new Date(iso).getTime() + localOffsetMs() - dayMs(day)) / 60000;

/** "Wed 19 Nov". */
export const shortDay = (day: string) => `${DAYS[weekday(day)]} ${Number(day.slice(8, 10))} ${MONTHS[Number(day.slice(5, 7)) - 1]}`;
/** "Today", "Tomorrow", else "Wed 19 Nov". */
export function dayLabel(dateIso: string, todayIso: string): string {
  if (dateIso === todayIso) return "Today";
  if (dateIso === addDaysIso(todayIso, 1)) return "Tomorrow";
  return shortDay(dateIso);
}

/** "15:00–15:30" (en dash), local; across midnight "23:00–00:30". */
export const timeRange = (startIso: string, endIso: string) => `${hhmm(startIso)}–${hhmm(endIso)}`;

/** The title as shown: an event without one says so. */
export const titleOf = (ev: CalEvent) => ev.title.trim() || "(no title)";

/** The local dates an event covers. All-day: start_date up to the day before Google's exclusive end. Timed: the
 * start's date to the date of the last minute (an event ending at 00:00 does not reach the next day). At most 42. */
export function eventDays(ev: CalEvent): string[] {
  let first: string, last: string;
  if (ev.all_day && ev.start_date) {
    first = ev.start_date;
    last = ev.end_date && ev.end_date > ev.start_date ? addDaysIso(ev.end_date, -1) : ev.start_date;
  } else {
    first = localIsoDate(ev.start);
    const endMs = new Date(ev.end).getTime();
    last = endMs > new Date(ev.start).getTime() ? localIsoDate(endMs - 1) : first;
  }
  const out: string[] = [];
  for (let d = first; d <= last && out.length < 42; d = addDaysIso(d, 1)) out.push(d);
  return out;
}
/** The last day an all-day event covers (the exclusive end minus one day). */
export const lastDay = (ev: CalEvent) => { const d = eventDays(ev); return d[d.length - 1]; };

/** All-day first, then by start, then by title. */
const byStart = (a: CalEvent, b: CalEvent) =>
  Number(b.all_day) - Number(a.all_day) || new Date(a.start).getTime() - new Date(b.start).getTime()
  || titleOf(a).localeCompare(titleOf(b));

/** The events covering one local day, all-day first. */
export const eventsOn = (events: CalEvent[], day: string) => events.filter((e) => eventDays(e).includes(day)).sort(byStart);

/** The agenda: today (or `from`) and the next `days` days that have events, each labelled against today; all-day
 * first, then start. An event over several days is listed on each. */
export function groupAgenda(events: CalEvent[], todayIso: string, days = 14, from = todayIso): { day: string; label: string; events: CalEvent[] }[] {
  const out: { day: string; label: string; events: CalEvent[] }[] = [];
  for (let i = 0; i <= days; i++) {
    const day = addDaysIso(from, i);
    const on = eventsOn(events, day);
    if (on.length) out.push({ day, label: dayLabel(day, todayIso), events: on });
  }
  return out;
}

/** "Today · 15:00–15:30", "Fri 20 Nov – Sun 22 Nov · All day", "Mon 16 Nov 09:00 – Wed 18 Nov 17:00". */
export function whenLine(ev: CalEvent, todayIso: string): string {
  const days = eventDays(ev);
  const first = days[0], last = days[days.length - 1];
  if (ev.all_day) return `${first === last ? dayLabel(first, todayIso) : `${shortDay(first)} – ${shortDay(last)}`} · All day`;
  if (days.length > 2) return `${shortDay(first)} ${hhmm(ev.start)} – ${shortDay(last)} ${hhmm(ev.end)}`;
  return `${dayLabel(first, todayIso)} · ${timeRange(ev.start, ev.end)}`;
}

/** "+30 min" for the Add form's end: "09:45" -> "10:15", "23:45" -> "00:15". */
export function defaultEnd(startHHMM: string): string {
  const r = /^(\d{1,2}):(\d{2})$/.exec(startHHMM);
  if (!r) return "";
  const m = (Number(r[1]) * 60 + Number(r[2]) + 30) % 1440;
  return `${pad(Math.floor(m / 60))}:${pad(m % 60)}`;
}

/** The line under "Email the invitation to guests". */
export const inviteLine = (guests: string[]) => `Google will email the invitation to: ${guests.join(", ")}`;

/** "3 guests", "1 guest", "" for none. */
export const attendeeCount = (n: number) => (n <= 0 ? "" : `${n} guest${n === 1 ? "" : "s"}`);

/** A guest's answer in words. */
export function responseWord(r: string | null): string {
  return r === "accepted" ? "Going" : r === "declined" ? "Not going" : r === "tentative" ? "Maybe" : "No answer yet";
}

/** The plain words for an events answer's status ("" when all is well). */
export function statusText(status: string): string {
  switch (status) {
    case "ok": return "";
    case "partial": return "Some calendars didn't answer.";
    case "error": return "Google didn't answer; showing what Pond had.";
    case "reconnect": return "Google access ended. Connect again";
    case "not_connected": return "Google Calendar is not connected.";
    default: return "Pond couldn't read the calendar. Try again.";
  }
}

/** Google's redirect back ends at #calendar?calendar_error=<code>: the code in words (unknown codes generic). */
export function connectErrorText(code: string): string {
  switch (code) {
    case "denied": return "Google Calendar was not connected: the Google page was cancelled.";
    case "state": return "This Connect link is no longer valid; tap Connect again.";
    case "scope": return "Google Calendar was not connected: Pond needs both calendar permissions. Tap Connect and tick both.";
    // Release 3.10 Task 11: the calendar was granted and only Drive was refused (the server's own code for it)
    case "drive_scope": return DRIVE_DENIED;
    case "unavailable": return "Google did not answer; try Connect again in a minute.";
    default: return "Google Calendar was not connected. Try Connect again.";
  }
}

// --- the Add form -------------------------------------------------------------------------------------------------

export interface EventForm {
  title: string; date: string; start: string; end: string; allDay: boolean; location: string; notes: string;
  /** emails, separated by commas, spaces, semicolons or new lines */
  guests: string; emailGuests: boolean;
}
const EMAIL = /^[^\s@,;<>"]+@[^\s@,;<>"]+\.[^\s@,;<>"]+$/;

/** The guests box as a list: lower case, no repeats. */
export function splitGuests(text: string): string[] {
  const out: string[] = [];
  for (const raw of text.split(/[\s,;]+/)) {
    const g = raw.trim().toLowerCase();
    if (g && !out.includes(g)) out.push(g);
  }
  return out;
}

/** What is wrong with the form, in words; null when it can be sent. (The server checks again.) */
export function formProblem(f: EventForm): string | null {
  if (!f.title.trim()) return "Give the event a title.";
  if (!/^\d{4}-\d{2}-\d{2}$/.test(f.date)) return "Pick a date.";
  if (!f.allDay) {
    if (!/^\d{2}:\d{2}$/.test(f.start)) return "Pick a start time.";
    if (!/^\d{2}:\d{2}$/.test(f.end)) return "Pick an end time.";
    if (f.end === f.start) return "The event must end after it starts.";
  }
  const bad = splitGuests(f.guests).find((g) => !EMAIL.test(g));
  if (bad) return `"${bad.slice(0, 80)}" is not an email address.`;
  return null;
}

/** POST /api/v2/calendar/events's body. Times are local; an end before the start is the next day (23:00–00:30).
 * All-day: one day, Google's exclusive end. Guests are emailed only when asked and there are guests. */
export function eventBody(f: EventForm, requestId: string) {
  const guests = splitGuests(f.guests);
  const start = f.allDay ? f.date : `${f.date}T${f.start}:00${localOffsetText()}`;
  const end = f.allDay ? addDaysIso(f.date, 1) : `${f.end <= f.start ? addDaysIso(f.date, 1) : f.date}T${f.end}:00${localOffsetText()}`;
  return { title: f.title.trim(), start, end, all_day: f.allDay, location: f.location.trim(), notes: f.notes.trim(), guests,
    email_guests: f.emailGuests && guests.length > 0, request_id: requestId };
}

// --- Month and Week ----------------------------------------------------------------------------------------------

/** The six-week month grid, Monday first: the month of `monthIso` ("YYYY-MM" or any day of it). */
export function monthGrid(monthIso: string, todayIso: string): { day: string; inMonth: boolean; isToday: boolean }[] {
  const month = monthIso.slice(0, 7);
  const first = `${month}-01`;
  const start = addDaysIso(first, -((weekday(first) + 6) % 7));
  return Array.from({ length: 42 }, (_, i) => {
    const day = addDaysIso(start, i);
    return { day, inMonth: day.slice(0, 7) === month, isToday: day === todayIso };
  });
}

/** Monday to Sunday of the week holding `anyDayIso`. */
export function weekDays(anyDayIso: string): string[] {
  const mon = addDaysIso(anyDayIso, -((weekday(anyDayIso) + 6) % 7));
  return Array.from({ length: 7 }, (_, i) => addDaysIso(mon, i));
}

/** The range a view reads: the month's six weeks (42 days), the week, or 15 days from the anchor. */
export function rangeFor(view: CalView, anchor: string): { from: string; days: number } {
  if (view === "month") return { from: monthGrid(anchor, "")[0].day, days: 42 };
  if (view === "week") return { from: weekDays(anchor)[0], days: 7 };
  return { from: anchor, days: AGENDA_DAYS };
}

/** ‹ and ›: the first of the next or previous month, a week, or the next 15 days. */
export function shiftAnchor(view: CalView, anchor: string, dir: 1 | -1): string {
  if (view === "month") {
    const y = Number(anchor.slice(0, 4)), m = Number(anchor.slice(5, 7)) - 1 + dir;
    return isoOf(Date.UTC(y, m, 1));
  }
  return addDaysIso(anchor, dir * (view === "week" ? 7 : AGENDA_DAYS));
}

/** The header between ‹ and ›: "November 2026", "16–22 Nov 2026", "Tue 17 Nov – Tue 1 Dec". */
export function periodTitle(view: CalView, anchor: string): string {
  if (view === "month") return `${MONTH_NAMES[Number(anchor.slice(5, 7)) - 1]} ${anchor.slice(0, 4)}`;
  if (view === "agenda") return `${shortDay(anchor)} – ${shortDay(addDaysIso(anchor, AGENDA_DAYS - 1))}`;
  const [a, b] = [weekDays(anchor)[0], weekDays(anchor)[6]];
  const d = (x: string) => Number(x.slice(8, 10)), mo = (x: string) => MONTHS[Number(x.slice(5, 7)) - 1];
  if (a.slice(0, 4) !== b.slice(0, 4)) return `${d(a)} ${mo(a)} ${a.slice(0, 4)} – ${d(b)} ${mo(b)} ${b.slice(0, 4)}`;
  if (a.slice(5, 7) !== b.slice(5, 7)) return `${d(a)} ${mo(a)} – ${d(b)} ${mo(b)} ${b.slice(0, 4)}`;
  return `${d(a)}–${d(b)} ${mo(b)} ${b.slice(0, 4)}`;
}

/** A chip's parts on `dayIso`: a timed event's start time on its first day; on a later day the cue "↳", and on its
 * last day "until 00:30". All-day events are the title alone (their bars carry on visibly). */
export function chipParts(ev: CalEvent, dayIso?: string): { cue: string; time: string; title: string } {
  const title = titleOf(ev);
  if (ev.all_day) return { cue: "", time: "", title };
  const days = eventDays(ev);
  if (!dayIso || dayIso <= days[0]) return { cue: "", time: hhmm(ev.start), title };
  return { cue: "↳", time: dayIso === days[days.length - 1] ? `until ${hhmm(ev.end)}` : "", title };
}
/** A chip as one line: "15:00 Title", "↳ until 00:30 Title", "↳ Title", or the title of an all-day event. */
export const chipText = (ev: CalEvent, dayIso?: string) => {
  const p = chipParts(ev, dayIso);
  return [p.cue, p.time, p.title].filter(Boolean).join(" ");
};

/** A month cell's chips: the first `max` of the day (all-day first) and how many more. */
export function chipsFor(events: CalEvent[], dayIso: string, max = 3): { shown: CalEvent[]; more: number } {
  const on = eventsOn(events, dayIso);
  return { shown: on.slice(0, max), more: Math.max(0, on.length - max) };
}

const MIN_HEIGHT = 20;  // minutes: a 10-minute event still has room for its title

/** One day's timed events for the Week grid: those ending by `fromMin` (Before row), those starting at or after `toMin`
 * (After row), and the rest laid out on the grid. Rows are chosen on the real times; the minimum drawn height and the
 * overlap columns apply to the grid events only. */
export function splitDay(events: CalEvent[], dayIso: string, fromMin = HOUR_FROM * 60, toMin = HOUR_TO * 60) {
  const timed = events.filter((e) => !e.all_day);
  const span = (e: CalEvent) => {
    const top = Math.max(0, Math.min(1440, minutesInto(e.start, dayIso)));
    return { top, end: Math.max(top, Math.min(1440, minutesInto(e.end, dayIso))) };
  };
  const before = timed.filter((e) => span(e).end <= fromMin);
  const after = timed.filter((e) => span(e).top >= toMin && span(e).end > fromMin);
  const grid = timed.filter((e) => !before.includes(e) && !after.includes(e));
  return { before, after, grid: layoutDay(grid, dayIso) };
}

/** The hour grid of one day: each timed event's top and height in minutes from local midnight (clipped to the day),
 * and its column among the events it overlaps (`col` of `cols`). All-day events are left out. */
export function layoutDay(events: CalEvent[], dayIso?: string): { event: CalEvent; top: number; height: number; col: number; cols: number }[] {
  const timed = events.filter((e) => !e.all_day);
  if (!timed.length) return [];
  const day = dayIso ?? localIsoDate(timed[0].start);
  const items = timed.map((event) => {
    const top = Math.max(0, Math.min(1440, minutesInto(event.start, day)));
    const end = Math.max(top, Math.min(1440, minutesInto(event.end, day)));
    return { event, top, height: Math.max(MIN_HEIGHT, end - top), col: 0, cols: 1 };
  }).sort((a, b) => a.top - b.top || b.height - a.height);
  let cluster: typeof items = [], ends: number[] = [], clusterEnd = -1;
  const close = () => { for (const it of cluster) it.cols = ends.length; cluster = []; ends = []; };
  for (const it of items) {
    if (it.top >= clusterEnd) { close(); clusterEnd = -1; }
    let col = ends.findIndex((e) => e <= it.top);
    if (col < 0) { col = ends.length; ends.push(0); }
    ends[col] = it.top + it.height;
    it.col = col;
    cluster.push(it);
    clusterEnd = Math.max(clusterEnd, it.top + it.height);
  }
  close();
  return items;
}

/** The Overview's line: "Next: 15:00 Call with Ana", "Next: Tomorrow 09:00 Demo", "Now: 14:00 Standup"; null when no
 * timed event is still to come. */
export function nextLine(events: CalEvent[], now: number, todayIso: string): string | null {
  const next = events.filter((e) => !e.all_day && new Date(e.end).getTime() > now)
    .sort((a, b) => new Date(a.start).getTime() - new Date(b.start).getTime())[0];
  if (!next) return null;
  const started = new Date(next.start).getTime() <= now;
  const day = localIsoDate(next.start);
  const when = day === todayIso || started ? hhmm(next.start) : `${dayLabel(day, todayIso)} ${hhmm(next.start)}`;
  return `${started ? "Now" : "Next"}: ${when} ${titleOf(next)}`;
}

// --- Settings → Google (the Calendar part) ------------------------------------------------------------------------

const UUID_ANY = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;

/** A calendar's name as shown: never an id. A name that is Google's opaque id (…@group.calendar.google.com) or holds a
 * uuid becomes "Calendar 2" (or "Your main calendar"). */
export function calendarName(cal: { id: string; name: string; primary: boolean }, index: number): string {
  const name = (cal.name ?? "").trim();
  const opaque = !name || UUID_ANY.test(name) || /@(group|import|resource)\.calendar\.google\.com$/i.test(name)
    || (name === cal.id && !cal.primary);
  if (!opaque) return name;
  return cal.primary ? "Your main calendar" : `Calendar ${index + 1}`;
}

/** An event's Google link: https on www.google.com/calendar… or calendar.google.com only (anything else is not
 * offered). */
export const safeLink = (url: string | null | undefined): string | null =>
  typeof url === "string" && /^https:\/\/(www\.google\.com\/calendar(\/|\?)|calendar\.google\.com\/)[^\s]*$/i.test(url) ? url : null;

// --- the calendar cards in Chat, the orchestrator and Decisions (Release 3.8 Task 8) ---------------------------------
// A card's payload is written by the orchestrator, and its title, location
// and notes may come from an outsider's invitation: every string here is shown as React text, never HTML.

/** The fields an event card writes. Timed: local ISO date-times; all-day: "YYYY-MM-DD" with Google's exclusive end. */
export interface CardFields {
  title?: string; start?: string; end?: string | null; all_day?: boolean; location?: string; notes?: string;
}
export interface CalAddCard {
  op: "add"; title: string; start: string; end: string | null; all_day: boolean; location: string; notes: string;
  guests: string[]; email_guests: boolean; seen_by_guests: boolean; tainted: boolean;
}
export interface CalChangeCard {
  op: "change"; before: CardFields; after: CardFields; seen_by_guests: boolean; tainted: boolean;
}
export type CalCard = CalAddCard | CalChangeCard;

const sOr = (v: unknown, d = ""): string => (typeof v === "string" ? v : d);
const fieldsOf = (v: unknown): CardFields | null => {
  if (typeof v !== "object" || v === null || Array.isArray(v)) return null;
  const x = v as Record<string, unknown>;
  const out: CardFields = {};
  for (const k of ["title", "start", "location", "notes"] as const) if (typeof x[k] === "string") out[k] = x[k] as string;
  if (typeof x.end === "string" || x.end === null) out.end = x.end as string | null;
  if (typeof x.all_day === "boolean") out.all_day = x.all_day;
  return out;
};

/** A `calendar_event` card's payload, or null when it is not the expected shape (it then cannot be approved). A card
 * counts as tainted when `tainted` is true or missing (the server's rule); a change's missing `seen_by_guests` counts
 * as true. */
export function calendarCardOf(payload: unknown): CalCard | null {
  if (typeof payload !== "object" || payload === null) return null;
  const x = payload as Record<string, unknown>;
  const tainted = x.tainted !== false;
  if (x.op === "add") {
    if (typeof x.title !== "string" || typeof x.start !== "string") return null;
    const guests = Array.isArray(x.guests) ? x.guests.filter((g): g is string => typeof g === "string") : [];
    return { op: "add", title: x.title, start: x.start, end: typeof x.end === "string" ? x.end : null, all_day: x.all_day === true,
      location: sOr(x.location), notes: sOr(x.notes), guests, email_guests: x.email_guests === true && guests.length > 0,
      seen_by_guests: x.seen_by_guests === true || guests.length > 0, tainted };
  }
  if (x.op === "change") {
    const before = fieldsOf(x.before), after = fieldsOf(x.after);
    if (!before || !after) return null;
    return { op: "change", before, after, seen_by_guests: x.seen_by_guests !== false, tainted };
  }
  return null;
}

/** A card's day and time, local: "Wed 18 Nov, 12:00–13:00", "Thu 19 Nov 22:00 – Fri 20 Nov 01:00",
 * "Fri 20 Nov, all day", "Thu 19 Nov – Sat 21 Nov, all day". An all-day `end` is exclusive (the day after the last). */
export function cardWhen(start: string, end: string | null | undefined, allDay: boolean): string {
  if (allDay) {
    const first = start.slice(0, 10);
    const last = end && end.slice(0, 10) > first ? addDaysIso(end.slice(0, 10), -1) : first;
    return first === last ? `${shortDay(first)}, all day` : `${shortDay(first)} – ${shortDay(last)}, all day`;
  }
  const d1 = localIsoDate(start);
  if (!end || Number.isNaN(new Date(end).getTime())) return `${shortDay(d1)}, ${hhmm(start)}`;
  const endMs = new Date(end).getTime();
  const d2 = endMs > new Date(start).getTime() ? localIsoDate(endMs - 1) : d1;
  return d1 === d2 ? `${shortDay(d1)}, ${timeRange(start, end)}` : `${shortDay(d1)} ${hhmm(start)} – ${shortDay(localIsoDate(end))} ${hhmm(end)}`;
}

export const cardTitle = (t: string | undefined) => (t ?? "").trim() || "(no title)";
const whenOf = (f: CardFields) => (f.start ? cardWhen(f.start, f.end, f.all_day === true) : "(no time)");
const valueOr = (v: string | undefined, empty: string) => (v && v.trim() ? v : empty);

/** One changed field of a change card: what it is now and what it becomes. `beforeEmpty` / `afterEmpty`: that side
 * is a placeholder ("(none)", "(removed)", "(no title)", "(no time)"), not a value, so the card styles it apart from a
 * payload value that happens to read the same (final fix, Task 8 m3). */
export interface ChangeRow {
  label: "Title" | "When" | "Where" | "Notes"; before: string; after: string; beforeEmpty: boolean; afterEmpty: boolean;
}
const isBlank = (v: string | undefined) => !(v && v.trim());
export function changeRows(c: CalChangeCard): ChangeRow[] {
  const rows: ChangeRow[] = [];
  const { before: b, after: a } = c;
  if ("title" in a) {
    rows.push({ label: "Title", before: cardTitle(b.title), after: cardTitle(a.title), beforeEmpty: isBlank(b.title),
      afterEmpty: isBlank(a.title) });
  }
  if ("start" in a || "end" in a || "all_day" in a) {
    const start = a.start ?? b.start;
    rows.push({ label: "When", before: whenOf(b), after: whenOf({ start, end: a.end ?? b.end, all_day: a.all_day ?? b.all_day }),
      beforeEmpty: !b.start, afterEmpty: !start });
  }
  if ("location" in a) {
    rows.push({ label: "Where", before: valueOr(b.location, "(none)"), after: valueOr(a.location, "(removed)"),
      beforeEmpty: isBlank(b.location), afterEmpty: isBlank(a.location) });
  }
  if ("notes" in a) {
    rows.push({ label: "Notes", before: valueOr(b.notes, "(none)"), after: valueOr(a.notes, "(removed)"),
      beforeEmpty: isBlank(b.notes), afterEmpty: isBlank(a.notes) });
  }
  return rows;
}

/** The line under an add card's guests when Google emails nobody. */
export const NO_EMAIL_LINE = "Google emails nobody: the guests are only added to the event.";

/** What an event card will write, line by line. Add: the title, the local day and time, where, notes, guests, then
 * the invitation line ("Google will email the invitation to: …") or that nobody is emailed. Change: "Label: before →
 * after" for each changed field. A payload that is not a calendar card gives no lines. */
export function eventCardLines(payload: unknown): string[] {
  const c = calendarCardOf(payload);
  if (!c) return [];
  if (c.op === "change") return changeRows(c).map((r) => `${r.label}: ${r.before} → ${r.after}`);
  const lines = [cardTitle(c.title), cardWhen(c.start, c.end, c.all_day)];
  if (c.location.trim()) lines.push(`Where: ${c.location}`);
  if (c.notes.trim()) lines.push(`Notes: ${c.notes}`);
  if (c.guests.length) lines.push(`Guests: ${c.guests.join(", ")}`, c.email_guests ? inviteLine(c.guests) : NO_EMAIL_LINE);
  return lines;
}

/** The line a card shows when people other than the owner will see the write in their own calendars. */
export const guestsSeeLine = (op: "add" | "change") =>
  op === "add" ? "Guests will see this in their calendars." : "Guests will see this change in their calendars.";

/** A `calendar_share` card's payload (the agent is named in the payload only), or null. Tainted when true or missing. */
export function shareOf(payload: unknown): { agent: string; outside: boolean; tainted: boolean } | null {
  if (typeof payload !== "object" || payload === null) return null;
  const x = payload as Record<string, unknown>;
  if (typeof x.agent !== "string" || !x.agent.trim()) return null;
  return { agent: x.agent, outside: x.outside === true, tainted: x.tainted !== false };
}

/** The warning for an agent hosted outside Pond (the server's own words). */
export const outsideLine = (agent: string) => `${agent} is hosted outside Pond; your events will leave this server.`;
/** "Let Atlas see your calendar?"; an agent hosted outside Pond adds the warning. */
export const shareCardLine = (agent: string, outside: boolean) =>
  `Let ${agent} see your calendar?${outside ? ` ${outsideLine(agent)}` : ""}`;

/** A Decisions row for a calendar card: eyebrow, title, one line. */
export function calendarSummary(kind: string, payload: unknown, fallback: string): { eyebrow: string; title: string; sub: string } {
  if (kind === "calendar_share") {
    const s = shareOf(payload);
    return { eyebrow: "Calendar · share", title: s ? shareCardLine(s.agent, false) : fallback,
      sub: s ? (s.outside ? "Hosted outside Pond: your events would leave this server" : `${s.agent} could read your events, not change them`) : "" };
  }
  const c = calendarCardOf(payload);
  if (!c) return { eyebrow: "Calendar", title: fallback, sub: "" };
  if (c.op === "add") {
    const g = c.guests.length;
    return { eyebrow: "Calendar · add", title: cardTitle(c.title),
      sub: [cardWhen(c.start, c.end, c.all_day), g ? `${g} guest${g === 1 ? "" : "s"}${c.email_guests ? ", emailed" : ""}` : ""].filter(Boolean).join(" · ") };
  }
  const rows = changeRows(c);
  return { eyebrow: "Calendar · change", title: cardTitle(c.before.title),
    sub: rows.length ? `Changes ${rows.map((r) => r.label.toLowerCase()).join(", ")}` : "No changes" };
}
