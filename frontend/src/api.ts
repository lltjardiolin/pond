// Thin client for the UACC API. Cookies are httpOnly; the browser never sees an agent key.
import type { GraphStatus } from "./vaultText.ts";
import type { CalEvent, CalStatus } from "./calendarText.ts";
import { parseSse, SSE_START, type RunEvent } from "./orchStream.ts";
import type { OrchLink, OrchPanel } from "./orchLinks.ts";
import type { ChatSession, SessionNoteMeta, SessionStep } from "./sessionText.ts";
import type { PondStatus } from "./pondText.ts";
import type { DeliveryStatus, DriveState } from "./studioText.ts";

export type { RunEvent } from "./orchStream.ts";

export class ApiError extends Error {
  status: number;
  detail: unknown;
  constructor(status: number, detail: unknown) {
    super(typeof detail === "string" ? detail : `HTTP ${status}`);
    this.status = status;
    this.detail = detail;
  }
}

let onUnauthorized: () => void = () => {};
export const setUnauthorizedHandler = (fn: () => void) => { onUnauthorized = fn; };

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  if (method !== "GET") headers["x-uacc-request"] = "1";
  if (body !== undefined) headers["content-type"] = "application/json";
  const resp = await fetch(path, {
    method, headers, credentials: "same-origin", cache: "no-store",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw failure(resp.status, data, path);
  return data as T;
}

/** The ApiError for a refused response (its JSON body `data`), signing out on a 401 that is not a step-up. */
function failure(status: number, data: unknown, path: string): ApiError {
  const detail = (data as { detail?: unknown }).detail ?? data;
  // A step-up request is not a signed-out session: withStepUp asks for the passkey and retries.
  const stepUpRequired = typeof detail === "object" && detail !== null
    && (detail as { step_up_required?: boolean }).step_up_required === true;
  if (status === 401 && !stepUpRequired && !path.startsWith("/api/v2/auth/")) onUnauthorized();
  return new ApiError(status, detail);
}

/** Release 3.6: a run's live events (GET, text/event-stream), from `after` on. It ends when the server ends the
 * response (after the terminal event, or every 30 s: reconnect with the last seq). A refusal throws an ApiError as
 * `request` does; a dropped connection throws the fetch's own error; `signal` aborts it (an AbortError). */
async function* stream(path: string, { after = 0, signal }: { after?: number; signal?: AbortSignal } = {}): AsyncGenerator<RunEvent> {
  const url = `${path}${path.includes("?") ? "&" : "?"}after=${after}`;
  const resp = await fetch(url, { method: "GET", credentials: "same-origin", cache: "no-store", signal,
    headers: { accept: "text/event-stream" } });
  if (!resp.ok) throw failure(resp.status, await resp.json().catch(() => ({})), path);
  if (!resp.body) return;
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let state = SSE_START;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      const r = parseSse(decoder.decode(value, { stream: true }), state);
      state = r.state;
      yield* r.events;
    }
  } finally {
    reader.cancel().catch(() => { /* already closed */ });
  }
}

/** One file as multipart field `file`, with upload progress (fetch has none). `abort()` cancels it; the promise then
 * rejects with an ApiError of status 0. Same CSRF header and sign-out handling as `request`. */
export function upload<T>(path: string, file: File, onProgress?: (fraction: number) => void): { done: Promise<T>; abort: () => void } {
  const xhr = new XMLHttpRequest();
  const done = new Promise<T>((resolve, reject) => {
    xhr.open("POST", path);
    xhr.withCredentials = true;
    xhr.setRequestHeader("x-uacc-request", "1");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable && onProgress) onProgress(e.loaded / e.total); };
    xhr.onload = () => {
      let data: unknown = {};
      try { data = JSON.parse(xhr.responseText || "{}"); } catch { /* not JSON */ }
      if (xhr.status >= 200 && xhr.status < 300) { resolve(data as T); return; }
      const detail = (data as { detail?: unknown }).detail ?? data;
      if (xhr.status === 401) onUnauthorized();
      reject(new ApiError(xhr.status, detail));
    };
    xhr.onerror = () => reject(new ApiError(0, "Couldn't upload. Check your connection and try again."));
    xhr.onabort = () => reject(new ApiError(0, "cancelled"));
    const form = new FormData();
    form.append("file", file, file.name);
    xhr.send(form);
  });
  return { done, abort: () => xhr.abort() };
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, body ?? {}),
  patch: <T>(path: string, body?: unknown) => request<T>("PATCH", path, body ?? {}),
  del: <T>(path: string, body?: unknown) => request<T>("DELETE", path, body),
  stream,
};

/** Sign out on the server. A 401 means the session was already gone (expired, revoked, the person disabled): the
 * sign-out is then done all the same. Any other failure is thrown, since the session may still be live. */
export async function logout(): Promise<void> {
  try {
    await api.post("/api/v2/auth/logout");
  } catch (e) {
    if (!(e instanceof ApiError && e.status === 401)) throw e;
  }
}

export type Connectivity = "unknown" | "online" | "degraded" | "offline" | "auth_error";

export interface Profile {
  integration_id: string;
  profile_key: string;
  display_name: string;
  role_summary: string | null;
  connectivity: Connectivity;
  capabilities_checked_at: string | null;
  has_secret_ref: boolean;
}

export interface Integration {
  id: string;
  runtime_kind: string;
  status_only: boolean;
  session_send?: boolean;
  send_verified: boolean;
  main_profile: string | null;
  display_name: string;
  /** Owners only: a member's (and the outside-hosted account's) row carries no host or agent software versions. */
  host?: string;
  operator?: string;
  pinned_version?: string;
  observed_version?: string | null;
  connector_version?: string;
  connectivity: Connectivity;
  contract_state: "unknown" | "ok" | "contract_mismatch";
  last_success_at: string | null;
  last_attempt_at: string | null;
  last_error_class: string | null;
  profiles: Profile[];
}

export interface SessionSummary {
  id: string;
  native_session_id: string;
  source: string | null;
  title: string | null;
  preview: string | null;
  message_count: number | null;
  started_at: string | null;
  last_active_at: string | null;
  ended_at: string | null;
  model: string | null;
  input_tokens: number | null;
  estimated_cost_usd: number | null;
  resume_verified: boolean;
  participants?: string[] | null;
  sendable?: boolean;
}

export interface Message {
  native_message_id: number | string | null;
  role: string;
  content: unknown;
  timestamp: string | null;
  display_kind: string | null;
  origin_hint: string | null;
  sender_label?: string | null;
}

export interface SessionDetail {
  session: {
    id: string; integration_id: string; profile_key: string; native_session_id: string;
    live_tip_native_session_id: string; source: string | null; title: string | null; resume_verified: boolean;
  };
  data: Message[];
  observed_at: string;
}

export interface Device {
  id: string; label: string; created_at: string; last_used_at: string | null; revoked_at: string | null;
  current: boolean;
}

export interface AuthStatus {
  authenticated: boolean; has_owner: boolean; device_id: string | null; user_id?: string | null;
  verified?: boolean; display_name?: string | null; role?: string | null;
  /** The instance's wall clock and (signed in) the connector address for Claude / ChatGPT. */
  instance?: { utc_offset_minutes: number; timezone_label: string; voice_lang?: string; connector_url: string | null;
    orchestrator_name?: string; orchestrator_tag?: string };
  /** Release 3.4: an outside-hosted member (a webhook agent's sign-in) gets no Documents, Sessions or Leads. */
  outside_hosted?: boolean;
}

