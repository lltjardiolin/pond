// Chat attachments and tags (release 3.1, spec 15.1 and 15.6): the client-side checks, worded exactly as the server
// words them (uacc.attachments), and the short lines the Chat screen shows. Pure helpers, checked by
// scripts/check-release3.ts.
import type { AttachmentKind, BoardAgent, CanSend, ChatAttachment, Dispatched } from "./api";
import { fileSize } from "./mailText.ts";
import { localTime } from "./localtime.ts";
import { orchName } from "./orchestrator.ts";

export const FILE_BYTES = 10 * 1024 * 1024;
export const FILES_PER_MESSAGE = 5;
export const MESSAGE_BYTES = 25 * 1024 * 1024;
export const STORAGE_FULL = "Delete old conversations or remove files to free space";
export const TOO_BIG = "too big (10 MB per file)";
export const TOO_MANY = `at most ${FILES_PER_MESSAGE} files per message`;
export const MESSAGE_FULL = "at most 25 MB of files per message";
const SUPPORTED = "PDF, DOCX, XLSX, TXT, MD, CSV, PNG or JPG";

export const KIND_BY_EXT: Record<string, AttachmentKind> = {
  pdf: "pdf", docx: "docx", txt: "txt", md: "md", markdown: "md", csv: "csv", xlsx: "xlsx", png: "png", jpg: "jpg", jpeg: "jpg",
};
/** The file picker's filter (the phone shows camera, photos and files for it). */
export const ACCEPT = Object.keys(KIND_BY_EXT).map((e) => `.${e}`).join(",") + ",image/png,image/jpeg";

const MACROS = "contains macros or embedded files";
export const REFUSED_EXT: Record<string, string> = {
  doc: "Word 97-2003 files are not supported; save it as DOCX",
  xls: "Excel 97-2003 files are not supported; save it as XLSX",
  docm: MACROS, xlsm: MACROS, dotm: MACROS, xltm: MACROS, pptm: MACROS, xlsb: MACROS,
  ppt: "presentations are not supported", pptx: "presentations are not supported",
  svg: "SVG files are not supported (they can carry scripts)",
};

const extOf = (name: string) => (name.includes(".") ? name.slice(name.lastIndexOf(".") + 1).toLowerCase() : "");

export function kindOf(name: string): AttachmentKind | null {
  return KIND_BY_EXT[extOf(name)] ?? null;
}

/** Why the server would refuse this file before reading it (type, empty, size), in its words; null when it may go. */
export function refusal(name: string, size: number): string | null {
  if (!kindOf(name)) return REFUSED_EXT[extOf(name)] ?? `this file type is not supported (send ${SUPPORTED})`;
  if (size <= 0) return "the file is empty";
  if (size > FILE_BYTES) return TOO_BIG;
  return null;
}

export type Limit = "count" | "message" | "storage";

/** Sort the files the owner just added: refused ones (with the server's reason), ones that go, and the limits that stopped
 * the rest. `held` is what the composer already holds (uploading or ready); `stored` the person's stored originals. */
export function sortFiles<F extends { name: string; size: number }>(files: F[], held: { count: number; bytes: number },
  storage: { used: number; cap: number } | null): { go: F[]; refused: { file: F; reason: string }[]; limits: Limit[] } {
  const go: F[] = [];
  const refused: { file: F; reason: string }[] = [];
  const limits = new Set<Limit>();
  let { count, bytes } = held;
  let used = storage?.used ?? 0;
  for (const f of files) {
    const why = refusal(f.name, f.size);
    if (why) { refused.push({ file: f, reason: why }); continue; }
    if (count >= FILES_PER_MESSAGE) { limits.add("count"); continue; }
    if (bytes + f.size > MESSAGE_BYTES) { limits.add("message"); continue; }
    if (storage && used + f.size > storage.cap) { limits.add("storage"); continue; }
    go.push(f);
    count += 1;
    bytes += f.size;
    used += f.size;
  }
  return { go, refused, limits: [...limits] };
}

/** The limit banners above the composer (Figma 55:6316): a title and the server's own words. */
export const LIMIT_TEXT: Record<Limit, { title: string; body: string }> = {
  count: { title: `${FILES_PER_MESSAGE} files is the most per message`,
    body: "At most 5 files per message. Send these first, then attach the rest. Up to 25 MB per message." },
  message: { title: "25 MB is the most per message", body: "At most 25 MB of files per message. Send these first, then attach the rest." },
  storage: { title: "Your file storage is full: 300 MB", body: `${STORAGE_FULL}. Nothing is deleted on its own.` },
};

