// One screen at a time can hold unsaved work (the document editor). Navigation asks it before leaving.
let guard: (() => boolean) | null = null;

/** Register while there may be unsaved work; `dirty()` answers whether leaving now would lose it. */
export function setLeaveGuard(dirty: (() => boolean) | null) { guard = dirty; }

export const hasUnsaved = () => guard?.() ?? false;