export interface Person {
  id: string; display_name: string; role: string; created_at: string; disabled_at: string | null;
  devices: number; last_sign_in: string | null; me: boolean;
  /** Release 3.4: the person's active ventures (a member's boundary, an owner's own filter) and the webhook agent flag. */
  venture_ids?: string[]; outside_hosted?: boolean;
  vault_enabled?: boolean; vault_notes?: number;  // Release 3.2a: the person's memory vault
}

/** GET /api/v2/memory/vault (Release 3.2a): the signed-in person's own memory vault. Titles are plain text. */
export interface VaultStatus {
  enabled: boolean; name: string | null; icm: { installed: boolean }; not_found_week: number;
  rebuilding: { started_at: string; by: string; done: number; total: number } | null;
  rebuild_failed_at: string | null;
  counts?: Record<string, number>; notes?: number; row_notes?: number; links?: number; app_links?: number; last_reconcile?: string | null;
  refused?: { kind: string; db_id: string; title: string; reason: string; at: string }[];
  hidden?: { kind: string; db_id: string; title: string }[]; hidden_more?: boolean;
  graph?: GraphStatus;
}

export interface OpenInvite {
  id: string; display_name: string; created_at: string; expires_at: string; created_by_name: string;
  role?: string; venture_ids?: string[]; outside_hosted?: boolean;  // Release 3.4
}

export interface NewInvite { id: string; code: string; link: string; expires_at: string }

export interface Command {
  id: string; client_command_id: string;
  state: "prepared" | "sent" | "acknowledged" | "uncertain" | "failed";
  native_run_id: string | null; native_status: string | null; reconciliation: string | null;
  created_at: string; updated_at: string;
}

export interface Task {
  id: string; integration_id: string; profile_key: string; profile_name: string; integration_name: string;
  session_id: string | null; session_title: string | null; goal: string; title: string | null; acceptance: string[];
  execution_state: string; verification_status: string; result_excerpt: string | null; native_run_id: string | null;
  created_at: string; updated_at: string; decided_at: string | null; decision_reason: string | null;
  /** Release 3.10: the files the task's turns handed over (owners only), oldest first. */
  deliveries?: TaskDelivery[];
}
/** Release 3.10: a file a task's turn handed over, on its Tasks row. The title is agent text: plain text only. */
export interface TaskDelivery {
  id: string; title: string; kind: string; status: DeliveryStatus; marked: boolean; error: string | null; mine: boolean;
  can_save: boolean; drive_link?: string;
}

export interface Notice {
  id: number; kind: string; title: string; body: string;
  /** Connector cards link to the card and its conversation (release 2). */
  link: {
    session_id?: string; task_id?: string | null; card_id?: string; thread_id?: string; mail_thread?: string; account_id?: string;
    /** Release 3.10: a file notice opens the agent's Files tab; a saved one carries its Drive link. */
    screen?: string; pond?: string; tab?: string; delivery?: string; drive_link?: string;
    /** A failed save a retry cannot fix (no Save it again). */
    final?: boolean;
  };
  created_at: string; read_at: string | null;
}

/** Card kinds (release 3). `payload` is the kind's signed data: render email cards only from it. */
export type CardKind = "agent_message" | "email_send" | "playbook" | "morning_plan" | "reminder" | "weekly_plan" | "connect"
  | "calendar_event" | "calendar_share"  // Release 3.8: add or change an event; let an agent see the calendar
  | "pond_agent" | "pond_skill";  // Release 3.9: the orchestrator's draft of a Pond agent (or a change, or an attach) and of a skill

export interface EmailPayload {
  account_id: string; account_address: string; to: string[]; cc: string[]; bcc: string[]; subject: string; body: string;
  in_reply_to: string | null; references?: string[]; thread_key: string | null; draft_id: string;
  new_addresses: string[]; tainted: boolean;
}

export interface PlaybookPayload {
  agent_key: string; agent: string; integration_id: string; profile_key: string; playbook_id: string; text: string;
  base_version: number | null; previous_text: string | null;
}

/** Release 3.3: a morning plan item that carries an item of the agent's approved weekly plan. */
export interface WeeklyLink { plan_id: string; n: number; text: string }
export interface PlanAgent {
  agent_key: string; integration_id: string; profile_key: string; agent: string; playbook_version: number | null;
  diff_items: { n: number; text: string; weekly?: WeeklyLink | null }[];
  /** Release 3.7 Task 5: a shared agent's entry is for one of its ventures (one plan per venture); absent otherwise. */
  venture_id?: string | null; venture?: string | null;
}
export interface MorningPlanPayload { date: string; agents: PlanAgent[]; separate_cards: string[] }

/** Release 3.3: the Weekly plan card (uacc.weekly.make_card). `agent` and `unplanned` are missing on older cards. */
export interface WeeklyVenture { venture_id: string; title: string; agent?: string | null; plan_id: string; items: { n: number; text: string }[] }
export interface WeeklyPlanPayload {
  week_start: string; drafted_by: "planner" | "loki"; ventures: WeeklyVenture[]; separate_cards: string[]; notes: string[];
  /** Active ventures with no proposed item: the owner may add items for them when approving. */
  unplanned: { venture_id: string; title: string }[];
}

export interface Proposal {
  id: string; turn_id: string | null; integration_id: string | null; profile_key: string | null; title: string; instructions: string;
  rationale: string; evidence_ids: string[]; status: "proposed" | "approved" | "dismissed" | "expired" | "refused";
  refusal_reason: string | null; expires_at: string; decided_at: string | null; task_id: string | null;
  created_at: string; nonce: string | null; from_agent_content?: boolean;
  /** Orchestrator cards only (null on older suggestions). */
  effect?: string | null; reason?: string | null; taint_source?: string | null; batch_id?: string | null;
  thread_id?: string | null;
  /** Release 3.1: a card the owner's tag made in Chat (null for the orchestrator's). */
  chat_conversation_id?: string | null;
  /** Release 3: older cards have no kind (agent_message). */
  kind?: CardKind; payload?: Record<string, unknown>;
  snoozed_until?: string | null; snoozed?: boolean;
  /** Snoozed past its 24 hours: "Expired: ask again", never approvable; the orchestrator makes a fresh card. */
  ask_again?: boolean; label?: string | null;
  /** Decisions only. */
  age_s?: number; expires_in_s?: number;
  /** Decisions, release 3.1: whether this card's agent can be sent to right now (null: no agent). */
  can_send?: CanSend | null;
  /** Release 3.7: the venture the card's task is for (null: Shared, or the agent's single venture), its title, and
   * the agent's active ventures now (agent_message cards; the "For:" picker). */
  venture_id?: string | null; venture_title?: string | null; venture_options?: VentureOption[];
}

export interface VentureOption { id: string; title: string }

export interface Decisions { data: Proposal[]; count: number; ask_again: Proposal[]; snoozed?: Proposal[] }

export interface Reminder {
  id: string; text: string; due_at: string; snoozed_until: string | null; next_at: string; due_label: string;
  due: boolean; status: "open" | "done"; created_at: string; done_at: string | null; thread_id: string | null;
  /** Untrusted sources the orchestrator had read when it made this reminder (null: none). */
  taint_source?: string | null;
}

/** One catch-me-up line. Titles of mail items are the email subject: untrusted text, shown as text only. */
export interface CatchupItem {
  kind: string; id: string; title: string; age_s: number; at?: string; agent?: string | null; thread_id?: string | null;
  card_kind?: CardKind; expires_in_s?: number; source?: string; account?: string; vip?: boolean; untrusted?: boolean;
  /** Release 3.1: who set the status, its label, the server's wording ("Atlas reports done: …") and a board link. */
  by?: string | null; label?: TrustLabel; line?: string | null; reason?: string | null;
  /** A board link ("#agents?item=…"), or (release 3.4, stale_leads) {tab: "leads", stale: 5}, or (release 3.10, a
   * delivery) {screen: "agents", pond, tab: "files", delivery}. */
  link?: string | { tab: string; stale?: number; screen?: string; pond?: string; delivery?: string } | null;
  /** Release 3.10: a delivery's kind and (saved) its Drive link. */
  file_kind?: string; drive_link?: string;
  nudges?: number; n?: number | null; status?: string;
}
export interface Catchup { since: string; now: string; changed: CatchupItem[]; waiting: CatchupItem[] }

