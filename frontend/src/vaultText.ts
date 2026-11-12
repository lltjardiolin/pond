// Pure helpers for Settings → Memory → Vault (Release 3.2a; kept apart from components so `npm run check` tests them).
// Every time is local time (the instance offset). Titles and labels from the server are shown as plain text by the caller, never as HTML.
import { localDayWord, localTime } from "./localtime.ts";

export type Tone = "ok" | "warn" | "bad" | "idle" | "accent";

export interface GraphResult {
  at?: string | null; ok?: boolean; notes?: number | null; duration_s?: number | null; exit_code?: number | null;
  refused_reason?: string | null; graphify_version?: string | null;
  last_good?: { at: string | null; notes: number | null; duration_s: number | null } | null;
}
export interface GraphStatus {
  graphify: boolean; graphify_version: string | null; last_import: string | null; last_result: GraphResult | null;
  today: { day: string; runs: number; notes: number }; dirty: number;
  limits: { notes_per_run: number; runs_per_day: number; model: string; nightly_hour?: number };
}

const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
/** "Today's", "Yesterday's", "The Wed 11 Nov". */
const possessive = (day: string) => (day === "today" || day === "yesterday" ? `${cap(day)}'s` : `The ${day}`);

/** "Today 03:30", "Yesterday 03:30" or "Wed 11 Nov 03:30" (local). */
export const runWhen = (iso: string, now: number) => `${cap(localDayWord(iso, now))} ${localTime(iso)}`;

/** "41 min", "2 h", "1 h 5 min". */
export function duration(s: number | null | undefined): string {
  const m = Math.max(1, Math.round((s ?? 0) / 60));
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60), r = m % 60;
  return r ? `${h} h ${r} min` : `${h} h`;
}

const TWO_HOURS_S = 7000;  // the job stops Graphify at 7000 s (the unit's two-hour limit)
/** The nightly run's local time, "03:30" (the server's graph_nightly_hour; 3 when an older server leaves it out). */
const nightly = (g: GraphStatus) => {
  const h = g.limits.nightly_hour ?? 3;
  return `${String(Number.isInteger(h) && h >= 0 && h <= 23 ? h : 3).padStart(2, "0")}:30`;
};
const steady = (g: GraphStatus) => `Runs each night at ${nightly(g)}, and sooner after 20 changed notes. Nothing leaves this server.`;

export interface GraphView {
  pill: { label: string; tone: Tone };
  banner?: { text: string; tone: "warn" | "bad" };
  rows: [string, string][];
  meters: boolean;
  full: boolean;  // today's run limit reached: meters in the warn colour
  lastNotes: number;  // notes sent in the last run that ran, against the per-run limit
  foot: string;
}

