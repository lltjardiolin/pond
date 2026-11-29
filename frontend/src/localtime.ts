// Pure helpers for release 3's times and card bodies (kept apart from components so `npm run check` can test them).
// The wall clock is the server's fixed UTC offset (instance settings, sent with /api/v2/auth/status), so every device
// shows the same times as the server's schedules. A fixed offset is exact for zones without daylight saving time.

let OFFSET_MS = 0;
/** Set the instance's offset from UTC, in minutes (App calls it with the auth status). */
export function setLocalZone(minutes: number): void {
  if (Number.isFinite(minutes) && Math.abs(minutes) <= 14 * 60) OFFSET_MS = minutes * 60_000;
}
/** The instance's offset from UTC, in milliseconds. */
export const localOffsetMs = (): number => OFFSET_MS;
/** The instance's offset as an ISO suffix ("+08:00", "-05:30", "+00:00"). */
export function localOffsetText(): string {
  const off = Math.round(OFFSET_MS / 60_000), sign = off < 0 ? "-" : "+", abs = Math.abs(off);
  return `${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`;
}
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const pad = (n: number) => String(n).padStart(2, "0");

/** The local wall clock of an instant, read with getUTC* methods. */
const wall = (t: number) => new Date(t + OFFSET_MS);
/** The instant of a local wall-clock time. */
const fromWall = (y: number, m: number, d: number, hh: number, mm: number) => Date.UTC(y, m, d, hh, mm) - OFFSET_MS;

/** "09:00" (local, 24-hour, like the server's labels). */
export function localTime(iso: string | number | Date): string {
  const w = wall(new Date(iso).getTime());
  return `${pad(w.getUTCHours())}:${pad(w.getUTCMinutes())}`;
}

/** "12:40 PM" (local). */
export function localClock(iso: string | number | Date): string {
  const w = wall(new Date(iso).getTime());
  const h = w.getUTCHours();
  return `${h % 12 || 12}:${pad(w.getUTCMinutes())} ${h < 12 ? "AM" : "PM"}`;
}

/** "Wed 11 Nov" (local). */
export function localDay(iso: string | number | Date): string {
  const w = wall(new Date(iso).getTime());
  return `${DAYS[w.getUTCDay()]} ${w.getUTCDate()} ${MONTHS[w.getUTCMonth()]}`;
}

/** "Wed 11 Nov" for a calendar date ("2026-11-11") in the instance's zone, read at local noon. */
export function localDate(ymd: string): string {
  return localDay(localNoon(ymd));
}
/** The instant of local noon on a calendar date ("2026-11-11"). */
export function localNoon(ymd: string): number {
  return Date.parse(`${ymd}T12:00:00Z`) - OFFSET_MS;
}

/** "Wed 11 Nov, 09:00" (local). */
export const localLabel = (iso: string | number | Date) => `${localDay(iso)}, ${localTime(iso)}`;

/** Whole local days from `now` to `iso` (0 = same local date, 1 = tomorrow). */
export function localDaysAhead(iso: string | number | Date, now: number): number {
  const a = wall(new Date(iso).getTime()), b = wall(now);
  return Math.round((Date.UTC(a.getUTCFullYear(), a.getUTCMonth(), a.getUTCDate())
    - Date.UTC(b.getUTCFullYear(), b.getUTCMonth(), b.getUTCDate())) / 86400_000);
}

/** "today", "yesterday" or "Wed 11 Nov", by the local calendar. */
export function localDayWord(iso: string | number | Date, now: number): string {
  const d = localDaysAhead(iso, now);
  return d === 0 ? "today" : d === -1 ? "yesterday" : localDay(iso);
}

/** "18:00 today", "Tomorrow 09:00 (Wed 11 Nov)", or "Mon 16 Nov, 09:00": a snooze or due time in words. */
export function untilLabel(iso: string | number | Date, now: number): string {
  const days = localDaysAhead(iso, now);
  if (days === 0) return `${localTime(iso)} today`;
  if (days === 1) return `Tomorrow ${localTime(iso)} (${localDay(iso)})`;
  return localLabel(iso);
}

