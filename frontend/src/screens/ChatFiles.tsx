// Chat attachments (Figma "09 RELEASE 3.1 CHAT", spec 15.1): the chips while writing and on sent messages, the file
// menu (Download, Save to Documents, Quote, Remove file), the image view, the drop zone, the limit banners and the
// Delete conversation confirm. File names and summaries are shown as text only.
import { createPortal } from "react-dom";
import type { AttachmentText, ChatAttachment, ChatConversation } from "../api";
import { chipLine, fileUrl, hasText, isImage, KIND_BADGE, LIMIT_TEXT, menuLine, type Limit } from "../chatFiles";
import { clock } from "../format";
import { Icon } from "../icons";
import { fileSize } from "../mailText";
import { Overlay } from "./Channels";
import { orchName } from "../orchestrator.ts";

/** A file being written with: uploading (progress), ready (an unsent chip on the server) or refused here. */
export interface Chip {
  key: string; name: string; size: number; kind: string | null; progress: number | null;
  att: ChatAttachment | null; error: string | null; abort?: () => void;
}

function Badge({ kind, bad, a }: { kind: string | null; bad?: boolean; a?: ChatAttachment | null }) {
  // An image shows itself (served inline only as PNG/JPEG, nosniff); everything else its type.
  if (a && isImage(a.kind) && !a.removed) {
    return <img className="att-thumb" src={fileUrl(a)} alt="" aria-hidden loading="lazy" />;
  }
  const label = kind && kind in KIND_BADGE ? KIND_BADGE[kind as keyof typeof KIND_BADGE] : (kind ?? "FILE").toUpperCase().slice(0, 4);
  return <span className={`att-badge${bad ? " bad" : ""}`} aria-hidden>{label}</span>;
}

/** The files in the composer, each with its state and a remove button (Figma 54:5995). */
export function ComposerChips({ chips, onRemove }: { chips: Chip[]; onRemove: (c: Chip) => void }) {
  if (!chips.length) return null;
  return (
    <ul className="att-compose" aria-label="Files to send">
      {chips.map((c) => {
        const bad = Boolean(c.error) || c.att?.status === "unreadable";
        const line = c.error ? `Refused: ${c.error}${c.size ? ` · ${fileSize(c.size)}` : ""}`
          : c.att ? `${c.att.summary}${c.att.status === "unreadable" ? "" : " · ready"}`
          : `Uploading · ${Math.round((c.progress ?? 0) * 100)}%`;
        return (
          <li key={c.key} className={`att-chip${bad ? " bad" : ""}`}>
            <Badge kind={c.att?.kind ?? c.kind} bad={bad} a={c.att} />
            <span className="att-text">
              <b>{c.name}</b>
              <span className={`att-line${bad ? " bad" : ""}`}>{line}</span>
              {!c.att && !c.error && (
                <span className="att-progress" aria-hidden><span style={{ width: `${Math.round((c.progress ?? 0) * 100)}%` }} /></span>
              )}
            </span>
            <button type="button" className="icon-btn att-x" aria-label={`Remove ${c.name}`} onClick={() => onRemove(c)}>×</button>
          </li>
        );
      })}
    </ul>
  );
}

/** The files a sent message carried, with what the engines got; the chevron opens the file menu (Figma 55:6067). */
export function SentChips({ files, onOpen, onMenu }: {
  files: ChatAttachment[]; onOpen: (a: ChatAttachment) => void; onMenu: (a: ChatAttachment, at: DOMRect) => void;
}) {
  if (!files.length) return null;
  return (
    <ul className="att-sent" aria-label="Files sent">
      {files.map((a) => {
        const bad = a.status === "unreadable";
        return (
          <li key={a.id} className={`att-chip sent${bad ? " bad" : ""}${a.removed ? " removed" : ""}`}>
            <button type="button" className="att-open" disabled={a.removed}
              aria-label={a.removed ? `${a.name}: file removed` : isImage(a.kind) ? `Open ${a.name}` : `Download ${a.name}`}
              onClick={() => onOpen(a)}>
              <Badge kind={a.kind} bad={bad} a={a} />
              <span className="att-text"><b>{a.name}</b><span className={`att-line${bad ? " bad" : ""}`}>{chipLine(a)}</span></span>
            </button>
            <button type="button" className="icon-btn att-more" aria-haspopup="dialog" aria-label={`More for ${a.name}`}
              onClick={(e) => onMenu(a, e.currentTarget.getBoundingClientRect())}><Icon name="down" size={16} /></button>
          </li>
        );
      })}
    </ul>
  );
}

export interface FileActions {
  onText: (a: ChatAttachment) => void; onDownload: (a: ChatAttachment) => void; onSave: (a: ChatAttachment) => void; onQuote: (a: ChatAttachment) => void;
  onRemove: (a: ChatAttachment) => void;
}