/** Which limit a server refusal is (413 texts), so the same banner shows. */
export function limitOf(message: string): Limit | null {
  if (message === STORAGE_FULL) return "storage";
  if (message === TOO_MANY) return "count";
  if (message === MESSAGE_FULL) return "message";
  return null;
}

export const KIND_BADGE: Record<AttachmentKind, string> = {
  pdf: "PDF", docx: "DOCX", txt: "TXT", md: "MD", csv: "CSV", xlsx: "XLSX", png: "PNG", jpg: "JPG",
};
/** The original: an attachment download, or the image itself (the server serves only PNG/JPEG inline). */
export const fileUrl = (a: { id: string }) => `/api/v2/chat/attachments/${encodeURIComponent(a.id)}`;
export const isImage = (k: string | null | undefined) => k === "png" || k === "jpg";
/** Kinds whose text can be saved to Documents or quoted (images have none; an unreadable file has none). */
export const hasText = (a: ChatAttachment) => !isImage(a.kind) && a.status !== "unreadable";

/** The chip's second line after sending: what the engines got, or that the original is gone. */
export function chipLine(a: ChatAttachment): string {
  return a.removed ? `File removed · ${a.status === "unreadable" ? a.summary : `the text stays (${a.summary})`}` : a.summary;
}

/** The file menu's header line: "PDF · 2.4 MB · 12 pages read". */
export function menuLine(a: ChatAttachment): string {
  const read = a.status === "unreadable" ? a.summary : isImage(a.kind) ? a.summary : `${a.summary} read`;
  return `${KIND_BADGE[a.kind]} · ${fileSize(a.size)} · ${read}`;
}

/** Under an engine's reply: the files of the message it answered, as that engine got them. */
export function readLine(files: ChatAttachment[], engine: string, sees: boolean): string | null {
  if (!files.length) return null;
  const parts = files.map((a) => {
    if (a.status === "unreadable") return `${a.name} (couldn't read)`;
    if (isImage(a.kind)) return a.removed ? `${a.name} (removed)` : sees ? `${a.name} (picture)` : `${a.name} (${engine} can't view pictures)`;
    return `${a.name} (${a.summary})`;
  });
  return `Read: ${parts.join(" · ")}`;
}

// --- tags --------------------------------------------------------------------------------------------------------

const hhmm = (iso: string | null | undefined) => (iso ? localTime(iso) : "");

export type Tone = "ok" | "warn" | "bad" | "idle";

/** The chips under an agent in the @ menu (Figma 60:7209): online, can send, today's plan. */
export function agentChips(a: BoardAgent): { text: string; tone: Tone }[] {
  const out: { text: string; tone: Tone }[] = [
    { text: a.online.label, tone: a.online.state === "online" ? "ok" : a.online.state === "unknown" ? "idle" : "bad" }];
  const c = a.can_send;
  if (c.ok) out.push({ text: `Can send · ${c.sent_today} of ${c.cap}`, tone: "ok" });
  else if (c.code === "busy") out.push({ text: c.busy_since ? `Busy since ${hhmm(c.busy_since)}` : "Busy", tone: "warn" });
  else if (c.code === "cap") out.push({ text: `Daily limit · ${c.sent_today} of ${c.cap}`, tone: "bad" });
  else out.push({ text: c.reason ?? "Can't send", tone: "bad" });
  const plan = a.authorized;
  if (plan.paused) out.push({ text: "Automations paused", tone: "idle" });
  else if (plan.plan_today === "approved") out.push({ text: `Plan approved${plan.plan_at ? ` ${hhmm(plan.plan_at)}` : ""}`, tone: "idle" });
  else if (plan.plan_today === "waiting") out.push({ text: "Plan waiting", tone: "idle" });
  else if (plan.plan_today === "skipped") out.push({ text: "Plan skipped", tone: "idle" });
  else out.push({ text: "No plan today", tone: "idle" });
  return out;
}

/** Under a greyed agent in the @ menu: what happens to a message tagged now (Task 8: busy waits in the queue; a closed
 * gate still makes a card that waits; the daily cap refuses). */
