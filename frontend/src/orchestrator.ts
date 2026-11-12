// The orchestrator's name (instance setting `orchestrator_name`, sent with /api/v2/auth/status) and its Chat tag
// (@<slug of the name>). App sets them before any screen renders; until then the neutral default.

let NAME = "Orchestrator";
let TAG = "orchestrator";

/** "Orchestrator", or the name this install gave its orchestrator. */
export const orchName = (): string => NAME;
/** The Chat handle without the @ ("orchestrator"). */
export const orchTag = (): string => TAG;

/** The server's slug rule (uacc.instance._slug): letters and digits, dashes between, starting with a letter. */
export function slugOf(name: string): string {
  const s = name.trim().toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 30).replace(/-+$/, "");
  return /^[a-z]/.test(s) ? s : "";
}

export function setOrchestrator(name: string | null | undefined, tag?: string | null): void {
  if (!name || !name.trim()) return;
  NAME = name.trim();
  TAG = tag || slugOf(NAME) || "orchestrator";
}