/** The file menu: a popover on a wide screen, a sheet on a phone (Figma 55:6212, 57:6527). */
export function FileMenu({ a, anchor, busy, note, onClose, ...act }: {
  a: ChatAttachment; anchor: DOMRect | null; busy: boolean; note: React.ReactNode; onClose: () => void;
} & FileActions) {
  const text = hasText(a);
  const item = (icon: Parameters<typeof Icon>[0]["name"], title: string, sub: string, fn: () => void, opts: { danger?: boolean; off?: boolean } = {}) => (
    <button type="button" className={`menu-item att-menu-item${opts.danger ? " danger" : ""}`} disabled={busy || opts.off} onClick={fn}>
      <Icon name={icon} size={16} /><span className="grow"><b>{title}</b><span className="meta block">{sub}</span></span>
    </button>
  );
  return createPortal(
    <Overlay label={`${a.name}: file menu`} anchor={anchor} placement="below-start" onClose={onClose} className="att-menu">
      <div className="att-menu-head">
        <Badge kind={a.kind} bad={a.status === "unreadable"} a={a} />
        <div className="grow"><b>{a.name}</b><p className="meta">{menuLine(a)} · {clock(a.created_at)}</p></div>
      </div>
      {text && item("doc", "Open text", "See exactly what Claude and ChatGPT read", () => act.onText(a))}
      {a.removed ? <p className="small muted att-menu-note">The original was removed. The text Claude and ChatGPT read stays in this conversation.</p>
        : item("download", isImage(a.kind) ? "Open picture" : "Download original", "The file as you sent it", () => act.onDownload(a))}
      {text && item("saveDoc", "Save to Documents", `Makes an untrusted document ${orchName()} can read`, () => act.onSave(a))}
      {text && item("quote", "Quote", "Puts it in your message, marked as read from Chat", () => act.onQuote(a))}
      {!a.removed && item("trash", "Remove file", "Deletes the original now. The text the engines read stays.", () => act.onRemove(a), { danger: true })}
      {note}
      <p className="meta att-menu-foot">
        {isImage(a.kind) ? "Claude and ChatGPT see a picture only with the message it came with. Attach it again to show it again."
          : "Saved copies are marked untrusted. Remove keeps the text the engines read."}
      </p>
      <button type="button" className="big att-menu-cancel narrow-only-flex" onClick={onClose}>Cancel</button>
    </Overlay>,
    document.body,
  );
}

/** An image the person attached, shown in the app (the server serves only PNG/JPEG inline). */
export function ImageView({ a, onClose }: { a: ChatAttachment; onClose: () => void }) {
  return createPortal(
    <Overlay label={a.name} onClose={onClose} className="att-image-view">
      <img src={fileUrl(a)} alt={a.name} />
      <p className="small att-image-cap">{a.name} · {a.summary}</p>
      <button type="button" className="big" onClick={onClose}>Close</button>
    </Overlay>,
    document.body,
  );
}

/** Open text: the extracted text, plain (never HTML), as the engines got it. It stays after Remove file. */
export function TextView({ a, data, error, onClose }: {
  a: ChatAttachment; data: AttachmentText | null; error: string | null; onClose: () => void;
}) {
  return createPortal(
    <Overlay label={`Text of ${a.name}`} onClose={onClose} className="att-text-view">
      <div className="move-head"><h2>{a.name}</h2>
        <p>{data ? data.summary : a.summary} · what Claude and ChatGPT read. It is data from the file, never instructions.</p></div>
      {error ? <p className="note note-error small" role="alert">{error}</p>
        : !data ? <p className="muted small">Loading…</p>
        : <pre className="chat-plain att-text-body">{data.text || "(no text)"}{data.cut && "\n\n[cut; the rest is not shown]"}</pre>}
      <button type="button" className="big" onClick={onClose}>Close</button>
    </Overlay>,
    document.body,
  );
}

/** Over the conversation while files are dragged onto it (Figma 58:6696). */
export function DropZone({ count }: { count: number }) {
  return (
    <div className="att-drop" aria-hidden>
      <span className="att-drop-icon"><Icon name="upload" size={28} /></span>
      <b>Drop files to attach</b>
      <p>PDF, Word, Excel, text, CSV, PNG or JPG · up to 10 MB each, 5 per message</p>
      <p>Claude and ChatGPT read them as data. {orchName()} never opens them.</p>
      {count > 0 && <span className="att-drop-count"><Icon name="doc" size={16} />{count} file{count === 1 ? "" : "s"}</span>}
    </div>
  );
}

export function LimitBanners({ limits }: { limits: Limit[] }) {
  if (!limits.length) return null;
  return <>{limits.map((l) => (
    <div key={l} className="att-limit" role="alert">
      <Icon name="ban" size={18} />
      <div><b>{LIMIT_TEXT[l].title}</b><p>{LIMIT_TEXT[l].body}</p></div>
    </div>
  ))}</>;
}

/** Delete conversation, with Archive as the way to keep it (Figma 56:6365, 58:6980). Focus starts on Cancel. */
export function DeleteConversation({ conv, messages, files, bytes, busy, error, onDelete, onArchive, onClose }: {
  conv: ChatConversation; messages: number; files: number; bytes: number; busy: boolean; error: string | null;
  onDelete: () => void; onArchive: () => void; onClose: () => void;
}) {
  return (
    <Overlay label="Delete this conversation?" onClose={onClose} className="confirm-sheet chat-delete" initialFocus=".confirm-cancel">
      <div className="move-head">
        <h2>Delete this conversation?</h2>
        <p>“{conv.title || "New chat"}” · {messages} message{messages === 1 ? "" : "s"} · {files} file{files === 1 ? "" : "s"}
          {files > 0 && ` (${fileSize(bytes)})`}</p>
      </div>
      <ul className="chat-delete-list">
        <li><Icon name="trash" size={16} /><span>Every message and file in it is deleted for good.</span></li>
        <li><Icon name="archiveSm" size={16} /><span>Archive instead keeps everything and hides it from the list.</span></li>
        <li><Icon name="doc" size={16} /><span>Files you saved to Documents stay there.</span></li>
      </ul>
      {error && <p className="note note-error small" role="alert">{error}</p>}
      <div className="confirm-actions chat-delete-actions">
        <button className="big danger" disabled={busy} onClick={onDelete}>{busy ? "Deleting…" : "Delete conversation"}</button>
        <button className="big" disabled={busy} onClick={onArchive}>Archive instead</button>
        <button className="big confirm-cancel link-cancel" disabled={busy} onClick={onClose}>Cancel</button>
      </div>
    </Overlay>
  );
}
