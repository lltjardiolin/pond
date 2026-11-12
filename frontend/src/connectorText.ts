// Names for the apps that reach Pond through the connector (Claude, ChatGPT, or another MCP client).
import { ApiError, type ConnApp, type DecidedRequest } from "./api";
import { clock } from "./format";

/** The connector address (from the server's instance settings, set at start-up; a placeholder until then). */
export let CONNECTOR_URL = "https://pond.example.com/mcp";
export function setConnectorUrl(url: string | null | undefined): void { if (url) CONNECTOR_URL = url; }
/** Mid-sentence: "the code shown in ChatGPT". */
export const appName = (app: ConnApp) => (app === "claude" ? "Claude" : app === "chatgpt" ? "ChatGPT" : "the other app");
/** Start of a sentence or a title: "Connect ChatGPT?". */
export const appTitle = (app: ConnApp) => (app === "claude" ? "Claude" : app === "chatgpt" ? "ChatGPT" : "Another app");

/** What became of a request. `at` is the server's decision time; `elsewhere`: answered on another device (or
 * another tab), learned from the server rather than from a tap here. */
export type Outcome =
  | { kind: "approved"; app: ConnApp; at: string | null; elsewhere?: boolean }
  | { kind: "denied"; at: string | null; elsewhere?: boolean }
  | { kind: "expired" }
  | { kind: "handled" };

/** A 409 from the pending-request API: how and when it was answered, as an Outcome. */
export function decidedOutcome(e: unknown, app: ConnApp): Outcome | null {
  if (!(e instanceof ApiError) || e.status !== 409) return null;
  const d = (typeof e.detail === "object" && e.detail ? e.detail : {}) as Partial<DecidedRequest>;
  if (d.status === "approved") return { kind: "approved", app, at: d.decided_at ?? null, elsewhere: true };
  if (d.status === "denied") return { kind: "denied", at: d.decided_at ?? null, elsewhere: true };
  return { kind: "handled" };
}

/** "Approved at 3:12 PM" / "Denied at 3:12 PM" (server time shown in this device's clock). */
export const decidedLine = (o: Outcome) =>
  o.kind === "approved" ? `Approved${o.at ? ` at ${clock(o.at)}` : ""}`
    : o.kind === "denied" ? `Denied${o.at ? ` at ${clock(o.at)}` : ""}` : "";