export function cantSendLine(name: string, c: CanSend): string | null {
  if (c.ok) return null;
  if (c.code === "busy") return "Can't send now: busy. Your message is kept and waits.";
  if (c.code === "cap") return `Daily limit reached: nothing more goes to ${name} today.`;
  return `Can't send now: ${(c.reason ?? "not reachable").toLowerCase()}. A card is made and waits for you.`;
}

/** The inline line for what one tag did (Figma 60:7384, 61:7405). `title` of the conversation for @orchestrator. */
export function dispatchLine(d: Dispatched, convTitle: string): string {
  if (d.kind === "sent") {
    const busy = d.can_send && !d.can_send.ok && d.can_send.code === "busy";
    return `Sent to ${d.agent} · ${(d.title ?? "fixed request").toLowerCase()} (fixed request, free)${busy ? ` · waits: ${d.agent} is busy` : ""}`;
  }
  if (d.kind === "asked") return `Asked ${orchName()} in “From Chat: ${convTitle || "conversation"}”`;
  if (d.kind === "refused") return d.agent === `${orchName()}` ? `Not asked: ${d.reason ?? `${orchName()} could not take it`}` : `Not sent to ${d.agent}: ${d.reason ?? "refused"}`;
  return `Card for ${d.agent}`;
}

/** Under an inline card for an agent that cannot be sent to right now (Figma 60:7522). */
export function waitLine(d: Dispatched): string | null {
  if (d.waiting) return `${d.agent} can't be sent to right now (${d.waiting}). The card waits; approve it once ${d.agent} is back.`;
  const c = d.can_send;
  if (c && !c.ok && c.code === "busy") {
    return `${d.agent} is busy${c.busy_since ? ` since ${hhmm(c.busy_since)}` : ""}. Approved, it waits and goes when ${d.agent} is free.`;
  }
  return null;
}

/** Only links the app itself makes are followed from a message (never anything inside the text). */
export const safeHash = (link: string | null | undefined, kind: "orchestrator" | "agents"): string | null => {
  if (!link) return null;
  const rx = kind === "orchestrator" ? /^#orchestrator\?thread=[0-9a-f-]{36}$/i : /^#agents\?item=[0-9a-f-]{36}(&n=\d+)?$/i;
  return rx.test(link) ? link : null;
};

/** The server's limit on one Chat message (MessageIn.text): the quotes go in the same body as the typed text. */
export const MESSAGE_CHARS = 8000;

/** What Send posts: the quoted lines, then the typed text (final review P2: one budget for both). */
export function messageBody(quotes: { text: string }[], typed: string): string {
  const quoted = quotes.map((x) => x.text).join("\n");
  const t = typed.trim();
  return quoted ? `${quoted}\n${t}`.trim() : t;
}

/** The composer's budget line: null while far from the limit and nothing is quoted; `over` disables Send. */
export function budgetLine(quotes: { text: string }[], typed: string): { text: string; over: boolean } | null {
  const left = MESSAGE_CHARS - messageBody(quotes, typed).length;
  if (left < 0) {
    const n = (-left).toLocaleString("en-US");
    return { over: true, text: `Too long by ${n} character${left === -1 ? "" : "s"}${quotes.length ? " with the quotes" : ""}. `
      + `Shorten the message${quotes.length ? " or remove a quote" : ""} to send it (${MESSAGE_CHARS.toLocaleString("en-US")} at most).` };
  }
  if (!quotes.length && left > 500) return null;
  return { over: false, text: `${left.toLocaleString("en-US")} character${left === 1 ? "" : "s"} left${quotes.length ? ", quotes included" : ""}` };
}

/** After a message sent from a card's Edit: whether the first card is replaced (the agent got a new card or the
 * fixed request), and if not, why it stays open (final review P2: never dismissed on a refusal). */
export function editOutcome(old: { integration_id: string | null; profile_key: string | null },
                            dispatched: Dispatched[] | undefined): { replace: boolean; why: string | null } {
  const d = (dispatched ?? []).find((x) => x.integration_id === old.integration_id && x.profile_key === old.profile_key);
  if (d && (d.kind === "card" || d.kind === "sent")) return { replace: true, why: null };
  if (d) return { replace: false, why: `${d.agent}: ${d.reason ?? "Nothing was sent."} The first card stays open.` };
  return { replace: false, why: "The new message did not tag that agent, so the first card stays open." };
}
