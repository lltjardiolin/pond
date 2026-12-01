// Release 3.10 Task 11: the words of Settings → Skills (shipped skills), Settings → Google (the Drive row) and a
// venture's Brand page, and their small pure helpers. Pure: `node scripts/check-studio.ts` checks every string here,
// and that none of them says a word the owner never needs to know (BANNED_STUDIO, and pondText's BANNED).
import { orchName } from "./orchestrator.ts";

/** Words the Studio's screens never show (spec "It must stay easy"). A shipped skill's attribution line is the one
 * exception: it names its source. */
export const BANNED_STUDIO = ["image", "scope", "OAuth", "pptxgenjs", "Remotion"];

// --- Settings → Skills ----------------------------------------------------------------------------------------------

export const SHIPPED_BADGE = "Shipped with Pond";
export const SHIPPED_HIDDEN = "Hidden by a skill shipped with Pond: rename it.";
export const ALWAYS_ON = "Always on";
export const SHIPPED_NOTE = "Read only: Pond keeps it up to date.";

/** Who a shipped skill is for, from its `for` list. */
export function forLine(who: readonly string[] | undefined): string {
  const loki = !!who?.includes("loki");
  const agents = !!who?.includes("agents");
  if (loki && agents) return `For ${orchName()} and Pond agents`;
  if (loki) return `For ${orchName()}`;
  if (agents) return "For Pond agents";
  return "";
}

/** A skill's version as shown: a database skill's number, or a shipped skill's own label ("3.10.0"); none is "". */
export function versionText(v: number | string | null | undefined): string {
  if (v === null || v === undefined) return "";
  const s = String(v).trim();
  return s ? `Version ${s}` : "";
}

/** The orchestrator's switch line for a shipped skill. */
export const orchSwitchSaid = (name: string, on: boolean) =>
  (on ? `${orchName()} uses ${name} now.` : `${orchName()} no longer uses ${name}.`);

// --- Settings → Google ----------------------------------------------------------------------------------------------

export const GOOGLE_LABEL = "Google";
export const GOOGLE_LEAD = "Your Google Calendar and Drive. Pond adds nothing to your calendar without your tap, and saves only files it made into a Pond folder in your Drive.";
export const DRIVE_ROW = "Lets Pond save files it made into a Pond folder in your Drive. Pond sees nothing else in your Drive.";
export const DRIVE_CONNECT = "Connect again to allow Drive";
export const DRIVE_DENIED = "Google did not grant Drive access; tap Connect again and allow Drive";

/** The Drive row's state line (an owner's status `drive`). */
export function driveLine(s: { connected: boolean; status: string | null }): string {
  if (s.connected) return "Drive connected";
  if (s.status === "reconnect") return "Google access ended. Connect again";
  return "Drive not connected";
}

// --- Settings → Ventures → <venture> → Brand ------------------------------------------------------------------------

export const NOTE_MAX = 4000;
export const LOGO_MAX = 2 * 1024 * 1024;
export const STALE_DAYS = 90;
export const BRAND_LABEL = "Brand";
export const brandLead = () =>
  `The brand ${orchName()} and the Studio use for this venture: voice, colours, fonts and a tagline. Owners only.`;
/** Final review I2: a Studio that used an agent's note keeps its files waiting until they are cleared (the workspace
 * mark), so the Brand page says so and the agent page has "Clear its files" next to FILES_WAIT. */
export const SAVE_AS_YOURS = "Save it as yours to use it without a tap. If the Studio used it, also clear its files.";
export const NOTE_SAVED = "Saved as your brand note.";
export const NOTE_EMPTY = "No brand note yet.";
export const LOGO_NONE = "No logo yet. PNG or JPG, at most 2 MB.";
export const LOGO_SAVED = "Logo saved.";
export const LOGO_REMOVED = "Logo removed.";
export const REMOVE_LOGO_TITLE = "Remove the logo?";
export const REMOVE_LOGO_BODY = "New decks and files for this venture will have no logo until you upload one again.";

const DAY_MS = 86_400_000;

/** Whether a note last saved at `updated_at` is stale at `now`: more than 90 days old. No note is never stale. */
export function brandStale(updated_at: string | null | undefined, now: Date | number = Date.now()): boolean {
  if (!updated_at) return false;
  const at = new Date(updated_at).getTime();
  if (Number.isNaN(at)) return false;
  return (typeof now === "number" ? now : now.getTime()) - at > STALE_DAYS * DAY_MS;
}