export type TrustLabel = "VERIFIED" | "OWNER-CONFIRMED" | "AGENT-REPORTED" | "UNKNOWN";

/** `label` is missing on citations stored before trust labels existed. */
export interface Citation {
  id: string; kind: string; label?: TrustLabel; session_id?: string | null; task_id?: string | null;
  /** D: citations (a document the orchestrator read): its id, and whether it came from outside (Claude, ChatGPT, an agent). */
  document_id?: string | null; untrusted?: boolean; source?: string;
  /** V: citations (a memory vault note, release 3.2a): the note, and the record it was written from (D:/M:/T:). */
  note_id?: string; ref?: string | null; trust?: TrustLabel;
}

/** One tool call the orchestrator made during a turn. */
/** preloaded: a read the app made for the turn before the model ran (the 07:00 plan, release 3.4 Task 14). */
export interface Step { tool: string; args?: Record<string, unknown>; ok: boolean; summary: string; preloaded?: boolean }

export interface MemoryNote { id: string; content: string; status: string; origin?: string; pinned?: boolean; created_at?: string }

export interface Turn {
  id: string; question: string; answer: string; stop_reason: string | null; citations: Citation[];
  /** "app" for the app's own turns (release 3.3: what the planner reports). */
  model?: string | null;
  invalid_citations: string[]; evidence_count: number; created_at: string; thread_id?: string;
  usage: { input_tokens?: number; output_tokens?: number; cost_usd?: number | null; served_by?: string; billing?: string };
  steps?: Step[]; cards?: Proposal[]; instructions?: string[];
  /** Legacy suggestion list; cards supersede it. */
  proposals?: Proposal[];
  memory_suggestions?: MemoryNote[]; memory_used?: { id: string; content: string }[];
  /** Where the conversation is filed after this turn (release 1.1). */
  channel?: ChannelRef; topic?: string | null;
  /** Release 3.1: the turn ran on Claude because the chosen ChatGPT was unavailable (why, and on which model). */
  engine_notice?: string | null;
  /** Release 3.4: set when the 24-hour purge replaced this turn's Apollo results with a notice. */
  apollo_purged_at?: string | null;
  /** Release 3.6: the owner pressed Stop on this turn (its `error` holds the stopped text; the thread GET only). */
  stopped?: boolean; error?: string | null;
  /** Release 3.6 Task 5: the owner's thumbs up (1) or down (-1) and their note, or null when not rated. The orchestrator never sees it. */
  feedback?: { rating: -1 | 1; note: string | null } | null;
  /** Release 3.6 Task 6: "take me there" buttons (labels made by the app) and app-drawn panels, from the turn's
   * show_link/show_panel steps. Absent on older payloads. */
  links?: OrchLink[]; panels?: OrchPanel[];
}

/** A channel as a conversation refers to it. */
export interface ChannelRef { id: string; slug: string; title: string }

/** A conversation inside a channel: its topic, or its title when it has none. */
export interface Topic { thread_id: string; topic: string; updated_at: string }

export interface Channel extends ChannelRef {
  /** Display name of the channel's main agent, or null. */
  main_agent: string | null;
  created_by: "seed" | "loki" | "owner";
  archived: boolean;
  /** Newest first, at most 20. */
  topics: Topic[];
}

/** An instruction the orchestrator gave an agent. `result_excerpt` is the agent's reply: agent-written data. */
export interface Instruction {
  id: string; title: string | null; agent: string; integration_id: string;
  tracker_state: string | null; result_excerpt: string | null; created_at: string; updated_at: string;
  thread_id?: string | null;
}

/** Only each company's main agent is managed by the command center. Release 3.9: every profile of the built-in `pond`
 * integration is a main agent (one per Pond agent; the server lists only the live ones). */
export const mainProfiles = (i: Integration) =>
  i.runtime_kind === "pond" ? i.profiles : i.profiles.filter((p) => p.profile_key === i.main_profile);

// Release 3.9: agents that live in Pond (/api/v2/pond). An owner reads everything; a member reads name, description,
// status, model, skill names and version only (`skills` is then a list of names).
export type { PondStatus };
export interface PondSkillRef { skill_id: string; name: string | null; pin: number | null }
export interface PondAgent {
  id: string; name: string; description: string; status: PondStatus; model: string; version: number;
  skills: PondSkillRef[] | string[];
  /** Owners only from here on. */
  instructions?: string; tools?: string[]; calendar?: boolean; outside_sources?: string[]; change_note?: string | null;
  changed_at?: string; created_at?: string; archived_at?: string | null;
  /** Release 3.10: outside text reached its files, so its deliveries wait for the tap until they are wiped. */
  files_marked?: boolean;
  /** Follow-up 2: its instructions, or skills it runs (by name), came partly from another agent: its files wait for
   * the tap until the owner saves them as their own. */
  instructions_from_agents?: boolean; skills_from_agents?: string[];
  /** Follow-up 3: the mark origins (email, apollo, calendar, sandbox, brand) of its instructions and of each skill
   * version it runs, for a sandbox agent: its files wait for the tap whatever they hold. */
  instructions_marked?: string[]; skills_marked?: { name: string; origins: string[] }[];
}
export type PondFields = Partial<Pick<PondAgent, "name" | "description" | "instructions" | "model" | "tools">> & {
  skills?: { skill_id: string; pin: number | null }[];
};
export interface PondSaved { version: number; undo_until: string | null }
export interface PondVersion {
  version: number; name: string; description: string; instructions: string; model: string; tools: string[];
  skills: { skill_id: string; pin: number | null }[]; outside_sources: string[]; via: string; change_note: string | null;
  changed_at: string; changed_by_name: string | null;
}
export interface PondList {
  agents: PondAgent[]; limit: { used: number; max: number }; sandbox: { ready: boolean };
  /** Release 3.10, owners only: whether the Studio is set up, and whether Add Studio shows (`words`: why not, if said). */
  studio?: { ready: boolean; can_add: boolean; words: string | null };
}
/** One skill of the library (GET /api/v2/pond/skills): the built-in first (read only, never attached to an agent). */
export interface PondSkill {
  id: string; name: string; version: number | string; description: string; files: string[]; outside_sources: string[];
  archived_at: string | null; changed_at: string | null; builtin: boolean;
  /** Release 3.10: a skill shipped with Pond (id = its name, read only), with its badge, attribution line, license and
   * who it is for; `loki_on` whether the viewer's orchestrator has it (null: not an orchestrator skill). */
  shipped?: boolean; badge?: string; attribution?: string; license?: string; for?: string[]; loki_on?: boolean | null;
  /** Release 3.10: a database skill whose name a shipped skill now has (it keeps working by its id). */
  hidden_by_shipped?: boolean;
}
/** `set_up` false: no helper at all (NOT_SET_UP); a helper that is there but slow or busy is not ready, set up, with
 * its own words. */
export interface SandboxStatus { ready: boolean; set_up?: boolean; words: string; /** Release 3.10: the Studio is set up. */ studio?: boolean }
/** Release 3.10: a file an agent handed over (GET …/deliveries). `title` is agent text: plain text only; the Drive link
 * and `can_save` only on the viewer's own. */