/** What the Link graph card shows for a graph status (frames 76:9271, 76:10033, 76:10267, 77:9605). */
export function graphView(g: GraphStatus, notes: number, appLinks: number, now: number): GraphView {
  const model = `${g.limits.model} on this server`;
  if (!g.graphify) {
    return { pill: { label: "Not installed", tone: "idle" }, meters: false, full: false, lastNotes: 0,
      rows: [["Links from the app", String(appLinks)], ["Model, once installed", model]],
      foot: "Your administrator installs it by hand. Nothing else changes for you until then." };
  }
  const r = g.last_result;
  const good = r?.last_good?.at ? r.last_good : null;
  const goodText = good?.at ? `${runWhen(good.at, now)} · ${good.notes ?? 0} notes` : "None yet";
  const full = g.today.runs >= g.limits.runs_per_day;
  const lastNotes = r?.exit_code != null && r?.refused_reason == null ? (r.notes ?? 0) : (good?.notes ?? 0);
  if (!r || !r.at) {
    return { pill: { label: "No run yet", tone: "idle" }, meters: true, full: false, lastNotes: 0,
      rows: [["Last run", "Not yet"], ["Model", model]],
      foot: notes ? `The first run is tonight at ${nightly(g)}.` : `The first run is tonight at ${nightly(g)}, once there are notes.` };
  }
  if (r.refused_reason === "daily_run_limit" || (full && r.ok !== false)) {
    const last = good?.at ? `${runWhen(good.at, now)} · ${good.notes ?? 0} notes · ${duration(good.duration_s)}` : "Not yet";
    return { pill: { label: "Limit reached", tone: "warn" }, meters: true, full: true, lastNotes,
      banner: { tone: "warn", text: `Today's ${g.limits.runs_per_day} runs are used. ${g.dirty} changed note${g.dirty === 1 ? "" : "s"} `
        + `wait for the ${nightly(g)} run. Search finds them now through the app's own links.` },
      rows: [["Last run", last], ["Model", model]],
      foot: `The model is shared with other work on this server, so the graph takes at most ${g.limits.runs_per_day} runs `
        + `a day and ${g.limits.notes_per_run} notes a run.` };
  }
  if (r.refused_reason === "no_changes") {
    return { pill: { label: "Up to date", tone: "ok" }, meters: true, full, lastNotes,
      rows: [["Last run", good?.at ? `${runWhen(good.at, now)} · ${good.notes ?? 0} notes · ${duration(good.duration_s)}` : "Not yet"],
        ["Model", model]], foot: steady(g) };
  }
  if (r.ok === false) {
    const when = runWhen(r.at, now);
    const timedOut = (r.duration_s ?? 0) >= TWO_HOURS_S;
    const what = r.refused_reason === "graphify_missing" ? "could not find Graphify on the server"
      : timedOut ? "stopped at its 2-hour limit"
        : r.refused_reason && r.refused_reason !== "other" ? "finished, but its graph could not be read" : "failed";
    return { pill: { label: "Last run failed", tone: "bad" }, meters: true, full, lastNotes,
      banner: { tone: "bad", text: `${possessive(localDayWord(r.at, now))} ${localTime(r.at)} run ${what}. `
        + "Search still works with the app's own links and the last good graph." },
      rows: [["Last run", `${when} · ${timedOut ? "stopped after 2 h" : "failed"}`], ["Last good run", goodText], ["Model", model]],
      foot: `It tries again after 20 more changed notes, or at ${nightly(g)} tomorrow. The error is in the server log.` };
  }
  return { pill: { label: "Last run passed", tone: "ok" }, meters: true, full, lastNotes,
    rows: [["Last run", `${runWhen(r.at, now)} · ${r.notes ?? 0} notes · ${duration(r.duration_s)}`], ["Model", model]],
    foot: steady(g) };
}

export const KIND_LABEL: Record<string, string> = {
  memory: "Memory", document: "Document", playbook: "Playbook", plan: "Morning plan", report: "Evening report",
  agent_report: "Tracker report",
};

/** A refused note's reason line and what to do about it (frame 76:9743). */
export function refusalText(reason: string, kind: string): { label: string; advice: string } {
  const thing = (KIND_LABEL[kind] ?? "record").toLowerCase();
  switch (reason) {
    case "password":
      return { label: "Looks like a password", advice: `Remove the password from the ${thing} and save it. The note comes back on its own.` };
    case "access_key":
      return { label: "Looks like an access key", advice: `Delete the key from the ${thing} and save it. If the key was real, replace it.` };
    case "card_number":
      return { label: "Looks like a card number", advice: `Card numbers never go in the vault. Edit the ${thing} to drop the number.` };
    case "bank_details":
      return { label: "Bank or e-wallet number", advice: `Keep account numbers in Private details. Edit the ${thing} to drop the number.` };
    case "personal_info":
      return { label: "Private detail left in", advice: `Edit the ${thing} to drop the private detail. The note comes back on its own.` };
    default:
      return { label: "Couldn't be checked", advice: `Edit the ${thing} and save it to try again.` };
  }
}

/** "about a minute", "3 minutes", "less than a minute" since a rebuild started. */
export function since(iso: string, now: number): string {
  const m = Math.round((now - new Date(iso).getTime()) / 60_000);
  return m < 1 ? "less than a minute" : m === 1 ? "about a minute" : `${m} minutes`;
}

/** The share used of a daily limit, 0-100. */
export const share = (used: number, limit: number) => (limit > 0 ? Math.min(100, Math.round((used / limit) * 100)) : 0);