/** Who wrote the note: the owner's own words, or an agent's answer kept from a card (outside text). */
export function brandWrittenBy(note: { outside: boolean; written_by: string | null }): string {
  if (!note.outside) return "Written by you";
  return `From ${note.written_by || "the venture's agent"}: outside text`;
}

/** The stale line, naming the venture's agent. */
export const staleLine = (agent: string | null) => `May be stale: ask ${agent || "the venture's agent"} again`;

/** The one hint under the note: how to get the brand from the venture's agent. */
export function brandHint(agent: string | null, venture: string): string {
  if (!agent) return `${venture} has no agent to ask. Write the brand note here.`;
  return `${orchName()} can ask ${agent} for the brand: say 'ask ${agent} for the brand'`;
}

/** What is wrong with a picked logo file, before it is sent (the server checks again by its bytes). */
export function logoProblem(file: { size: number; type: string }): string | null {
  if (file.size > LOGO_MAX) return "The logo is at most 2 MB.";
  if (file.type !== "image/png" && file.type !== "image/jpeg") return "Use a PNG or JPG.";
  return null;
}

/** "1,234 of 4,000": the note's length against its limit. */
export function noteCount(text: string | number): string {
  const n = typeof text === "number" ? text : text.length;
  return `${n.toLocaleString("en-US")} of ${NOTE_MAX.toLocaleString("en-US")}`;
}

/** A logo's size as shown ("312 KB", "1.4 MB"). */
export function logoSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

// --- Release 3.10 Task 12: files the agents hand over (the agent page, Talk, Tasks, the Inbox, Catch-up) ----------

export type DeliveryKind = "deck" | "document" | "pdf" | "video";
export type DeliveryStatus = "ready" | "saving" | "saved" | "failed";
/** The viewer's Drive: "ok" (connected with Drive), "connect" (no connection or none with Drive), "reconnect". */
export type DriveState = "ok" | "connect" | "reconnect";
export type DeliveryAction = "save" | "again" | "connect" | null;

export const STUDIO_NOT_SET_UP = "Studio not set up yet";
export const ADD_STUDIO = "Add Studio";
export const addStudioHint = () => `Makes decks, documents and videos from ${orchName()}'s briefs or yours`;
export const ADDING_STUDIO = "Adding…";
export const WAIT_TAP = "Made with outside text: tap to save it";
export const SAVING_LINE = "saving to your Drive…";
/** Last round (A2): an unmarked file not yet being saved (status ready): its own words and the Save button, never
 * "saving" (after a restart nothing may be saving it). */
export const WAITING_LINE = "waiting to save to your Drive";
export const SAVED_LINE = "saved";
export const CONNECT = "Connect Drive to save";
export const RECONNECT = "Google access ended. Connect again";
export const SAVE_TO_DRIVE = "Save to Google Drive";
/** The tap button's label after a failed save. A failure's own words never say it (it is shown once). */
export const SAVE_AGAIN = "Save it again";
export const DOWNLOAD = "Download";
export const PREVIEW = "Preview";
export const HIDE_PREVIEW = "Hide preview";
/** Final review I1: the PDF preview opens inside the app (a home-screen app's own tab has no sign-in). */
export const CLOSE_PREVIEW = "Close";
export const PREVIEW_LOADING = "Opening…";
export const PREVIEW_FAILED = "Couldn't open the file. Download it instead.";
export const OPEN_IN_DRIVE = "Open in Drive";
export const OPEN_GOOGLE = "Open Settings → Google";
export const HANDED_OVER = "Handed over";
export const ITS_FILES = "Its files";
export const SAVE_STARTED = "Saving to your Drive…";
/** The agent page while outside text is in the agent's files (pond_workspace_marks; a wipe clears it). */
export const FILES_WAIT = "Files from this agent wait for your tap until you clear its files.";
/** Follow-up 2: another agent's words in the agent's own instructions or skills keep its files waiting, whatever
 * its files hold; saving them as the owner's own ends that wait. */
export const INSTRUCTIONS_FROM_AGENT = "Its instructions came partly from another agent: save them as yours on this page to stop the wait.";
export const skillFromAgent = (name: string) =>
  `The skill ${name} came partly from another agent: save it as yours in Settings → Skills to stop the wait.`;