export type { DeliveryStatus, DriveState };
export interface Delivery {
  id: string; agent_id: string; title: string; kind: string; size: number; status: DeliveryStatus; marked: boolean; path: string;
  venture_id: string | null; venture: string | null; task_id: string | null; turn_id: string | null; created_at: string;
  saved_at: string | null; error: string | null; mine: boolean; drive_link: string | null; can_save: boolean;
}
/** An entry of an agent's files: names come from the sandbox (outside text), shown as text only. */
export interface PondFile { name: string; type: "file" | "dir" | "link" | "other"; size: number; modified: string | null }
export interface PondFiles { path: string; entries: PondFile[]; cut: boolean; usage: { used_bytes: number; cap_bytes: number | null } }
export interface PondTalkThread { id: string; title: string | null; updated_at: string; turns: number }
/** One turn of a Talk conversation. `answer` and step summaries are the agent's words: plain text only. */
export interface PondTalkTurn {
  id: string; question: string; answer: string | null; error: string | null;
  steps: { tool: string; ok: boolean; summary: string }[]; created_at: string; marked: boolean;
}
export interface PondTalkThreadDetail { id: string; title: string | null; updated_at: string; turns: PondTalkTurn[] }

const pondPath = (id: string, rest = "") => `/api/v2/pond/agents/${encodeURIComponent(id)}${rest}`;
const pathQuery = (path: string) => `?path=${encodeURIComponent(path)}`;
export const pondApi = {
  list: () => api.get<PondList>("/api/v2/pond/agents"),
  get: (id: string) => api.get<{ agent: PondAgent }>(pondPath(id)),
  /** Release 3.9 Task 10: the owner's own new agent (Edit myself). Turning on Read email or Calendar needs the passkey.
   * `fromCard`: the orchestrator's card the draft came from: the agent keeps its outside marks and the server closes
   * the card. */
  create: (fields: PondFields, fromCard: string | null = null) =>
    api.post<{ agent: PondAgent }>("/api/v2/pond/agents", fromCard ? { ...fields, from_card: fromCard } : fields),
  /** A saved change is a new version against `base_version`; fields left out keep their value. */
  change: (id: string, base_version: number, fields: PondFields) =>
    api.put<{ agent: PondAgent; saved: PondSaved }>(pondPath(id), { base_version, ...fields }),
  undo: (id: string, version: number) => api.post<{ agent: PondAgent; saved: PondSaved }>(pondPath(id, "/undo"), { version }),
  restore: (id: string, version: number) => api.post<{ agent: PondAgent; saved: PondSaved }>(pondPath(id, "/restore"), { version }),
  versions: (id: string) => api.get<{ versions: PondVersion[] }>(pondPath(id, "/versions")),
  setStatus: (id: string, status: PondStatus) => api.post<{ agent: PondAgent }>(pondPath(id, "/status"), { status }),
  /** The skills library, for the Skills tab's Attach (R13). */
  skills: () => api.get<{ skills: PondSkill[]; limit: { used: number; max: number } }>("/api/v2/pond/skills"),
  /** Attach, detach or re-pin: the agent's whole skill list, saved as a new version (R13). */
  setSkills: (id: string, base_version: number, skills: { skill_id: string; pin: number | null }[]) =>
    api.put<{ agent: PondAgent; saved: PondSaved }>(pondPath(id), { base_version, skills }),
  sandbox: () => api.get<SandboxStatus>("/api/v2/pond/sandbox"),
  files: (id: string, path = "") => api.get<PondFiles>(pondPath(id, `/files${pathQuery(path)}`)),
  downloadUrl: (id: string, path: string) => pondPath(id, `/files/download${pathQuery(path)}`),
  upload: (id: string, folder: string, file: File, onProgress?: (f: number) => void) =>
    upload<{ path: string; size: number }>(pondPath(id, `/files${pathQuery(folder)}`), file, onProgress),
  deleteFile: (id: string, path: string) => api.del<{ deleted: string }>(pondPath(id, `/files${pathQuery(path)}`)),
  wipe: (id: string) => api.post<{ wiped: boolean }>(pondPath(id, "/files/wipe")),
  /** The owner's message: 202 {turn_id, thread_id}; 409 paused or archived, 429 while it still answers. */
  talk: (id: string, message: string, thread_id: string | null) =>
    api.post<{ turn_id: string; thread_id: string }>(pondPath(id, "/runs"), thread_id ? { message, thread_id } : { message }),
  eventsPath: (id: string, turnId: string) => pondPath(id, `/runs/${encodeURIComponent(turnId)}/events`),
  stop: (id: string, turnId: string) => api.post<{ stopped: boolean }>(pondPath(id, `/runs/${encodeURIComponent(turnId)}/stop`)),
  threads: (id: string) => api.get<{ data: PondTalkThread[] }>(pondPath(id, "/threads")),
  thread: (id: string, threadId: string) => api.get<PondTalkThreadDetail>(pondPath(id, `/threads/${encodeURIComponent(threadId)}`)),
  /** Release 3.10: the files the agent handed over (newest 50) and what the viewer's Drive needs. */
  deliveries: (id: string) => api.get<{ deliveries: Delivery[]; drive: DriveState }>(pondPath(id, "/deliveries")),
  deliveryDownloadUrl: (deliveryId: string) => `/api/v2/pond/deliveries/${encodeURIComponent(deliveryId)}/download`,
  /** A PDF or MP4 of the agent's files, inline. */
  previewUrl: (id: string, path: string, delivery?: string) =>
    pondPath(id, `/files/preview${pathQuery(path)}${delivery ? `&delivery=${encodeURIComponent(delivery)}` : ""}`),
  /** Final review I1: the preview read inside the app (its cookie), as a Blob for a blob: frame. A home-screen app's
   *  new tab is a browser sheet without the app's sign-in, so the PDF never opens in a tab of its own. A refusal
   *  throws an ApiError (its words through errorText), as every call does. */
  previewBlob: async (id: string, path: string, delivery?: string): Promise<Blob> => {
    const url = pondApi.previewUrl(id, path, delivery);
    const resp = await fetch(url, { method: "GET", credentials: "same-origin", cache: "no-store" });
    if (!resp.ok) throw failure(resp.status, await resp.json().catch(() => ({})), url);
    return resp.blob();
  },
  /** Save to Google Drive (the tap, or Save it again): 202 {status: "saving"}; 409 in plain words. */
  saveDelivery: (deliveryId: string) => api.post<{ status: string }>(`/api/v2/pond/deliveries/${encodeURIComponent(deliveryId)}/save`),
  /** Add Studio (one tap, no card): the Studio agent. */
  addStudio: () => api.post<{ agent: PondAgent }>("/api/v2/pond/studio"),
};

/** Release 3.9 Task 10: a skill in full (GET /api/v2/pond/skills/{id}): its steps and files with their text. */
export interface PondSkillFile { path: string; text: string }
export interface PondSkillFull {
  id: string; name: string; version: number | string; description: string; body: string; files: PondSkillFile[];
  outside_sources: string[]; archived_at: string | null; change_note: string | null; changed_at: string | null; builtin: boolean;
  shipped?: boolean; badge?: string; attribution?: string; license?: string; for?: string[];
}
export interface PondSkillFields { name: string; description: string; body: string; files: PondSkillFile[] }
export interface PondSkillVersion {
  version: number; description: string; body: string; files: PondSkillFile[]; outside_sources: string[]; via: string;
  change_note: string | null; changed_at: string; changed_by_name: string | null;
}
/** One of the orchestrator's skills (GET /api/v2/pond/orchestrator/skills): build-an-agent first (always on), then the attached ones. */
export interface OrchSkill {
  skill_id: string; name: string | null; version: number | string | null; pin: number | null; description: string; missing: boolean;
  builtin: boolean; shipped?: boolean;
}
/** A SKILL.md or a skill's .zip read in (POST /skills/import): its fields, and what saving them would refuse. */
export interface SkillImport { skill: PondSkillFields; problem: string | null }

