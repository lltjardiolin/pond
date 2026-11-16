// Test connection on a webhook agent's board card (Release 3.3 Task 11, Figma 99:11377 / 99:11683): the five round
// dots, the count, the status line and the button, from the board's `webhook.continuity` alone. Pure helpers (no
// React), checked by scripts/check-webhook.ts. The bot's reply text is never read here: only round numbers, the
// test's state and the server's own failure reason.
import type { BoardWebhook } from "./api";
import { dayTime } from "./board.ts";

export const ROUNDS = 5;
/** A round's reply must come within 10 minutes (hook_routes.ROUND_WINDOW). */
export const ROUND_MINUTES = 10;

export type RoundDot = "pass" | "fail" | "waiting" | "empty";
export type TestTone = "idle" | "accent" | "ok" | "bad";

export interface TestView {
  dots: RoundDot[];
  count: string; countTone: TestTone;
  status: string; statusTone: "text" | "muted" | "bad";
  button: string; buttonKind: "primary" | "secondary"; disabled: boolean;
  /** The block's border: the latest result. */
  frame: "plain" | "ok" | "bad";
}

/** When the round out now times out (ms), or null: the server's own deadline (it counts from delivery, else from
 * when the round was queued), else 10 minutes from `last_at` (an older server). */
function deadlineOf(c: BoardWebhook["continuity"]): number | null {
  if (c.deadline) return new Date(c.deadline).getTime();
  return c.last_at ? new Date(c.last_at).getTime() + ROUND_MINUTES * 60_000 : null;
}

const sentence = (s: string) => s.replace(/^./, (x) => x.toUpperCase()).replace(/([^.])$/, "$1.");

/** What the Connection test block shows. `now` is ms; `sending` is whether Can send is open (send_verified). */
export function testView(w: BoardWebhook, name: string, now: number, sending: boolean): TestView {
  const c = w.continuity;
  const passes = Math.max(0, Math.min(ROUNDS, c.rounds));
  const dots: RoundDot[] = Array.from({ length: ROUNDS }, (_, k) => (k < passes ? "pass" : "empty"));
  const round = c.round ?? passes + 1;
  const plain = { buttonKind: "primary" as const, disabled: false, frame: "plain" as const };

  if (w.refused) {
    return { ...plain, dots: dots.map(() => "empty"), count: `0 of ${ROUNDS}`, countTone: "idle",
      status: "Testing is off until the address is allowed.", statusTone: "muted", button: "Test connection",
      disabled: true };
  }
  if (c.state === "running") {
    const end = deadlineOf(c);
    const mins = end !== null ? Math.max(0, Math.min(ROUND_MINUTES, Math.floor((now - (end - ROUND_MINUTES * 60_000)) / 60_000))) : 0;
    if (end !== null && now >= end) {
      // No sweeper (Task 10 M3): the next start fails it. Say so and let the owner start over.
      dots[round - 1] = "fail";
      return { ...plain, dots, count: `${passes} of ${ROUNDS} passed`, countTone: "bad", frame: "bad",
        status: `No reply to round ${round} within ${ROUND_MINUTES} minutes. Start again; five passes in a row are needed.`,
        statusTone: "bad", button: "Test connection again" };
    }
    dots[round - 1] = "waiting";
    return { dots, count: `${passes} of ${ROUNDS} passed`, countTone: "accent", frame: "plain",
      status: `Round ${round} of ${ROUNDS} · waiting for ${name}’s reply · ${mins} of ${ROUND_MINUTES} minutes`,
      statusTone: "text", button: `Testing · round ${round} of ${ROUNDS}`, buttonKind: "secondary", disabled: true };
  }
  if (c.state === "failed") {
    dots[round - 1] = "fail";
    const why = c.failure ? `: ${c.failure.replace(/\.$/, "")}` : "";
    return { ...plain, dots, count: `${passes} of ${ROUNDS} passed`, countTone: "bad", frame: "bad",
      status: `Round ${round} failed${why}. Start again; five passes in a row are needed.`, statusTone: "bad",
      button: "Test connection again" };
  }
  if (c.state === "passed" || c.passed) {
    const after = sending ? "" : " Sending stays off until it is turned on in config.";
    if (c.config_changed) {
      return { ...plain, dots: dots.map(() => "empty"), count: `0 of ${ROUNDS}`, countTone: "idle",
        status: `Passed ${dayTime(c.passed_at, now)}, but the webhook config has changed since. Test again.`,
        statusTone: "text", button: "Test connection again" };
    }
    return { dots: dots.map(() => "pass"), count: `${ROUNDS} of ${ROUNDS} passed`, countTone: "ok", frame: "ok",
      status: `Continuity test passed ${dayTime(c.passed_at ?? c.last_at, now)}.${after}`, statusTone: "text",
      button: "Test connection again", buttonKind: "secondary", disabled: false };
  }
  return { ...plain, dots, count: `0 of ${ROUNDS}`, countTone: "idle", status: "Never tested.", statusTone: "text",
    button: "Test connection" };
}

/** The server's refusal (a 409 detail, e.g. "a connection test is already running (round 2 of 5)"), as a sentence. */
export const refusalText = (detail: string) => sentence(detail);

/** True while a round is out and not yet overdue: the board polls faster then. */
export function testRunning(w: BoardWebhook | null | undefined, now: number): boolean {
  const c = w?.continuity;
  if (!c || c.state !== "running") return false;
  const end = deadlineOf(c);
  return end !== null && now < end;
}
