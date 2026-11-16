// Pure helpers for the orchestrator screen's follow-ups (kept apart from the component so they can be checked on their own).

/** How often an open conversation with work still out is refreshed. */
export const PENDING_POLL_MS = 15_000;
/** How often a conversation whose answer is still being written (Send to the orchestrator from Chat) is refreshed. */
export const ANSWER_POLL_MS = 3_000;

/** Tracker states after which nothing more arrives on its own. Null (queued) and "sent" are still waiting. */
const SETTLED = new Set(["replied", "done", "stuck", "failed", "declined"]);

/** Whether a conversation still has work out: an instruction not yet answered or ended, or a card not yet decided. */
export function hasPendingWork(instructions: { tracker_state: string | null }[], cards: { status: string }[]): boolean {
  return instructions.some((i) => !SETTLED.has(i.tracker_state ?? "queued"))
    || cards.some((c) => c.status === "proposed");
}

/** The conversation a failed question still acted in (its cards and instructions are saved there), from a 502. */
export function failedThreadId(status: number | undefined, detail: unknown): string | null {
  if (status !== 502 || typeof detail !== "object" || detail === null || !("thread_id" in detail)) return null;
  const id = (detail as { thread_id: unknown }).thread_id;
  return typeof id === "string" && id ? id : null;
}

/** Whether to keep asking for channels: a 403 (channels not available to this sign-in) switches it off for the
 * session; any other failure is retried on the next refresh. */
export function channelsGate(): { enabled: () => boolean; failed: (status: number | undefined) => void } {
  let off = false;
  return { enabled: () => !off, failed: (status) => { if (status === 403) off = true; } };
}

/** A question on its way to the orchestrator, shown at once as the owner's bubble with "the orchestrator is working…" under it (Release 3.4).
 * `thread` is the conversation it was asked in (null: a new conversation); `view` counts conversation switches, so a
 * question asked in a new conversation never shows in another new one opened meanwhile. */
export interface SendingAsk { id: number; q: string; thread: string | null; view: number; startedAt: number }
type SavedTurn = { question: string; answer?: string | null; error?: string | null };

/** Whether the conversation's last turn is this question, saved by the server and still running: only while the
 * thread reports it is being answered, and never a turn that failed (error set) or was left unanswered by an
 * earlier ask of the same words. */
export function savedAs(p: SendingAsk | null, turns: SavedTurn[], answering: boolean): boolean {
  const last = turns[turns.length - 1];
  return Boolean(answering && p && last && !last.answer && !last.error && last.question.trim() === p.q.trim());
}

/** The questions on their way that show on screen: only in the conversation each was asked in, and not the one the
 * conversation's saved turns already show as running (a refresh while it runs loads the server's unanswered turn). */
export function sendingShown(ps: SendingAsk[], activeThread: string | null, view: number, turns: SavedTurn[],
  answering: boolean): SendingAsk[] {
  const here = ps.filter((p) => (p.thread !== null ? p.thread === activeThread : activeThread === null && p.view === view));
  const saved = [...here].reverse().find((p) => savedAs(p, turns, answering));
  return saved ? here.filter((p) => p !== saved) : here;
}

/** Takes one question off the list once its ask ends (answered or failed); the others stay. */
export const doneSending = (id: number) => (ps: SendingAsk[]) => ps.filter((p) => p.id !== id);

/** The words of a failed question back into the text box, before anything put there meanwhile, never twice. */
export function backToBox(box: string, q: string): string {
  if (!box.trim()) return q;
  // whole words in a row, not a substring: a failed "No" is not "already there" in "Note for Atlas" (review 2 M-3)
  const b = box.trim().split(/\s+/), w = q.trim().split(/\s+/);
  const there = w.length > 0 && b.some((_, i) => w.every((x, j) => b[i + j] === x));
  return there ? box : `${q} ${box}`;
}

/** Spoken words go to the text box, not to the orchestrator, while any ask is on its way or one is held for a retry. It reads the
 * live in-flight count (a ref), never a render's `busy`: a tap and the recogniser in one tick would otherwise send a
 * second ask that the server refuses, and the words would be lost (final review Minor 1). */
export function spokenToBox(inFlight: number, held: unknown): boolean {
  return inFlight > 0 || held != null;
}

/** The counter beside "the orchestrator is working…": whole seconds since it was sent. */
export function elapsedLabel(startedAt: number, now: number): string {
  return `${Math.max(0, Math.floor((now - startedAt) / 1000))} s`;
}
