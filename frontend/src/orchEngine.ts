// The orchestrator's engine (spec 15.5): Claude or ChatGPT on the owner's own subscriptions, and what the orchestrator Models panel says
// about ChatGPT (approved Figma 59:7037, 59:7199, 59:7317). Pure, so `npm run check` can test it.
import { localLabel, localTime } from "./localtime.ts";
import { orchName } from "./orchestrator.ts";

/** GET /api/v2/orchestrator/providers → `chatgpt`: the ChatGPT card's facts. */
export interface ChatgptStatus {
  signed_in: boolean; models: string[]; available: boolean;
  /** Why it cannot be the orchestrator's engine now: the orchestrator flag is off, Codex is not the pinned version, a safety check has not
   * passed on it, or (with the gate open) the ChatGPT sign-in from Chat is gone. */
  reason: "off" | "version" | "unchecked" | "signed_out" | null;
  version: string | null; pinned: string; checked_from: string;
  checked: { version: string; at: string | null } | null;
  provider_id: string | null;
  /** While a chosen ChatGPT is unavailable: the orchestrator's turns run on this Claude model. */
  fallback: { model: string | null; since: string | null; last: string | null } | null;
}

/** "Claude", "ChatGPT", or the provider's label without its "(…)" detail. */
export function engineName(kind: string, label: string): string {
  if (kind === "claude_subscription" || kind === "anthropic") return "Claude";
  if (kind === "chatgpt_subscription") return "ChatGPT";
  return label.replace(/ \(.*\)$/, "");
}

/** The orchestrator header line: "the orchestrator · ChatGPT · GPT-6-astra". */
export const headerLine = (engine: string, model: string) => `${orchName()} · ${engine} · ${model}`;

export interface CardState {
  pill: string;
  tone: "ok" | "warn" | "idle";
  /** The boxed reason the card cannot be used (warn tone), or null. */
  box: { title: string; body: string; foot: string } | null;
  /** "Safety check passed · Codex 0.58.0 · Tue 10 Nov, 14:20", when it passed for the installed version. */
  passed: string | null;
  usable: boolean;
}

const FOOT = "The server admin runs the check. It turns on here by itself when it passes.";

/** The ChatGPT card on the orchestrator's Models panel. `inUse`: the orchestrator's turns run on it right now. */
export function chatgptCard(s: ChatgptStatus, inUse: boolean): CardState {
  const passed = s.available && s.checked
    ? `Safety check passed · Codex ${s.checked.version}${s.checked.at ? ` · ${localLabel(s.checked.at)}` : ""}` : null;
  if (s.available) {
    if (!s.signed_in) {
      return { pill: "Not signed in", tone: "idle", passed, usable: false, box: {
        title: "Sign in to ChatGPT first", body: `${orchName()} uses the ChatGPT sign-in from Chat. Sign in under Settings → Chat.`,
        foot: "" } };
    }
    return { pill: inUse ? "In use" : "Ready", tone: inUse ? "ok" : "idle", box: null, passed, usable: true };
  }
  // Codex changed under a check that had passed: ChatGPT was on, and is off until the check runs again.
  if (s.reason === "version" && s.checked) {
    return { pill: "Turned off", tone: "warn", passed: null, usable: false, box: {
      title: `Codex changed: ${s.checked_from} → ${s.version ?? "unknown"}`,
      body: `The safety check passed for ${s.checked_from} only, so ChatGPT is off for ${orchName()} until it is run again on `
        + "this version.", foot: FOOT } };
  }
  const which = s.version ? `Codex ${s.version}` : "This Codex";
  return { pill: "Not available yet", tone: "warn", passed: null, usable: false, box: {
    title: "Not available until the safety check passes",
    body: `${orchName()} acts, so ChatGPT only gets ${orchName()}'s tools after a check proves it can use nothing else on this server. `
      + (s.reason === "off" && s.checked?.version === s.version ? `${which} passed the check; it is not turned on yet.`
        : `${which} has not been checked yet.`),
    foot: FOOT } };
}

/** The "the orchestrator is back on Claude" banner, while the owner chose ChatGPT and it is unavailable. */
export function fallbackBanner(s: ChatgptStatus | null | undefined, claudeModel: string): { title: string; body: string } | null {
  if (!s?.fallback || (s.available && s.signed_in)) return null;
  const why = s.reason === "signed_out" ? "it was signed out in Settings → Chat"
    : s.reason === "version" ? `Codex updated to ${s.version ?? "a new version"}`
    : s.reason === "unchecked" ? `its safety check has not passed on Codex ${s.version ?? ""}`.trimEnd()
      : "it was turned off on this server";
  const since = s.fallback.since ? ` at ${localTime(s.fallback.since)}` : "";
  if (!claudeModel) {
    return { title: `${orchName()} can't answer right now`,
      body: `ChatGPT turned off${since}: ${why}. Sign in with Claude below so ${orchName()} can answer meanwhile.` };
  }
  const after = s.fallback.last
    ? `${orchName()}'s answers since then ran on Claude ${claudeModel}.`
    : `${orchName()} runs on Claude ${claudeModel} until it is back.`;
  return { title: `${orchName()} is back on Claude`, body: `ChatGPT turned off${since}: ${why}. ${after}` };
}