const skillPath = (id: string, rest = "") => `/api/v2/pond/skills/${encodeURIComponent(id)}${rest}`;
export const skillsApi = {
  list: () => api.get<{ skills: PondSkill[]; limit: { used: number; max: number } }>("/api/v2/pond/skills"),
  get: (id: string) => api.get<{ skill: PondSkillFull }>(skillPath(id)),
  create: (fields: PondSkillFields, via: "screen" | "import") => api.post<{ skill: PondSkillFull }>("/api/v2/pond/skills", { ...fields, via }),
  change: (id: string, base_version: number, fields: Partial<PondSkillFields>) =>
    api.put<{ skill: PondSkillFull }>(skillPath(id), { base_version, ...fields }),
  versions: (id: string) => api.get<{ versions: PondSkillVersion[] }>(skillPath(id, "/versions")),
  restore: (id: string, version: number) => api.post<{ skill: PondSkillFull }>(skillPath(id, "/restore"), { version }),
  archive: (id: string, archived: boolean) => api.post<{ skill: PondSkillFull }>(skillPath(id, "/archive"), { archived }),
  /** Read a pasted SKILL.md; nothing is saved. */
  importText: (text: string) => api.post<SkillImport>("/api/v2/pond/skills/import", { text }),
  /** Read an uploaded SKILL.md or .zip; nothing is saved. */
  importFile: (file: File) => upload<SkillImport>("/api/v2/pond/skills/import", file).done,
  orch: () => api.get<{ skills: OrchSkill[] }>("/api/v2/pond/orchestrator/skills"),
  setOrch: (skills: { skill_id: string; pin: number | null }[]) => api.put<{ skills: OrchSkill[] }>("/api/v2/pond/orchestrator/skills", { skills }),
  /** Release 3.10: switch a skill shipped with Pond on or off for this owner's orchestrator (build-an-agent is always on). */
  setOrchShipped: (name: string, on: boolean) =>
    api.put<{ ok: true }>(`/api/v2/pond/orchestrator/skills/shipped/${encodeURIComponent(name)}`, { on }),
};

/** Release 3.9 Task 10: approve or dismiss a card by its id and one-time nonce (the New agent sheet's Create). */
export const cardsApi = {
  approve: (id: string, nonce: string) =>
    api.post<{ ok: boolean } & Record<string, unknown>>(`/api/v2/proposals/${encodeURIComponent(id)}/approve`, { nonce }),
  dismiss: (id: string, nonce: string) => api.post(`/api/v2/proposals/${encodeURIComponent(id)}/dismiss`, { nonce }),
};

/** What to show for a failed call: the server's message (a string detail, or detail.message), else the fallback.
 *  Anything that is not an API error (offline, a cancelled passkey prompt) shows the fallback too. */
export const errorText = (e: unknown, fallback = "Something went wrong. Try again.") => {
  if (!(e instanceof ApiError)) return fallback;
  const d = e.detail;
  if (typeof d === "string" && d) return d;
  if (typeof d === "object" && d !== null && "message" in d) return String((d as { message: unknown }).message);
  return fallback;
};

/** A strict UUID, for ids taken from the address bar before they go anywhere near an API path. */
export const isUuid = (s: string | null | undefined): s is string =>
  !!s && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(s);

export function agentOf(p: { integration_id: string | null; profile_key: string | null }, integrations: Integration[]) {
  const integ = integrations.find((i) => i.id === p.integration_id);
  const agent = integ?.profiles.find((x) => x.profile_key === p.profile_key)?.display_name ?? p.profile_key ?? "the agent";
  return { agent, company: integ?.display_name ?? p.integration_id ?? "" };
}

/** The company an integration id belongs to, for agent rows that name only their integration. */
export const companyOf = (id: string | null | undefined, integrations: Integration[]) =>
  integrations.find((i) => i.id === id)?.display_name ?? id ?? "";

/** Where a document came from: the app, the orchestrator, an outside app through the connector (claude, chatgpt, other), or a
 * file attached in Chat and saved with Save to Documents (chat). */
export type DocSource = "app" | "loki" | "claude" | "chatgpt" | "other" | "chat";

/** A document as the list shows it: no body, a short snippet instead. */
export interface DocSummary {
  id: string; title: string; source: DocSource; untrusted: boolean; channel_id: string | null; version: number;
  created_at: string; updated_at: string; snippet?: string;
  /** Release 3.4: the document's venture tag (an owner sets it), and `shared` for an owner's document a member reads. */
  venture_id?: string | null; shared?: boolean;
}

export interface OutlineEntry { index: number; level: number; title: string }

export interface Doc extends DocSummary {
  body: string; outline?: OutlineEntry[];
  /** Only on create: the person's documents with a near-identical title. */
  similar?: { id: string; title: string; version: number }[];
}

/** One saved version: metadata only in the list; GET /versions/{v} adds the body. */
export interface DocVersion { version: number; title: string; source: DocSource; created_at: string; body?: string }

/** A 409 from a save or "Written by me": the document moved on; this is what it holds now. */
export interface DocConflict { current_version: number; title: string; body: string }

export type ConnApp = "claude" | "chatgpt" | "other";

export interface Connection {
  id: string; client_name: string; app: ConnApp; created_at: string; last_used_at: string | null; revoked_at: string | null;
}

export interface PendingRequest {
  id: string; client_name: string; short_code: string; app: ConnApp; redirect_host: string | null; created_at: string;
  /** Seconds left when the server answered. */
  expires_in: number; consent_path: string; tools: string[];
}

/** The 409 for a request already answered: how and when (server time). */
export interface DecidedRequest { message: string; status: "approved" | "denied" | null; decided_at: string | null }

// ---------- Chat (release 2.1): the owner with Claude and ChatGPT on their own sign-ins ----------

export type ChatEngine = "claude" | "chatgpt";

/** A null model means the default from /engines. `preview` is in the list only. */
export interface ChatConversation {
  id: string; title: string; model_claude: string | null; model_chatgpt: string | null; last_engine: ChatEngine | null;
  notice: string | null; archived: boolean; generating: boolean; created_at: string; updated_at: string; preview?: string | null;
  /** Release 3.7: the venture this conversation is for (its tags give a shared agent's card that venture). */
  venture_id?: string | null;
}

/** A file attached in Chat (release 3.1). Never its text. `summary` is what the engines got ("12 pages", "3 sheets,
 * 420 rows", "1920×1080", "Couldn't read: password protected"). `removed`: Remove file deleted the original. */
export type AttachmentKind = "pdf" | "docx" | "txt" | "md" | "csv" | "xlsx" | "png" | "jpg";
export interface ChatAttachment {
  id: string; conversation_id: string; message_id: string | null; name: string; kind: AttachmentKind; mime: string;
  size: number; sha256: string; pages: number | null; rows: number | null; width: number | null; height: number | null;
  status: "read" | "unreadable" | "cut"; error: string | null; summary: string; removed: boolean;
  original_deleted_at: string | null; created_at: string;
}

/** Send state of an agent (Task 4's send_state, short form). */
export interface CanSend {
  ok: boolean; code: "not_enabled" | "unreachable" | "contract" | "cap" | "busy" | null; reason: string | null;
  sent_today: number; cap: number; busy_since: string | null;
}

