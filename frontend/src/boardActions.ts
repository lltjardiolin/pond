// The owner's taps on a board item (release 3.1): Confirm done / Not done (the only owner path; no tool reaches it), Ask for
// status (the fixed request, counts toward the daily limit) and Snooze. Shared by the board and Decisions.
import { api } from "./api";
import type { BoardItemRef } from "./board";

/** What the owner can do to an item. Each returns a line to show (or throws with the server's reason). */
export interface ItemActions {
  confirm: (r: BoardItemRef, done: boolean) => Promise<string>;
  ask: (r: BoardItemRef) => Promise<string>;
  snooze: (r: BoardItemRef, until: string) => Promise<void>;
  open: ((r: BoardItemRef) => void) | null;
}

export function boardActions(reload: () => void, open: ((r: BoardItemRef) => void) | null): ItemActions {
  return {
    async confirm(r, done) {
      await api.post(`/api/v2/tasks/${encodeURIComponent(r.task_id)}/confirm`, r.n === null ? { done } : { done, item: r.n });
      reload();
      if (done) return "You confirmed it done.";
      return r.n === null ? "Marked not done. It shows under Stuck, where you can ask for status."
        : `Marked not done: item ${r.n} is blocked in today's plan. Ask for status to ask ${r.agent.name} about it.`;
    },
    async ask(r) {
      const res = await api.post<{ can_send?: { ok: boolean; code: string | null; sent_today: number; cap: number } }>(
        `/api/v2/tasks/${encodeURIComponent(r.task_id)}/ask-status`);
      reload();
      const c = res.can_send;
      const wait = c && !c.ok && c.code === "busy" ? ` ${r.agent.name} is busy: it goes when ${r.agent.name} is free.` : "";
      return `Status check sent to ${r.agent.name}${c ? ` (${c.sent_today} of ${c.cap} today)` : ""}.${wait}`;
    },
    async snooze(r, until) {
      await api.post(`/api/v2/tasks/${encodeURIComponent(r.task_id)}/snooze`, { until });
      reload();
    },
    open,
  };
}

