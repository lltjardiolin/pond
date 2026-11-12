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