/** What one of the owner's tags did (release 3.1, spec 15.6). */
export interface Dispatched {
  agent: string; tag: string; integration_id?: string; profile_key?: string;
  kind: "sent" | "card" | "refused" | "asked";
  task_id?: string; request?: string; title?: string; card_id?: string; batch_id?: string; effect?: string;
  reason?: string; can_send?: CanSend; waiting?: string | null; thread_id?: string; link?: string; cut?: number;
  /** Release 3.7: the agent session this tag started (round 1). */
  session_id?: string;
}

/** A tag inside a message that is not the owner's: a chip that only prefills their composer. */
export interface InertTag { tag: string; name: string; prefill: string }

/** Release 3.7: "session" is a round marker or a session note, written by the app (never routed). */
export type ChatRole = "owner" | ChatEngine | "agent" | "loki" | "session";

export interface ChatMessage {
  id: string; role: ChatRole; label: string; model: string | null; text: string;
  status: "done" | "generating" | "stopped" | "error"; error: string | null;
  error_kind: "signed_out" | "limit" | "timeout" | "failed" | null; handoff_depth: number; created_at: string;
  /** How many characters Send to the orchestrator would leave out (the orchestrator's question limit); 0 when the whole reply fits. For a
   * The owner message that asked the orchestrator: how much of their question was left out. */
  loki_cut?: number;
  attachments?: ChatAttachment[];
  /** Release 3.1 tags: who it is from, whether it is outside text, and the inert tag chips in it. */
  speaker?: string; untrusted?: boolean; inert_tags?: InertTag[];
  /** The owner's messages. */
  tainted_by?: string[]; taint_detail?: string[]; dispatched?: Dispatched[];
  /** An agent's reply (always AGENT-REPORTED) and its board link. */
  agent?: { integration_id: string; profile_key: string; name: string }; task_id?: string | null;
  agent_event?: "replied" | "stuck" | null; trust_label?: TrustLabel; link?: string | null;
  /** The orchestrator's answer to an @orchestrator question. */
  loki?: {
    thread_id: string | null; turn_id: string | null; citations: Citation[]; invalid_citations: string[];
    cards: { card_id: string; title: string; kind: string }[]; notices: string[]; engine_notice: string | null; link: string | null;
    /** The model that answered (e.g. claude-opus-5-5), for "the orchestrator · Claude Opus 5.5". */
    model?: string | null;
  };
  /** Release 3.7: an agent's reply to a session round ({session_id, round}); a session note's meta (role "session");
   * a session's wrap-up on an orchestrator message ({session_id, kind: "wrapup", steps}). */
  session?: SessionNoteMeta | { session_id: string; round: number } | { session_id: string; kind: "wrapup"; steps: SessionStep[] };
}

/** Open text: exactly what the engines read from a file (JSON, shown as plain text). */
export interface AttachmentText { id: string; name: string; kind: AttachmentKind; status: string; summary: string; cut: boolean; text: string }

export interface ChatThread {
  conversation: ChatConversation; messages: ChatMessage[]; generating: boolean; notice?: string | null;
  pending_attachments?: ChatAttachment[]; cards?: Record<string, Proposal>; pending_quotes?: { kind: string; id: string }[];
  /** Release 3.7: the active ventures for the header picker, and whether any agent is in two or more (else no picker). */
  venture_options?: VentureOption[]; shared_agents?: boolean;
  /** Release 3.7: the conversation's latest agent session (null: none). */
  session?: ChatSession | null;
}

export interface ChatQuote { kind: "message" | "attachment"; id: string; source: string; taint: string[]; text: string }

export interface ChatStorage {
  used: number; cap: number; files: number; conversations?: { id: string; title: string; used: number; files: number }[];
}

/** One check behind the Can send chip (send_state, fixed order: enabled, reachable, contract, cap, busy). */
export interface SendCheck { key: "enabled" | "reachable" | "contract" | "cap" | "busy"; ok: boolean; text: string }

/** The full send_state on the board: the chip, its reasons, and whether the gate refuses outright. */
export interface BoardCanSend extends CanSend {
  gate_open?: boolean; checks?: SendCheck[]; busy_task?: { task_id: string; title: string } | null;
}

/** The four stages of an item (spec 15.3), kept apart: planned, delivered (app record), reported (agent), confirmed. */
export interface Stages {
  /** `label` per stage from the server: Planned is OWNER-CONFIRMED only for the owner's word (a card, a plan, a Chat tag);
   * the orchestrator's own card-less fixed request is VERIFIED. Missing on an older server. */
  planned: { done: boolean; at: string | null; label?: TrustLabel };
  delivered: { done: boolean | null; at: string | null; reason: string | null; label?: TrustLabel };
  reported: { done: boolean; at: string | null; status: string | null; label?: TrustLabel };
  confirmed: { done: boolean; at: string | null; label?: TrustLabel };
}

export type By = "agent" | "owner" | "app" | null;

/** An instruction on Working on. `reply_excerpt_untrusted` is the agent's own words: plain text only. */
export interface BoardInstruction {
  task_id: string; title: string; from: "loki" | "plan" | "app" | "chat"; card: boolean; created_at: string | null;
  sent_at: string | null; delivered: boolean | null; delivered_reason: string | null; replied_at: string | null;
  state: "queued" | "sent" | "replied" | "done" | "stuck" | "failed"; by: By; label: TrustLabel; line: string | null;
  reply_excerpt_untrusted: string | null; confirmed_at: string | null; nudges: number; thread_id: string | null;
  session_id: string | null; snoozed_until: string | null; stages: Stages;
  /** Release 3.4: a member's board only: the owner who asked (a member's items carry no thread, session or snooze). */
  asked_by?: string | null;
}

export interface BoardPlanItem {
  n: number; text: string; status: "open" | "done" | "in_progress" | "blocked"; by: By; at: string | null;
  confirmed_at: string | null; label: TrustLabel; line: string | null; stages: Stages;
}

export interface BoardPlan {
  task_id: string; date: string | null; title: string; created_at: string | null; sent_at: string | null;
  delivered: boolean | null; delivered_reason: string | null; replied_at: string | null; thread_id: string | null;
  session_id: string | null; total: number; done: number; confirmed: number; reported_done: number; blocked: number;
  not_delivered: number; items: BoardPlanItem[]; snoozed_until?: string | null;
  asked_by?: string | null;  // Release 3.4: a member's board only
}

export interface BoardStuck {
  task_id: string; title: string; from: BoardInstruction["from"]; card?: boolean; since: string | null; nudges: number; reason: string;
  by: By; label: TrustLabel; delivered: boolean | null; sent_at: string | null; snoozed_until: string | null;
  thread_id: string | null; session_id: string | null; stages: Stages;
  asked_by?: string | null;  // Release 3.4: a member's board only
}

/** A webhook agent's latest Test connection (Release 3.3 Task 10/11). `failure` is the server's reason; the bot's
 * reply text is never part of it. */
export interface WebhookContinuity {
  passed: boolean; passed_at: string | null; state: "running" | "passed" | "failed" | null; rounds: number;
  round: number | null; last_at: string | null; failure: string | null; config_changed: boolean;
  /** While running: when the round's 10 minutes end, by the server's own count (from delivery, else from queued). */
  deadline?: string | null;
}

/** A webhook agent's extra board fields; never the URL, a header or a secret. */
export interface BoardWebhook {
  continuity: WebhookContinuity; reply_public: boolean; refused: { title: string; text: string } | null;
}