export const SKILL_FROM_AGENT = "Parts of this skill came from another agent: files made with it wait for your tap until you save it as yours (its steps and files).";
/** Follow-up 3 (N4): a record's mark origins in plain words. */
const ORIGIN_NAMES: Record<string, string> = {
  email: "email", apollo: "Apollo", calendar: "your calendar", sandbox: "an agent's files", brand: "a brand answer",
};
export function originWords(origins: string[]): string {
  const w = [...new Set(origins.map((o) => ORIGIN_NAMES[o] ?? "outside text"))];
  return w.length <= 1 ? (w[0] ?? "outside text") : `${w.slice(0, -1).join(", ")} or ${w[w.length - 1]}`;
}
export const skillMarked = (name: string, origins: string[]) =>
  `Files made with the skill ${name} wait for your tap: it was written after reading ${originWords(origins)}. Detach it, or write a new skill, to stop the wait.`;
export const instructionsMarked = (origins: string[]) =>
  `Files it makes wait for your tap: its instructions were written after reading ${originWords(origins)}. Restore a version from before that, or make a new agent, to stop the wait.`;
/** The skill page, when the skill has mark origins. */
export const SKILL_ORIGIN_WAIT = "Studio files made with this skill wait for your tap.";
/** Follow-up 3 (N5): "Save as yours" shows the instructions first. */
export const MINE_TITLE = "Save these instructions as yours?";
export const MINE_BODY = "Read them first. Once they are yours, files made with them no longer wait for your tap.";
/** Last round (M-1): the confirm's words while the instructions also carry a mark origin, which saving them as
 * the owner's own does not clear. */
export const mineBody = (origins: string[]) => origins.length === 0 ? MINE_BODY
  : `Read them first. They were also written after reading ${originWords(origins)}, so files made with them still wait for your tap.`;
/** Last round (I-1): the mark origins of a record that keep a Studio's files waiting ("sandbox", the agent's own
 * files, does not). */
export const waitOrigins = (outside: string[] | null | undefined) =>
  [...new Set((outside ?? []).map((l) => l.trim().toLowerCase().split(":")[0])
    .filter((o) => ["email", "apollo", "calendar", "brand"].includes(o)))];
export const THESE_ARE_MINE = "These are mine";
export const SAVE_THEM_AS_YOURS = "Save as yours";
/** A record's labels that are not a mark origin (sandbox.from_agents): another agent's words, the tracker... */
export const fromAgents = (outside: string[] | null | undefined) =>
  (outside ?? []).filter((l) => !/^(email|apollo|calendar|sandbox|brand)(:|$)/i.test(l.trim()));
/** Next to FILES_WAIT: opens the Wipe confirm (passkey). */
export const CLEAR_ITS_FILES = "Clear its files";
/** The one failure line when the server gave no words. */
export const SAVE_FAILED = "The save did not finish.";

const EXTENSIONS: Record<DeliveryKind, string> = { deck: ".pptx", document: ".docx", pdf: ".pdf", video: ".mp4" };
const KIND_LABELS: Record<DeliveryKind, string> = { deck: "Deck", document: "Document", pdf: "PDF", video: "Video" };

/** "Deck", "Document", "PDF", "Video" (an unknown kind: "File"). */
export const kindLabel = (kind: string): string => KIND_LABELS[kind as DeliveryKind] ?? "File";

/** The name a delivery is shown and saved under: "<title>.<ext>". The title is agent text: shown as plain text. */
export const fileName = (title: string, kind: string): string => `${title}${EXTENSIONS[kind as DeliveryKind] ?? ""}`;

/** Whether the delivery opens inline here (PDF and MP4 only; everything else downloads). */
export const canPreview = (kind: string): boolean => kind === "pdf" || kind === "video";

export interface DeliveryState {
  title: string; kind: string; status: string; marked: boolean; error?: string | null; can_save: boolean;
  /** The viewer's Drive; left out, it is taken as connected. */
  drive?: DriveState | null;
  /** Whether the delivery is the viewer's own (only its owner saves it); left out, it is. */
  mine?: boolean;
}

/** What Drive needs before a save, or null when it is connected. */
const driveNeeds = (drive: DriveState | null | undefined): string | null =>
  drive === "connect" ? CONNECT : drive === "reconnect" ? RECONNECT : null;

/** A delivery's state line and its one action. Ready and marked: it waits for the tap (save); ready and not marked:
 * Pond saves it on its own; ready while Drive is not connected: connect first (connect); saving; saved (the Drive link
 * beside it); failed: the words alone, and the button says "Save it again" (again). Another owner's delivery has no
 * action: only its owner saves it. */
