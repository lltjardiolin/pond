// Citation parsing for orchestrator answers (kept apart from components so `npm run check` tests it). Mirrors the backend's
// orchestrator.CITATION: I/P/S/T/N/M/D records, since Release 3.2a V: memory vault notes, and since Release 3.4 A:
// Apollo records (untrusted outside data: UNKNOWN), since Release 3.6 L: leads and G: ideas (labelled by the backend;
// one stored without a label is UNKNOWN).
import type { TrustLabel } from "./api.ts";

export const CITE_PREFIXES = ["I", "P", "S", "T", "N", "M", "D", "V", "L", "G", "A"] as const;
const BODY = `\\[((?:${CITE_PREFIXES.join("|")}):[A-Za-z0-9_.:/-]+)\\]`;
/** For String.split: the cited ids land at the odd indexes. */
export const CITE = new RegExp(BODY, "g");

/** The cited ids in `text`, in order (repeats kept). */
export const citedIds = (text: string): string[] => [...text.matchAll(new RegExp(BODY, "g"))].map((m) => m[1]);

/** The label of a citation stored without one, from its id prefix. A document's or a vault note's label depends on
 * who wrote it, which only the backend knows: unlabelled, D: is treated as agent-reported and V: as unknown. */
export function prefixLabel(id: string): TrustLabel {
  const prefix = id.split(":", 1)[0];
  return ["I", "P", "N"].includes(prefix) ? "VERIFIED" : ["S", "M", "T", "D"].includes(prefix) ? "AGENT-REPORTED" : "UNKNOWN";
}

/** What the record behind a citation is, in words, for the citation pop-up. */
export function recordKind(c: { kind: string; ref?: string | null }): string {
  if (c.kind === "session" || c.kind === "message") return "conversation";
  if (c.kind === "vault") return c.ref ? `memory vault note (from ${c.ref})` : "memory vault note";
  if (c.kind === "apollo") return "Apollo record, not kept after 24 hours";
  return c.kind;
}