export interface BoardAgent {
  integration_id: string; profile_key: string; name: string; company: string; runtime_kind: string;
  /** Release 3.3: `planner` for the one weekly planner (the planner); null otherwise. */
  role?: string | null;
  /** Release 3.3: set only for a `webhook` agent (the webhook agent). */
  webhook?: BoardWebhook | null;
  /** Release 3.9: set only for an agent that lives in Pond (its id and status). */
  pond?: { agent_id: string; status: PondStatus } | null;
  online: { state: string; label: string; checked: string | null };
  can_send: BoardCanSend;
  authorized: { free_requests?: string[]; acts_by_card?: boolean; plan_today: "approved" | "waiting" | "skipped" | "none";
    plan_at: string | null; paused: boolean; text: string };
  /** The full board only (the @ menu reads the indicators). */
  working_on?: BoardInstruction[]; plan_today?: BoardPlan | null; stuck?: BoardStuck[];
  /** Earlier plans (last 7 days) with items an agent reports done that the owner has not confirmed. */
  plans_open?: BoardPlan[];
  last_update?: { at: string | null; excerpt_untrusted: string | null; task_id: string | null; label: TrustLabel;
    status_check?: boolean; waiting_since?: string | null };
  done_week?: { task_id: string; n: number | null; title: string; by: By; at: string | null; label: TrustLabel; line: string | null }[];
}

export interface Board {
  now: string; labels?: TrustLabel[];
  /** Release 3.4: set when an owner's mine=1 hides everything because no ventures are saved. */
  mine_hint?: string | null;
  counts: { agents: number; online: number; can_send: number; plans_approved: number };
  agents: BoardAgent[];
}

export interface ChatEngines {
  /** `needs_sign_in`: a token is stored but Claude rejected it on the last reply (expired or revoked). */
  claude: { signed_in: boolean; needs_sign_in?: boolean; models: string[]; default: string | null; images?: boolean };
  /** `tools: false`: ChatGPT is talk only on this server. */
  chatgpt: { signed_in: boolean; models: string[]; default: string | null; tools: boolean; version_ok: boolean; images?: boolean };
}

export const ENGINE_NAME: Record<ChatEngine, string> = { claude: "Claude", chatgpt: "ChatGPT" };

/** "claude-opus-5-5" -> "Opus 5.5", "gpt-6.1-sol" -> "GPT-6.1-sol"; anything else as it is. */
export function modelName(id: string | null | undefined): string {
  if (!id) return "";
  const c = /^claude-([a-z]+)-(\d+)(?:-(\d+))?(?:-.*)?$/i.exec(id);
  if (c) return `${c[1][0].toUpperCase()}${c[1].slice(1)} ${c[2]}${c[3] ? `.${c[3]}` : ""}`;
  if (/^gpt-/i.test(id)) return `GPT-${id.slice(4)}`;
  return id;
}

// Release 3: phone push, mail, automations (Settings and the Mail tab).
export interface PushPrefs {
  quiet_start: string; quiet_end: string; kinds: Record<string, boolean>; muted_until: string | null;
}

/** A mail account as the server shows it: never the password. */
export interface MailAccount {
  id: string; address: string; provider: string; provider_label: string; imap_host: string; imap_port: number;
  smtp_host: string; smtp_port: number; smtp_security: "ssl" | "starttls"; username: string; created_at: string;
  last_sync_at: string | null; last_error: string | null; note: string | null;
}
export interface MailPreset {
  provider: string; label: string; imap_host: string | null; imap_port: number | null; smtp_host: string | null;
  smtp_port: number | null; smtp_security: string | null; note: string | null;
}
export interface MailTest { imap: "ok" | "error"; imap_detail: string | null; smtp: "ok" | "error"; smtp_detail: string | null; note: string | null }

/** Subjects, names, snippets and bodies come from email: untrusted text, always rendered as plain text. */
export interface NeedsReply {
  account_id: string; account_address: string; thread_key: string; subject: string | null; from_addr: string;
  from_name: string | null; vip: boolean; snippet: string | null; has_attachments: boolean; message_count: number;
  last_from_other_at: string | null; age_s: number; untrusted: true;
}
export interface MailMessage {
  id: number; folder: "inbox" | "sent"; message_id: string | null; from_addr: string; from_name: string | null;
  to_addrs: string[]; cc_addrs: string[]; subject: string | null; sent_at: string | null; body_text: string | null;
  attachments: { name: string; size: number }[]; is_bulk: boolean; from_me: boolean; vip: boolean; from_me_unconfirmed?: boolean;
}
export interface MailThread {
  account_id: string; account_address: string; thread_key: string; subject: string | null; needs_reply: boolean;
  no_reply_needed: boolean; last_from_other_at: string | null; last_from_me_at: string | null; untrusted: true;
  messages: MailMessage[];
  /** Release 3.4 "Save as lead?": the person this thread offers as a lead, or null. Every field is mail-derived. */
  lead_candidate?: LeadCandidate | null;
}
export interface LeadCandidate {
  email: string; name_hint: string | null; company_hint: string | null; venture: { id: string; title: string };
}

export type AutomationName = "morning_plan" | "evening_report" | "weekly_review";
export interface Automation {
  name: AutomationName; label: string; at: string; cutoff: string; paused: boolean;
  last_run: {
    run_date: string; status: string; started_at: string | null; finished_at: string | null;
    /** Release 3.5: today's morning plan failed and may be tried once more before 12:00 (POST /api/v2/automations/rerun). */
    can_rerun?: boolean;
  } | null;
}
export interface PlaybookRow {
  agent_key: string; integration_id: string; profile_key: string; agent: string;
  active: { id: string; version: number; text: string; approved_at: string | null } | null;
  pending: { id: string; card_id: string; created_at: string }[]; versions: number[];
}

// --- the Review screen (Week), release 3.3 ----------------------------------------------------------------------

export type Metric = "delivered" | "replied" | "confirmed" | "emails_sent" | "needs_reply";
export type WeekStage = "planned" | "not delivered" | "delivered" | "reported" | "confirmed";
export interface WeekCard { id: string; status: Proposal["status"]; expires_at: string; decided_at: string | null }
export interface WeekSummary {
  week_start: string; drafted_by: "planner" | "loki" | null; has_card: boolean; stored: boolean;
  scorecard_doc_id: string | null; card: WeekCard | null;
}
export interface WeekVenture {
  venture_id: string; title: string; agents: string[]; addresses: string[]; mail_accounts: number;
  /** null: nothing is mapped for that count (shown as "—"). */
  metrics: Record<Metric, number | null>; labels: Record<Metric, TrustLabel>;
  /** `text` is "(text left out: …)" when the item holds contact details or an amount. */
  /** `label` is null for a planned item (no chip: OWNER-CONFIRMED on this screen means confirmed done). */
  items: { n: number; text: string; stage: WeekStage; label: TrustLabel | null; line: string }[];
}
export interface WeekAssessment {
  drafted_by: "planner" | "loki"; /** Untrusted model or agent text: shown as plain text only. */ text_untrusted: string;
  label: "AGENT-REPORTED" | "ORCHESTRATOR"; turn_id: string; at: string; thread_id: string | null; reason: string | null;
}
export interface WeekShared { agent: string; agent_key: string; delivered: number; replied: number; confirmed: number }
export interface WeekView {
  week_start: string; live: boolean;
  /** `shared` (Release 3.7, owners only): a shared agent's tasks with no venture this week, in no venture's counts. */
  scorecard: { until: string; ventures: WeekVenture[]; unmapped: { agents: string[]; addresses: number };
    shared?: WeekShared[] } | null;
  assessment: WeekAssessment | null; drafted_by: "planner" | "loki" | null;
  next_plan: { venture_id: string; venture: string; version: number; source: string; approved_at: string | null; items: { n: number; text: string }[] }[];
  card: WeekCard | null; thread_id: string | null; scorecard_doc_id: string | null; notes_doc_id: string | null;
  notes: { id: string; title: string; updated_at: string | null; excerpt: string } | null;
}