export function deliveryLine(d: DeliveryState): { text: string; action: DeliveryAction } {
  const mine = d.mine !== false;
  const line = (rest: string, action: DeliveryAction = null) => ({ text: `${d.title} · ${rest}`, action });
  switch (d.status) {
    case "saving": return line(SAVING_LINE);
    case "saved": return line(SAVED_LINE);
    // another owner's failure: neutral words, never that owner's (fix round 1)
    case "failed": return mine ? line(d.error?.trim() || SAVE_FAILED, d.can_save ? "again" : null) : line(SAVE_FAILED);
    default: {
      if (!mine) return line(d.marked ? WAIT_TAP : "ready");
      const needs = driveNeeds(d.drive);
      if (needs) return line(needs, "connect");
      if (d.marked) return line(WAIT_TAP, d.can_save ? "save" : null);
      return line(WAITING_LINE, "save");  // the stored status is ready: not saving (yet)
    }
  }
}

/** The Talk box's line under the answer that handed a file over: "<title>.<ext> · saving to your Drive…" / "· saved"
 * / "· Download · Save to Google Drive" (the last two are buttons: `buttons` true), and a failure's words. */
export function talkLine(d: DeliveryState): { text: string; action: DeliveryAction; buttons: boolean } {
  const name = fileName(d.title, d.kind);
  const { text, action } = deliveryLine(d);
  if (action === "save") return { text: name, action, buttons: true };
  return { text: name + text.slice(d.title.length), action, buttons: false };
}

/** The label of a delivery's action button. */
export const actionLabel = (a: Exclude<DeliveryAction, null>): string =>
  a === "save" ? SAVE_TO_DRIVE : a === "again" ? SAVE_AGAIN : OPEN_GOOGLE;

/** Whether the deliveries on screen are still moving (one is saving, or will start on its own): poll again. */
export const deliveriesMoving = (ds: readonly { status: string; marked: boolean; mine?: boolean }[], drive?: DriveState | null): boolean =>
  ds.some((d) => d.status === "saving" || (d.status === "ready" && !d.marked && d.mine !== false && (drive ?? "ok") === "ok"));

/** A delivery's Drive link is shown only when it is Google's own https address (it is Google's answer, kept on the
 * row); anything else is not a link. */
export function driveLink(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.protocol === "https:" && (u.hostname === "drive.google.com" || u.hostname === "docs.google.com") ? u.href : null;
  } catch {
    return null;
  }
}

/** The action of a file notice in the Inbox, from its kind and words: the tap (save), a failed save (again), Drive
 * to connect (connect), or none (ready and saving on its own, saved). `final`: the notice's link says a retry cannot
 * fix the failure (the file changed since it was made, or it is gone): no Save it again. */
export function noticeAction(kind: string, body: string, final = false): DeliveryAction {
  if (kind !== "file_ready" && kind !== "file_wait") return null;
  const first = body.split("\n")[0].trim();
  if (first === WAIT_TAP) return "save";
  if (first === CONNECT || first === RECONNECT || first.startsWith("Google access ended.")
    || first.startsWith("Drive is not connected.")) return "connect";
  if (kind === "file_wait") return final ? null : "again";
  return null;
}

/** Catch-up's three fixed lines for a delivery (the server words them the same way). */
export const CATCHUP_LINES: Record<string, (title: string) => string> = {
  file_ready: (t) => `Ready: ${t}`,
  file_saved: (t) => `Saved to your Drive: ${t}`,
  file_wait: (t) => `Waiting for your tap: ${t}`,
};

/** The Calendar tab after Google's redirect back: Drive named only when it was granted too. */
export const connectedText = (drive: boolean): string =>
  drive ? "Google Calendar and Drive are connected." : "Google Calendar is connected.";

/** Last round (A1): a skill an owner may attach to a Pond agent. A skill shipped with Pond counts when it is for Pond
 * agents (shipped rows are builtin too, so builtin alone must not exclude them); the orchestrator's own
 * (build-an-agent, "for" the orchestrator only) never; a database skill hidden by a shipped one of its name, or
 * archived, never. */
export function attachableToAgent(s: { builtin: boolean; shipped?: boolean; for?: string[]; archived_at: string | null;
  hidden_by_shipped?: boolean; name: string }): boolean {
  if (s.archived_at || s.hidden_by_shipped) return false;
  if (s.shipped) return !!s.for?.includes("agents") && s.name !== "build-an-agent";
  return !s.builtin;
}