export type SnoozeSpec = "1h" | "evening" | "tomorrow" | "monday";
export interface SnoozePreset { spec: SnoozeSpec; label: string; when: string; at: number }

/** The server's presets (uacc.reminders.snooze_until), computed the same way so each one shows its real time. */
export function snoozePresets(now: number): SnoozePreset[] {
  const w = wall(now);
  const y = w.getUTCFullYear(), m = w.getUTCMonth(), d = w.getUTCDate();
  const evening = w.getUTCHours() >= 18 ? fromWall(y, m, d + 1, 18, 0) : fromWall(y, m, d, 18, 0);
  const tomorrow = fromWall(y, m, d + 1, 9, 0);
  const ahead = ((1 - w.getUTCDay() + 7) % 7) || 7;  // the first Monday strictly after today
  const monday = fromWall(y, m, d + ahead, 9, 0);
  const hour = now + 3600_000;
  return [
    { spec: "1h", label: "1 hour", when: localClock(hour), at: hour },
    { spec: "evening", label: w.getUTCHours() >= 18 ? "Tomorrow evening" : "This evening",
      when: w.getUTCHours() >= 18 ? `18:00 (${localDay(evening)})` : "18:00", at: evening },
    { spec: "tomorrow", label: "Tomorrow", when: `09:00 (${localDay(tomorrow)})`, at: tomorrow },
    { spec: "monday", label: "Next Monday", when: `${localDay(monday)}, 09:00`, at: monday },
  ];
}

/** A datetime-local value ("2026-11-12T14:30") read as local time -> ISO with the instance offset; null if invalid. */
export function localInputToIso(value: string): string | null {
  const r = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(value);
  if (!r) return null;
  return `${r[1]}-${r[2]}-${r[3]}T${r[4]}:${r[5]}:00${localOffsetText()}`;
}

/** An instant as a datetime-local value in local time (for the picker's min/max/default). */
export function localInput(t: number): string {
  const w = wall(t);
  return `${w.getUTCFullYear()}-${pad(w.getUTCMonth() + 1)}-${pad(w.getUTCDate())}T${pad(w.getUTCHours())}:${pad(w.getUTCMinutes())}`;
}

/** Compact age from seconds: "4m", "3h", "2d". */
export function ageOf(seconds: number): string {
  const s = Math.max(0, seconds);
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m`;
  if (s < 86400) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}

/** "2 days", "5h", "40m": an age as the catch-up block words it (whole days spelled out). */
export function ageWords(seconds: number): string {
  if (seconds >= 2 * 86400) return `${Math.floor(seconds / 86400)} days`;
  return ageOf(seconds);
}

export type DiffLine = { op: "same" | "add" | "del"; text: string };

/** A line diff (longest common subsequence) of a playbook's previous and new text, for the approval card. */
export function lineDiff(before: string, after: string): DiffLine[] {
  const a = before.split("\n"), b = after.split("\n");
  const n = a.length, m = b.length;
  const lcs: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) {
    lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
  }
  const out: DiffLine[] = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) { out.push({ op: "same", text: a[i] }); i++; j++; }
    else if (lcs[i + 1][j] >= lcs[i][j + 1]) out.push({ op: "del", text: a[i++] });
    else out.push({ op: "add", text: b[j++] });
  }
  while (i < n) out.push({ op: "del", text: a[i++] });
  while (j < m) out.push({ op: "add", text: b[j++] });
  return out;
}

/** The unattended runs' questions start with these (uacc.daily_runs MORNING_HEAD / EVENING_HEAD): the app wrote
 * them, not the owner, so the conversation shows the run instead of a bubble from the owner. */
export const MORNING_HEAD = "This is the unattended 07:00 morning plan run";
export const EVENING_HEAD = "This is the unattended 18:00 evening report run";
export const WEEKLY_HEAD = "This is the unattended Friday 17:00 weekly review run";  // uacc.weekly.REVIEW_HEAD
export const automationOf = (question: string): "morning_plan" | "evening_report" | "weekly_review" | null =>
  question.startsWith(MORNING_HEAD) ? "morning_plan" : question.startsWith(EVENING_HEAD) ? "evening_report"
    : question.startsWith(WEEKLY_HEAD) ? "weekly_review" : null;
