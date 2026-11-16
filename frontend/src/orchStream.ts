// Release 3.6: an orchestrator turn's live events (AG-UI names) from GET /api/v2/orchestrator/runs/{id}/events. Pure helpers,
// kept apart from the screen so `npm run check` tests them: the text/event-stream parser and the run reducer.
import type { Step, Turn } from "./api.ts";

import { orchName } from "./orchestrator.ts";
/** One event as the server frames it: `data` is the whole event (seq, type and its fields). */
export interface RunEvent {
  seq: number; type: string;
  stepName?: string; step?: Step;
  messageId?: string; delta?: string;
  name?: string; value?: { reason?: string; notice?: string } & Record<string, unknown>;
  result?: { turn: Turn };
  message?: string; code?: string; threadId?: string | null; runId?: string;
}

/** What the parser carries from one chunk to the next: the unfinished line and the frame's data lines so far. */
export interface SseState { line: string; data: string[]; cr: boolean }
export const SSE_START: SseState = { line: "", data: [], cr: false };

/** Feed a decoded chunk of a text/event-stream body. Frames may split anywhere (also between \r and \n); comments
 * (": keepalive") and fields other than `data` are skipped; a frame's data lines join with "\n" and parse as JSON. */
export function parseSse(chunk: string, state: SseState): { events: RunEvent[]; state: SseState } {
  const events: RunEvent[] = [];
  let { line, cr } = state;
  const data = [...state.data];
  const endLine = () => {
    if (line === "") {  // a blank line ends the frame
      if (data.length) {
        try {
          const e = JSON.parse(data.join("\n")) as RunEvent;
          if (e && typeof e === "object" && typeof e.seq === "number" && typeof e.type === "string") events.push(e);
        } catch { /* not an event */ }
      }
      data.length = 0;
    } else if (!line.startsWith(":")) {
      const at = line.indexOf(":");
      const field = at < 0 ? line : line.slice(0, at);
      let value = at < 0 ? "" : line.slice(at + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "data") data.push(value);
    }
    line = "";
  };
  for (const ch of chunk) {
    if (ch === "\n") {
      if (cr) { cr = false; continue; }  // the \n of a \r\n whose \r already ended the line
      endLine();
    } else if (ch === "\r") {
      endLine();
      cr = true;
    } else {
      cr = false;
      line += ch;
    }
  }
  return { events, state: { line, data, cr } };
}

export interface RunErrorInfo { message: string; code: string; threadId: string | null }

/** An orchestrator turn as it runs: the steps done, the one running (its name), the provisional answer text of the current
 * model round, a backup-switch notice, and how it ended (`final` turn or `error`). */
export interface LiveRun {
  turnId: string; threadId: string; steps: Step[]; running: string | null; text: string; notice: string | null;
  lastSeq: number; final: Turn | null; error: RunErrorInfo | null;
}

export const newRun = (turnId: string, threadId: string): LiveRun => ({
  turnId, threadId, steps: [], running: null, text: "", notice: null, lastSeq: 0, final: null, error: null,
});

/** Whether the run has ended (its terminal event arrived). */
export const ended = (r: LiveRun) => r.final !== null || r.error !== null;

/** One event applied. A replayed event (seq <= lastSeq: a reconnect from an earlier point) and anything after the
 * terminal event change nothing. A STEP_STARTED never finished is dropped at the terminal event. */
export function reduce(run: LiveRun, ev: RunEvent): LiveRun {
  if (ev.seq <= run.lastSeq || ended(run)) return run;
  const r: LiveRun = { ...run, lastSeq: ev.seq };
  switch (ev.type) {
    case "STEP_STARTED": return { ...r, running: ev.stepName ?? "" };
    case "STEP_FINISHED": return { ...r, running: null, steps: ev.step ? [...r.steps, ev.step] : r.steps };
    case "TEXT_MESSAGE_START": return { ...r, text: "" };  // a new model round: its text replaces the last round's
    case "TEXT_MESSAGE_CONTENT": return { ...r, text: r.text + (ev.delta ?? "") };
    case "CUSTOM":
      if (ev.name === "text_reset") return { ...r, text: "" };
      if (ev.name === "backup_switch") return { ...r, notice: ev.value?.notice ?? null };
      return r;
    case "RUN_FINISHED": return { ...r, running: null, final: ev.result?.turn ?? null,
      error: ev.result?.turn ? null : { message: `${orchName()} could not answer.`, code: "internal", threadId: null } };
    case "RUN_ERROR": return { ...r, running: null, error: {
      message: ev.message || `${orchName()} could not answer.`, code: ev.code || "internal", threadId: ev.threadId ?? null } };
    default: return r;
  }
}

/** The wait before reconnecting after the stream dropped (`failures` in a row so far): 1, 2, 4, 8, 16 s, then null
 * (stop trying: poll the conversation instead). A stream the server ended cleanly is not a failure. */
export const reconnectDelay = (failures: number): number | null => (failures < 5 ? 1000 * 2 ** failures : null);

/** Where a stopped (or interrupted) run shows: a question asked in an existing conversation reloads it; one that
 * started a new conversation opens it only when the conversation list shows it (the turn acted), otherwise the words
 * go back into the box and no hidden conversation opens. */
export function stoppedShows(threadId: string | null, askedIn: string | null, listed: string[]): "reload" | "open" | "box" {
  if (askedIn) return "reload";
  return threadId && listed.includes(threadId) ? "open" : "box";
}

/** GET /runs/current's answer (a run, or {"run": null}). */
export interface CurrentRun { run?: null; turn_id?: string; thread_id?: string; done?: boolean }

/** On opening the screen (final fix I1): the conversation to open because the owner's orchestrator run is still going there and
 * another one (or none) is on screen, e.g. a question that started a new conversation, still hidden from the list,
 * when the page reloaded. Null when nothing runs, it already ended, or it runs in the conversation on screen. */
export function resumeElsewhere(cur: CurrentRun | null | undefined, viewing: string | null): string | null {
  if (!cur || !cur.turn_id || !cur.thread_id || cur.done) return null;
  return cur.thread_id === viewing ? null : cur.thread_id;
}

/** "Stopped by you." (agent_tools.STOPPED_BY_OWNER): the stored step of a tool call refused after Stop. It is no
 * failure of the orchestrator's (final fix M3): the activity list leaves it out, as the live view never showed it. */
export const STOPPED_BY_OWNER = "Stopped by you.";
export const refusedAfterStop = (s: { ok: boolean; summary: string }): boolean =>
  !s.ok && s.summary === `error: ${STOPPED_BY_OWNER}`;
