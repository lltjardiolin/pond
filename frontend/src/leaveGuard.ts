// One screen at a time can hold unsaved work (the document editor). Navigation asks it before leaving.
let guard: (() => boolean) | null = null;
let words: LeaveWords | null = null;

/** What the "discard?" dialog says; the document editor's words when the screen gives none. */
export interface LeaveWords { title: string; body: string }

/** Register while there may be unsaved work; `dirty()` answers whether leaving now would lose it. */
export function setLeaveGuard(dirty: (() => boolean) | null, say: LeaveWords | null = null) { guard = dirty; words = dirty ? say : null; }

export const leaveWords = (): LeaveWords | null => words;

export const hasUnsaved = () => guard?.() ?? false;