/** Release 3.3: Settings → Ventures (GET /api/v2/ventures). A read-only user gets `can_edit: false`, no addresses
 * (each venture's `mail_addresses` is empty, `mail_accounts` keeps the count) and no owner accounts. */
/** Release 3.4 (Settings → Connections → Outside services): one catalog connector as GET /api/v2/connect shows it.
 * The key itself never comes back: only its last four characters, as the server sends them. */
export interface ConnectorAction { name: string; effect: string; offered: boolean }
export interface ConnectorStatus {
  id: string; name: string; runs_it: string; reads: string; actions: ConnectorAction[]; hosts?: string[];
  connected: boolean; last4: string | null; connected_at: string | null; calls_today: number; cap: number;
  /** Apollo's own usage figure from its last reply, or null when it sent none. */
  usage: string | null;
}

export interface Venture {
  id: string; slug: string; title: string; position: number; agent_keys: string[]; mail_addresses: string[];
  mail_accounts: number; archived_at: string | null; created_at: string; updated_at: string;
}
export interface VenturesView {
  ventures: Venture[]; archived: Venture[]; agents: { agent_key: string; agent: string }[]; addresses: string[];
  can_edit: boolean; unmapped: { agents: string[]; addresses: string[] };
}

// --- Leads (release 3.4, spec 18.1) ------------------------------------------------------------------------------

export type LeadStatus = "active" | "won" | "lost" | "parked";
export type LeadSource = "mail" | "apollo" | "owner";
/** GET /api/v2/leads rows. Name, company and next step may come from mail or Apollo: plain text only. `email` is sent
 * to owners only. `saved_by` is not sent by this server yet; the Source column shows it when it is. */
export interface Lead {
  id: string; name: string; company: string; venture: { id: string; title: string } | null; source: LeadSource;
  next_step: string; status: LeadStatus; pending: boolean;
  last_contact: { at: string; by: "mail" | "agent"; label: "VERIFIED" | "AGENT-REPORTED" } | null;
  days_since_contact: number; created_at: string; email?: string | null; saved_by?: string | null;
}
export interface LeadsList { leads: Lead[]; mine_hint: string | null }
export interface MyVentures { venture_ids: string[]; ventures: { id: string; slug: string; title: string }[]; can_edit: boolean }

// --- Ideas (release 3.4, spec 18.2) ------------------------------------------------------------------------------

export type IdeaKind = "money" | "webapp";
export type IdeaStatus = "active" | "parked" | "done";
/** GET /api/v2/ideas rows. Title and next step may have been saved by the orchestrator from outside text: plain text only. A member
 * gets the confirmed ideas of their ventures only; the outside-hosted account gets no `document_id`. `parked_note` is
 * set only while an idea the app parked is still untouched since. */
export interface Idea {
  id: string; title: string; kind: IdeaKind; kind_label: string; next_step: string; venture: { id: string; title: string } | null;
  status: IdeaStatus; parked_by: "app" | "owner" | null; parked_note: string | null; pending: boolean; touched_at: string;
  days_untouched: number; created_at: string; document_id?: string | null;
}
export interface IdeasList { ideas: Idea[]; mine_hint: string | null }

// --- Release 3.8: Calendar (each person's own Google Calendar; owners pick which agents may see theirs) -----------
export type { CalEvent, CalStatus } from "./calendarText.ts";

/** GET /api/v2/calendar/status. Never the client secret; an owner sees the client id's last 6 characters. */
export interface CalendarStatus {
  app_configured: boolean; connected: boolean; status: "ok" | "reconnect" | null; google_email: string | null;
  calendars: string[]; last_synced_at: string | null; redirect_uri: string; can_configure: boolean; client_id_hint: string | null;
  /** Release 3.10: owners only (a member's status has no `drive`). `status` is the connection's, null when Drive was
   * never granted. */
  drive?: { connected: boolean; status: "ok" | "reconnect" | null };
}
export interface CalendarEvents { events: CalEvent[]; status: CalStatus; last_synced_at?: string | null }
export interface CalendarAdded { ok: true; existing: boolean; event: CalEvent & { google_id: string } }
export interface CalendarItem { id: string; name: string; primary: boolean; chosen: boolean }
export interface CalendarAgent { integration_id: string; profile_key: string; agent: string; company: string; access: "off" | "read"; outside: boolean }

const CAL = "/api/v2/calendar";
/** Every Calendar route (Release 3.8 Tasks 1-3). */
export const calendarApi = {
  status: () => api.get<CalendarStatus>(`${CAL}/status`),
  /** Owner only, behind the passkey (401 step_up_required). */
  setApp: (client_id: string, client_secret: string) =>
    api.put<{ ok: true; client_id_hint: string; reconnect_all: number; message?: string }>(`${CAL}/google/app`,
      { client_id, client_secret }),
  /** Google's consent URL; the browser goes there and comes back to #calendar?connected=1 or ?calendar_error=<code>. */
  connect: (drive = false) => api.post<{ url: string }>(`${CAL}/google/connect`, drive ? { drive: true } : undefined),
  disconnect: () => api.del<{ ok: true; disconnected: boolean }>(`${CAL}/connection`),
  events: (from: string, days: number) =>
    api.get<CalendarEvents>(`${CAL}/events?from=${encodeURIComponent(from)}&days=${Math.max(1, Math.min(42, Math.round(days)))}`),
  add: (body: Record<string, unknown>) => api.post<CalendarAdded>(`${CAL}/events`, body),
  calendars: () => api.get<{ calendars: CalendarItem[]; chosen: string[] }>(`${CAL}/calendars`),
  choose: (ids: string[]) => api.put<{ ok: true; ids: string[] }>(`${CAL}/calendars`, { ids }),
  agents: () => api.get<{ agents: CalendarAgent[] }>(`${CAL}/agents`),
  /** Owner only. An agent hosted outside Pond: 409 {confirm_required, message} without confirm, then the passkey. */
  setAgent: (a: { integration_id: string; profile_key: string }, access: "off" | "read", confirm = false) =>
    api.put<{ access: string; name: string }>(`${CAL}/agents/${encodeURIComponent(a.integration_id)}/${encodeURIComponent(a.profile_key)}`,
      { access, confirm }),
};

// --- Release 3.10: a venture's brand note and logo (Settings → Ventures → <venture> → Brand, owners only) ----------
/** GET/PUT /api/v2/ventures/{id}/brand. `written_by` is the owner name setting or the agent's name (null with no note);
 * `outside`: the note came from an agent (a card) and marks what is made from it; `agent`: the venture's main agent
 * now. */
export interface BrandNote {
  text: string; written_by: string | null; outside: boolean; updated_at: string | null; stale: boolean; agent: string | null;
  logo: { size: number; mime: string } | null;
}
const brandPath = (id: string, rest = "") => `/api/v2/ventures/${encodeURIComponent(id)}/brand${rest}`;
export const brandApi = {
  get: (ventureId: string) => api.get<BrandNote>(brandPath(ventureId)),
  /** The owner's own words: saved directly, no card; it clears an agent's outside mark. */
  save: (ventureId: string, text: string) => api.put<BrandNote>(brandPath(ventureId), { text }),
  logoUrl: (ventureId: string) => brandPath(ventureId, "/logo"),
  uploadLogo: (ventureId: string, file: File) => upload<{ logo: { size: number; mime: string } }>(brandPath(ventureId, "/logo"), file).done,
  removeLogo: (ventureId: string) => api.del<{ logo: null }>(brandPath(ventureId, "/logo")),
};
