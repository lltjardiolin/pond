// Release 3.6 Task 5: the owner's thumbs up/down on the orchestrator's answers, with an optional note, for their own review in
// Settings → the orchestrator feedback. Pure helpers, checked by scripts/check-orch-feedback.ts. The orchestrator never reads the ratings.
import type { Turn } from "./api.ts";

export type Rating = -1 | 1;
export interface Feedback { rating: Rating; note: string | null }
export interface FeedbackRow extends Feedback { turn_id: string; thread_id: string | null; question: string; created_at: string }

export const NOTE_CHARS = 500;
export const QUESTION_CHARS = 200;
export const SAVED_MS = 3_000;
export const SAVED_TEXT = "Thanks — saved for review.";
export const NOTE_PLACEHOLDER = "What was good or wrong? (optional)";

/** Only a finished answer can be rated: not a running turn, a failed, stopped or interrupted one, nor the app's own
 * "What the planner reports" turn (the planner's words, not the orchestrator's). The server refuses the rest the same way. */
export function canRate(t: Pick<Turn, "answer" | "error" | "stopped" | "model">, running = false): boolean {
  return !running && !!t.answer && !t.error && !t.stopped && t.model !== "app";
}

/** The rating a tap sends: the pressed thumb again clears it (0), the other thumb switches. */
export const tapped = (current: Rating | null | undefined, thumb: Rating): Rating | 0 => (current === thumb ? 0 : thumb);

/** The note as the server keeps it: trimmed, empty is none, at most NOTE_CHARS. */
export function noteOut(raw: string): string | null {
  const v = raw.trim();
  return v ? v.slice(0, NOTE_CHARS) : null;
}

/** The PUT body: a new thumb keeps the note already saved (the server replaces both), a clear sends none. */
export function feedbackBody(rating: Rating | 0, note: string | null | undefined): { rating: Rating | 0; note?: string } {
  return rating !== 0 && note ? { rating, note } : { rating };
}

/** The Settings list's link to the conversation, or null when the turn has none. */
export const threadLink = (threadId: string | null) => (threadId ? `#orchestrator?thread=${encodeURIComponent(threadId)}` : null);

export const thumb = (r: Rating) => (r === 1 ? "👍" : "👎");
