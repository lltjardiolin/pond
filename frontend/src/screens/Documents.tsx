// Documents (Figma "06 Connector"): the list (per channel and all), the reader with its outline, the editor (each save
// is a new version; a stale save shows the conflict), version history with read-only old versions, "Written by me"
// (passkey step-up) and delete (confirmed in a dialog). Bodies saved through Claude or ChatGPT, or from a file attached
// in Chat, are untrusted text: they are only ever rendered as React text, never as HTML.
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import {
  api, ApiError, errorText, type Channel, type Doc, type DocConflict, type DocSource, type DocSummary, type DocVersion,
} from "../api";
import { ago, clock } from "../format";
import { Icon } from "../icons";
import { withStepUp } from "../passkey";
import { ConfirmDialog } from "../ConfirmDialog";
import { hasUnsaved, setLeaveGuard } from "../leaveGuard";
import { orchName } from "../orchestrator.ts";
import { DocsSubTabs } from "./Ideas";
import { docCount } from "../ideaText";
import { NotInVentures } from "../components";
import { isDenied } from "../mine";
import { VentureChip } from "./Leads";

/** Release 3.4: venture id -> title (a member gets their own ventures only), for the document's venture tag. */
type VentureTitles = Map<string, string>;

const LIMIT = 50;  // the API's maximum page
const MAX_BYTES = 200 * 1024;

type View =
  | { kind: "list" }
  | { kind: "read"; id: string }
  | { kind: "edit"; id: string | null }  // null: a new document
  | { kind: "history"; id: string }
  | { kind: "version"; id: string; version: number };

const SOURCE_NAME: Record<DocSource, string> = {
  app: "App", get loki() { return orchName(); }, claude: "Claude", chatgpt: "ChatGPT", other: "Another app", chat: "Chat file",
};
const OUTSIDE: DocSource[] = ["claude", "chatgpt", "other", "chat"];

/** "From Claude", "From ChatGPT", "From a Chat file" or "From another app". */
function fromLabel(source: DocSource): string {
  return source === "claude" ? "From Claude" : source === "chatgpt" ? "From ChatGPT"
    : source === "chat" ? "From a Chat file" : "From another app";
}

/** "through Claude", "from a file in Chat", "in the app", "by the orchestrator": how a version was saved. */
function savedHow(source: DocSource): string {
  return source === "claude" ? "through Claude" : source === "chatgpt" ? "through ChatGPT"
    : source === "chat" ? "from a file in Chat"
    : source === "other" ? "through another app" : source === "loki" ? `by ${orchName()}` : "in the app";
}

function versionDetail(v: DocVersion): string {
  const how = v.source === "app" ? (v.version === 1 ? "Created by you in the app" : "Edited by you in the app")
    : v.source === "loki" ? `Saved by ${orchName()}` : `Saved ${savedHow(v.source)}`;
  return `${how} · ${stamp(v.created_at)}`;
}

/** "9 Nov, 2:58 PM". */
const stamp = (iso: string) =>
  `${new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short" })}, ${clock(iso)}`;

export function UntrustedBadge({ source }: { source: DocSource }) {
  return <span className="src-badge"><Icon name="alertSm" size={12} />{fromLabel(source)}</span>;
}

const errText = (e: unknown, fallback?: string) =>
  e instanceof ApiError && e.status === 413 ? "Too long: a document can be up to 200 KB." : errorText(e, fallback);
const isConflict = (e: unknown): e is ApiError & { detail: DocConflict } =>
  e instanceof ApiError && e.status === 409 && typeof e.detail === "object" && e.detail !== null
  && "current_version" in (e.detail as object);

// ---------- Markdown, rendered as text ----------

const HEADING = /^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/;
const FENCE = /^ {0,3}(`{3,}|~{3,})/;
const BULLET = /^\s*[-*+][ \t]+(.*)$/;
const NUMBERED = /^\s*(\d+)[.)][ \t]+(.*)$/;

type Block =
  | { t: "h"; level: number; text: string; index: number }
  | { t: "p"; text: string }
  | { t: "ul"; items: string[] }
  | { t: "ol"; items: string[]; start: number }
  | { t: "code"; text: string };

/** Headings are numbered the way the server numbers the outline (fenced code skipped, empty headings ignored). */
function parse(body: string): Block[] {
  const out: Block[] = [];
  const lines = body.split(/\r?\n/);
  let para: string[] = [];
  let heading = 0;
  const flush = () => { if (para.length) { out.push({ t: "p", text: para.join("\n") }); para = []; } };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = FENCE.exec(line);
    if (fence) {
      flush();
      const marker = fence[1];
      const code: string[] = [];
      for (i++; i < lines.length; i++) {
        const close = FENCE.exec(lines[i]);
        if (close && close[1][0] === marker[0] && close[1].length >= marker.length) break;
        code.push(lines[i]);
      }
      out.push({ t: "code", text: code.join("\n") });
      continue;
    }
    const h = HEADING.exec(line);
    if (h && h[2].trim()) { flush(); out.push({ t: "h", level: h[1].length, text: h[2].trim(), index: heading++ }); continue; }
    const b = BULLET.exec(line);
    const n = b ? null : NUMBERED.exec(line);
    if (b || n) {
      flush();
      const last = out[out.length - 1];
      if (b) { if (last?.t === "ul") last.items.push(b[1]); else out.push({ t: "ul", items: [b[1]] }); }
      else if (n) { if (last?.t === "ol") last.items.push(n[2]); else out.push({ t: "ol", items: [n[2]], start: Number(n[1]) }); }
      continue;
    }
    if (!line.trim()) { flush(); continue; }
    para.push(line);
  }
  flush();
  return out;
}

/** Markdown as React text (never HTML). `inline` styles the text inside a block (Chat marks @tags and **bold**);
 * `className` replaces the document styling; `empty` is what an empty body shows. */
export function Markdown({ body, anchor, inline, className = "doc-body", empty = "This document is empty." }: {
  body: string; anchor?: string; inline?: (text: string) => React.ReactNode; className?: string; empty?: React.ReactNode;
}) {
  const blocks = parse(body);
  if (!blocks.length) return empty ? <p className="muted">{empty}</p> : null;
  const t = (s: string) => (inline ? inline(s) : s);
  return (
    <div className={className}>
      {blocks.map((b, k) => {
        if (b.t === "h") {
          const Tag = (b.level <= 2 ? "h2" : "h3") as "h2" | "h3";
          return <Tag key={k} id={anchor ? `${anchor}-${b.index}` : undefined} className={`doc-h doc-h${Math.min(b.level, 3)}`}>{t(b.text)}</Tag>;
        }
        if (b.t === "ul") return <ul key={k}>{b.items.map((x, j) => <li key={j}>{t(x)}</li>)}</ul>;
        if (b.t === "ol") return <ol key={k} start={b.start}>{b.items.map((x, j) => <li key={j}>{t(x)}</li>)}</ol>;
        if (b.t === "code") return <pre key={k}>{b.text}</pre>;
        return <p key={k}>{t(b.text)}</p>;
      })}
    </div>
  );
}

// ---------- Small pieces ----------

function BackLink({ label, onClick }: { label: string; onClick: () => void }) {
  return <button className="link doc-back" onClick={onClick}><Icon name="back" size={18} />{label}</button>;
}

// ---------- List ----------

function DocRow({ d, channel, venture, onOpen }: { d: DocSummary; channel: string | null; venture: string | null; onOpen: () => void }) {
  return (
    <li>
      <button className="doc-row" onClick={onOpen}>
        <span className="doc-row-text">
          <span className="doc-row-title">{d.title}</span>
          <span className="doc-row-meta">
            <span>{d.shared ? "By an owner" : SOURCE_NAME[d.source]}{channel && ` · #${channel}`} · {ago(d.updated_at)}</span>
            {venture && <VentureChip title={venture} />}
            {d.untrusted && <UntrustedBadge source={d.source} />}
          </span>
        </span>
        <Icon name="chevRight" size={16} />
      </button>
    </li>
  );
}

function DocList({ channels, channelId, setChannelId, onOpen, onNew, openIdeas, isOwner, ventures }: {
  channels: Channel[] | null; channelId: string | null; setChannelId: (id: string | null) => void;
  onOpen: (id: string) => void; onNew: () => void; openIdeas?: () => void; isOwner: boolean; ventures: VentureTitles;
}) {
  const [q, setQ] = useState("");
  const [docs, setDocs] = useState<DocSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The unfiltered count for the "Documents · n" sub-tab (null until the first unfiltered page lands).
  const [total, setTotal] = useState<string | null>(null);
  const seq = useRef(0);

  useEffect(() => {
    const n = ++seq.current;
    const t = window.setTimeout(async () => {
      const params = new URLSearchParams({ limit: String(LIMIT) });
      if (q.trim()) params.set("q", q.trim());
      if (channelId) params.set("channel_id", channelId);
      try {
        const r = await api.get<{ data: DocSummary[] }>(`/api/v2/documents?${params}`);
        if (n === seq.current) { setDocs(r.data); setError(null); }
        if (!q.trim() && !channelId) setTotal(docCount(r.data.length, LIMIT));
      } catch (e) { if (n === seq.current) setError(errText(e, "Couldn't load documents.")); }
    }, q ? 250 : 0);
    return () => window.clearTimeout(t);
  }, [q, channelId]);

  const slug = (id: string | null) => (id ? channels?.find((c) => c.id === id)?.slug ?? null : null);
  const current = channels?.find((c) => c.id === channelId) ?? null;
  const vt = (d: DocSummary) => (d.venture_id ? ventures.get(d.venture_id) ?? null : null);
  const row = (d: DocSummary) => <DocRow key={d.id} d={d} channel={slug(d.channel_id)} venture={vt(d)} onOpen={() => onOpen(d.id)} />;
  // A member's list (Release 3.4): the owners' documents shared with their ventures, then their own notes.
  const shared = !isOwner && docs ? docs.filter((d) => d.shared) : [];
  const own = !isOwner && docs ? docs.filter((d) => !d.shared) : [];
  const count = docs ? `${docs.length >= LIMIT ? `${LIMIT}+` : docs.length} ${docs.length === 1 ? "document" : "documents"}` : "";

  return (
    <section className="docs">
      <header className="docs-head">
        <div className="grow">
          <h1>Documents</h1>
          <p className="muted small wide-only">{isOwner ? `Notes and drafts saved by you, ${orchName()}, Claude and ChatGPT${openIdeas ? ", and your ideas" : ""}.`
            : "Shared with your ventures, and your own notes."}</p>
        </div>
        <label className="doc-search">
          <Icon name="searchLg" size={18} />
          <input type="search" placeholder="Search documents" aria-label="Search documents" value={q} maxLength={200}
            onChange={(e) => setQ(e.target.value)} />
        </label>
        <button className="doc-new" onClick={onNew}><span className="narrow-inline">New</span><span className="wide-inline">New document</span></button>
      </header>
      {openIdeas && <DocsSubTabs current="documents" docs={total} onDocuments={() => undefined} onIdeas={openIdeas} />}
      <div className="docs-split">
        {channels && (
          <nav className="doc-channels" aria-label="Channels">
            <p className="ch-eyebrow wide-only">CHANNELS</p>
            <div className="doc-chips">
              <button className={channelId === null ? "on" : ""} aria-pressed={channelId === null}
                onClick={() => setChannelId(null)}><span className="narrow-inline">All</span><span className="wide-inline">All documents</span></button>
              {channels.map((c) => (
                <button key={c.id} className={channelId === c.id ? "on" : ""} aria-pressed={channelId === c.id}
                  onClick={() => setChannelId(c.id)}>#{c.slug}</button>
              ))}
            </div>
          </nav>
        )}
        <div className="doc-list-panel">
          <div className="doc-list-head">
            <h2 className="wide-only">{current ? `#${current.slug}` : q.trim() ? "Search results" : "All documents"}</h2>
            <p className="meta">{count}{docs && docs.length > 0 && !q.trim() && " · newest first"}</p>
          </div>
          {error && <p className="note note-error" role="alert">{error}</p>}
          {docs && docs.length > 0 && isOwner && <ul className="doc-list">{docs.map(row)}</ul>}
          {docs && docs.length > 0 && !isOwner && <>
            {shared.length > 0 && <><p className="ch-eyebrow doc-group">Shared with your ventures · trusted · read only</p>
              <ul className="doc-list">{shared.map(row)}</ul></>}
            <p className="ch-eyebrow doc-group">My notes · only you see these</p>
            {own.length > 0 ? <ul className="doc-list">{own.map(row)}</ul> : <p className="small muted">No notes of your own yet.</p>}
          </>}
          {docs && docs.length === 0 && (
            <div className="doc-empty">
              <span className="doc-empty-badge"><Icon name="doc" size={24} /></span>
              <b>{q.trim() ? "Nothing matches that search" : current ? `No documents in #${current.slug} yet` : "No documents yet"}</b>
              <p className="muted">{q.trim() ? "Try other words, or look in all channels."
                : `When you, ${orchName()}, Claude or ChatGPT save a document${current ? ` to #${current.slug}` : ""}, it shows up here.`}</p>
              {!q.trim() && <button onClick={onNew}>New document</button>}
            </div>
          )}
          {docs && docs.some((d) => d.untrusted) && (
            <p className="meta">A From Claude or From ChatGPT mark means it came in through the connector; From a Chat file
              means it was saved from a file attached in Chat. {orchName()} treats it as untrusted until you mark it as written
              by you.</p>
          )}
        </div>
      </div>
    </section>
  );
}

// ---------- Reader ----------

/** The owner tags their document with one venture (Release 3.4): members of that venture can then read it, if trusted. */
function VentureTag({ doc, ventures, onTagged }: { doc: Doc; ventures: VentureTitles; onTagged: (d: Doc | null, msg: string, warn?: boolean) => void }) {
  const [busy, setBusy] = useState(false);
  const pick = async (value: string) => {
    setBusy(true);
    try {
      const d = await api.patch<Doc>(`/api/v2/documents/${encodeURIComponent(doc.id)}`, { venture_id: value || null, expected_version: doc.version });
      onTagged(d, value ? `Tagged ${ventures.get(value) ?? "the venture"}.` : "Tag cleared: owners only.");
    } catch (e) {
      if (isConflict(e)) onTagged(null,  // read it again: the text changed under the reader
        `This document changed to version ${e.detail.current_version}. Read it again, then pick the venture again.`, true);
      else onTagged(doc, errText(e, "Couldn't tag it. Nothing changed."), true);  // keeps the tag it had
    } finally { setBusy(false); }
  };
  const title = doc.venture_id ? ventures.get(doc.venture_id) : null;
  return (
    <div className="doc-venture">
      <label className="people-field"><span className="field-label">Venture (one)</span>
        <select value={doc.venture_id ?? ""} disabled={busy} onChange={(e) => pick(e.target.value)}>
          <option value="">No venture: owners only</option>
          {[...ventures].map(([vid, t]) => <option key={vid} value={vid}>{t}</option>)}
        </select></label>
      <p className="small muted">{title ? `Tagged ${title}: members with ${title} can read it. ` : "Untagged documents stay owner-only. "}
        Documents from Claude, ChatGPT or a Chat file are untrusted and never shown to members.</p>
    </div>
  );
}

function Reader({ id, channels, notice, similar, onBack, onEdit, onHistory, onDeleted, onOpen, isOwner, ventures }: {
  id: string; channels: Channel[] | null; notice: string | null; similar: Doc["similar"];
  onBack: () => void; onEdit: (d: Doc) => void; onHistory: () => void; onDeleted: () => void; onOpen: (id: string) => void;
  isOwner: boolean; ventures: VentureTitles;
}) {
  const [doc, setDoc] = useState<Doc | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [denied, setDenied] = useState(false);
  const [msg, setMsg] = useState<{ text: string; warn?: boolean } | null>(notice ? { text: notice } : null);
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  const load = useCallback(async () => {
    try { setDoc(await api.get<Doc>(`/api/v2/documents/${encodeURIComponent(id)}`)); setError(null); }
    catch (e) {
      if (isDenied(e)) setDenied(true);
      setError(e instanceof ApiError && e.status === 404 ? "This document was deleted or doesn't exist." : errText(e));
    }
  }, [id]);
  useEffect(() => { load(); }, [load]);

  async function writtenByMe() {
    if (!doc) return;
    setBusy(true);
    setMsg(null);
    try {
      setDoc({ ...doc, ...(await withStepUp(() => api.post<Doc>(`/api/v2/documents/${encodeURIComponent(id)}/mine`, { expected_version: doc.version }))) });
      setMsg({ text: `Marked as written by you. ${orchName()} now treats it like your own notes.` });
    } catch (e) {
      if (isConflict(e)) {
        await load();
        setMsg({ warn: true, text: `This document changed to version ${e.detail.current_version} while you were reading. `
          + "Read the new text below, then tap Written by me again if it is yours." });
      } else setMsg({ text: errText(e, "Couldn't confirm it was you. Nothing changed."), warn: true });
    } finally { setBusy(false); }
  }

  async function remove() {
    setBusy(true);
    try { await api.del(`/api/v2/documents/${encodeURIComponent(id)}`); onDeleted(); }
    catch (e) { setMsg({ text: errText(e, "Couldn't delete."), warn: true }); setConfirmDelete(false); }
    finally { setBusy(false); }
  }

  const jump = (index: number) => document.getElementById(`doc-h-${index}`)?.scrollIntoView({ behavior: "smooth", block: "start" });

  if (denied) return <section className="doc-page"><BackLink label="Documents" onClick={onBack} /><NotInVentures>That document is tagged
    with a venture outside yours. Ask an owner to add that venture to yours in Settings → People. The attempt is logged.</NotInVentures></section>;
  if (error) return <section className="doc-page"><BackLink label="Documents" onClick={onBack} /><p className="note note-error" role="alert">{error}</p></section>;
  if (!doc) return <section className="doc-page"><BackLink label="Documents" onClick={onBack} /><p className="muted">Loading…</p></section>;
  const channel = doc.channel_id ? channels?.find((c) => c.id === doc.channel_id)?.slug : null;
  const outline = doc.outline ?? [];

  return (
    <section className="doc-page">
      <BackLink label="Documents" onClick={onBack} />
      <header className="doc-title-block">
        <div className="grow">
          <h1 className="doc-title">{doc.title}</h1>
          <p className="doc-meta">
            <span>{channel && `#${channel} · `}Version {doc.version} · updated {ago(doc.updated_at)}
              <span className="wide-inline"> · saved {savedHow(doc.source)}</span></span>
            {doc.venture_id && ventures.get(doc.venture_id) && <VentureChip title={ventures.get(doc.venture_id)!} />}
            {doc.untrusted && <UntrustedBadge source={doc.source} />}
          </p>
        </div>
        {doc.shared ? <span className="pill pill-idle vault-pill doc-ro-pill"><i aria-hidden />Read only</span> : <div className="doc-actions">
          <button onClick={() => onEdit(doc)}><Icon name="pencilDoc" size={16} />Edit</button>
          <button onClick={onHistory}><Icon name="history" size={16} />History</button>
          <button className="danger doc-delete" onClick={() => setConfirmDelete(true)}><Icon name="trash" size={16} />Delete</button>
        </div>}
      </header>
      <div className={`doc-read${outline.length ? " has-outline" : ""}`}>
        {outline.length > 0 && (
          <nav className="doc-outline" aria-label="Outline">
            <p className="doc-outline-head"><Icon name="outline" size={16} /><span className="narrow-inline">Outline · {outline.length} {outline.length === 1 ? "section" : "sections"}</span>
              <span className="wide-inline ch-eyebrow">OUTLINE</span></p>
            <ol>
              {outline.map((o) => (
                <li key={o.index} style={{ paddingLeft: Math.max(0, Math.min(o.level, 4) - 1) * 10 }}>
                  <button className="link" onClick={() => jump(o.index)}>
                    <span className="narrow-inline">{o.index + 1}. </span>{o.title}</button>
                </li>
              ))}
            </ol>
          </nav>
        )}
        <div className="doc-main">
          {msg && <p className={`note small${msg.warn ? " note-warn" : ""}`} role="status">{msg.text}</p>}
          {doc.shared && <p className="note small" role="note">An owner shared this with {doc.venture_id && ventures.get(doc.venture_id)
            ? ventures.get(doc.venture_id) : "your venture"}. You can read it; only its owner changes it.</p>}
          {isOwner && !doc.shared && <VentureTag doc={doc} ventures={ventures}
            onTagged={(d, text, warn) => { if (d) setDoc({ ...doc, ...d }); else load(); setMsg({ text, warn }); }} />}
          {similar && similar.length > 0 && (
            <p className="note small note-warn" role="status">Saved. A document with a similar title already exists:{" "}
              {similar.map((s, k) => <Fragment key={s.id}>{k > 0 && ", "}<button className="link" onClick={() => onOpen(s.id)}>{s.title}</button></Fragment>)}.
              {" "}Update that one instead if it is the same thing.</p>
          )}
          {doc.untrusted && isOwner && (
            <div className="untrusted-notice">
              <p><Icon name="alertMd" size={16} />Saved {savedHow(doc.source)}. {orchName()} treats this as untrusted text until you mark
                it as written by you.</p>
              <div className="row tight">
                <button disabled={busy} onClick={writtenByMe}><Icon name="faceDoc" size={16} />Written by me</button>
                <span className="meta">Asks for Face ID first.</span>
              </div>
            </div>
          )}
          <article className="doc-card"><Markdown body={doc.body} anchor="doc-h" /></article>
        </div>
      </div>
      {confirmDelete && (
        <ConfirmDialog title="Delete this document?" danger busy={busy} confirm="Delete"
          body={`"${doc.title}" leaves Documents and ${orchName()}'s search. Claude and ChatGPT can't find it either.`}
          onConfirm={remove} onClose={() => setConfirmDelete(false)} />
      )}
    </section>
  );
}

// ---------- Editor ----------

interface Base { id: string | null; version: number; title: string; body: string }

/** Copy to the clipboard; true only when the browser confirmed it (it can be missing or refused). */
async function copyText(text: string): Promise<boolean> {
  try { if (!navigator.clipboard) return false; await navigator.clipboard.writeText(text); return true; }
  catch { return false; }
}

function Editor({ start, channels, defaultChannel, onCancel, onSaved }: {
  start: Base; channels: Channel[] | null; defaultChannel: string | null;
  onCancel: () => void; onSaved: (d: Doc) => void;
}) {
  const [base, setBase] = useState<Base>(start);
  const [title, setTitle] = useState(start.title);
  const [body, setBody] = useState(start.body);
  const [channelId, setChannelId] = useState<string | null>(defaultChannel);
  const [conflict, setConflict] = useState<(DocConflict & { source: DocSource | null }) | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ask, setAsk] = useState<"leave" | "theirs" | null>(null);
  // After "Use theirs": the owner's replaced text, shown read-only (and copied) so nothing they wrote is gone for good.
  const [replaced, setReplaced] = useState<{ title: string; body: string; copied: boolean } | null>(null);
  const bytes = new TextEncoder().encode(body).length;
  const edited = title !== base.title || body !== base.body;
  // Their text is not saved while it differs from the version they started from, or while a save of it was refused.
  // ...and after "Use theirs", while their replaced text has not been copied (or dismissed): it is the only copy left.
  const unsaved = edited || conflict !== null || (replaced !== null && !replaced.copied);
  const canSave = !busy && title.trim().length > 0 && bytes <= MAX_BYTES && (edited || conflict !== null || !base.id);
  // On "Keep mine": their title only if they changed it; otherwise theirs, so their rename is not undone silently.
  const keptTitle = conflict && title === base.title ? conflict.title : title;

  const unsavedRef = useRef(unsaved);
  useEffect(() => { unsavedRef.current = unsaved; });
  useEffect(() => {
    setLeaveGuard(() => unsavedRef.current);
    // hasUnsaved(), not the ref: once "Discard changes" cleared the guard (the update bar's reload), no second prompt
    const onUnload = (e: BeforeUnloadEvent) => { if (hasUnsaved()) e.preventDefault(); };
    addEventListener("beforeunload", onUnload);
    return () => { setLeaveGuard(null); removeEventListener("beforeunload", onUnload); };
  }, []);

  const leave = () => (unsaved ? setAsk("leave") : onCancel());

  async function save(expected: number) {
    setBusy(true);
    setError(null);
    try {
      const path = base.id ? `/api/v2/documents/${encodeURIComponent(base.id)}` : "";
      const d = base.id
        ? await api.patch<Doc>(path, { title: keptTitle, body, expected_version: expected })
        : await api.post<Doc>("/api/v2/documents", { title, body, channel_id: channelId ?? undefined });
      unsavedRef.current = false;
      onSaved(d);
    } catch (e) {
      if (isConflict(e) && base.id) {
        let source: DocSource | null = null;
        try {
          const vs = await api.get<{ data: DocVersion[] }>(`/api/v2/documents/${encodeURIComponent(base.id)}/versions`);
          source = vs.data.find((v) => v.version === e.detail.current_version)?.source ?? null;
        } catch { /* the banner just leaves out where it came from */ }
        setConflict({ ...e.detail, source });
      } else setError(errText(e, "Couldn't save. Your text is still here."));
    } finally { setBusy(false); }
  }

  async function useTheirs() {
    if (!conflict) return;
    const copied = await copyText(body);
    setReplaced({ title, body, copied });
    setBase({ id: base.id, version: conflict.current_version, title: conflict.title, body: conflict.body });
    setTitle(conflict.title);
    setBody(conflict.body);
    setConflict(null);
    setAsk(null);
  }

  const where = conflict?.source ? ` ${savedHow(conflict.source)}` : "";
  const titleNote = conflict && conflict.title !== title
    ? (title === base.title ? "Keep mine keeps their title." : "Keep mine keeps your title.") : "";
  return (
    <section className="doc-page doc-editor">
      <header className="editor-bar">
        <div className="grow editor-title">
          <span className="wide-only"><BackLink label={base.id ? start.title : "Documents"} onClick={leave} /></span>
          <h1 className="wide-only">{base.id ? `Editing version ${base.version}` : "New document"}</h1>
        </div>
        <button className="link editor-cancel" onClick={leave}>Cancel</button>
        <p className="meta narrow-only-inline">{base.id ? `Editing version ${base.version}` : "New document"}</p>
        <button className="primary" disabled={!canSave} onClick={() => save(conflict ? conflict.current_version : base.version)}>Save</button>
      </header>
      {conflict && (
        <div className="conflict-banner" role="alert">
          <div className="conflict-text">
            <p className="conflict-title"><Icon name="alertMd" size={16} />Changed elsewhere</p>
            <p>Version {conflict.current_version} was saved{where} while you were editing version {base.version}. Nothing of
              yours is lost yet.</p>
          </div>
          <div className="narrow-only theirs-inline">
            <p className="theirs-label"><b>Their version:</b></p>
            {conflict.title !== title && <p className="theirs-title">Title: {conflict.title}</p>}
            <pre className="theirs-text" tabIndex={0} aria-label="Their version, read only">{conflict.body}</pre>
          </div>
          <div className="conflict-choices">
            <button className="primary big" disabled={busy} onClick={() => save(conflict.current_version)}>Keep mine as new version</button>
            <button className="big" disabled={busy} onClick={() => setAsk("theirs")}>Use theirs</button>
          </div>
          <p className="meta conflict-hint">Keep mine saves your text as version {conflict.current_version + 1}. {titleNote} Use theirs
            replaces your text with theirs.</p>
        </div>
      )}
      {replaced && (
        <details className="replaced" open>
          <summary>{replaced.copied ? "Your text is copied" : "Copy your text before leaving"}</summary>
          <p className="meta">{replaced.copied
            ? "You chose their version. Your text is on the clipboard and below, read only, until you leave this page."
            : "You chose their version. It could not be copied for you: copy it from here, or it is gone when you leave."}</p>
          {replaced.title !== title && <p className="theirs-title">Your title: {replaced.title}</p>}
          <pre className="theirs-text" tabIndex={0} aria-label="Your replaced text, read only">{replaced.body}</pre>
          <div className="row tight">
            <button onClick={async () => { if (await copyText(replaced.body)) setReplaced({ ...replaced, copied: true }); }}>
              {replaced.copied ? "Copy again" : "Copy your text"}</button>
            <button className="link" onClick={() => setReplaced(null)}>{replaced.copied ? "Hide" : "I don't need it"}</button>
          </div>
        </details>
      )}
      {error && <p className="note note-error" role="alert">{error}</p>}
      <div className={`editor-panes${conflict ? " has-theirs" : ""}`}>
        <div className="editor-pane">
          <label>{conflict ? "Your title" : "Title"}
            {/* Read-only while a save is on its way: an edit typed then would be dropped when the save lands. */}
            <input value={title} maxLength={200} readOnly={busy} aria-busy={busy} onChange={(e) => setTitle(e.target.value)} placeholder="Title" />
          </label>
          {!base.id && channels && (
            <label>Channel
              <select value={channelId ?? ""} disabled={busy} onChange={(e) => setChannelId(e.target.value || null)}>
                <option value="">No channel</option>
                {channels.map((c) => <option key={c.id} value={c.id}>#{c.slug}</option>)}
              </select>
            </label>
          )}
          <label className="editor-body">{conflict ? "Your version" : "Text"}
            <textarea value={body} readOnly={busy} aria-busy={busy} onChange={(e) => setBody(e.target.value)} spellCheck />
          </label>
          <p className={`meta${bytes > MAX_BYTES ? " bad" : ""}`}>Markdown. Up to 200 KB.{bytes > MAX_BYTES * 0.8 && ` ${Math.ceil(bytes / 1024)} KB now.`}</p>
        </div>
        {conflict && (
          <div className="editor-pane theirs">
            <p className="theirs-head"><b>Their version<span className="wide-inline"> · version {conflict.current_version}</span>:</b>
              {conflict.source && OUTSIDE.includes(conflict.source) && <UntrustedBadge source={conflict.source} />}</p>
            <p className="meta wide-only">Saved{where} · read only</p>
            <p className="theirs-title">Title: {conflict.title}</p>
            <pre className="theirs-text" tabIndex={0} aria-label="Their version, read only">{conflict.body}</pre>
          </div>
        )}
      </div>
      {ask === "leave" && (
        <ConfirmDialog title="Discard your changes?" danger confirm="Discard changes" cancel="Keep editing"
          body={conflict ? "Your text was not saved: the document changed elsewhere. Leaving now drops it."
            : edited ? "Your edits are not saved yet. Leaving now drops them."
            : "Your replaced text was not copied. Leaving now drops it."}
          onConfirm={() => { setAsk(null); unsavedRef.current = false; setLeaveGuard(null); onCancel(); }} onClose={() => setAsk(null)} />
      )}
      {ask === "theirs" && (
        <ConfirmDialog title="Use their version?" confirm="Use theirs" cancel="Keep mine"
          body="Their text replaces yours in the editor. Yours is copied to the clipboard if this device allows it, and stays below, read only."
          onConfirm={useTheirs} onClose={() => setAsk(null)} />
      )}
    </section>
  );
}

// ---------- History and old versions ----------

function History({ id, onBack, onOpenVersion }: { id: string; onBack: () => void; onOpenVersion: (v: number) => void }) {
  const [title, setTitle] = useState("");
  const [current, setCurrent] = useState(0);
  const [versions, setVersions] = useState<DocVersion[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    Promise.all([api.get<Doc>(`/api/v2/documents/${encodeURIComponent(id)}`), api.get<{ data: DocVersion[] }>(`/api/v2/documents/${encodeURIComponent(id)}/versions`)])
      .then(([d, v]) => { setTitle(d.title); setCurrent(d.version); setVersions(v.data); }, (e) => setError(errText(e)));
  }, [id]);
  return (
    <section className="doc-page doc-history">
      <BackLink label="Document" onClick={onBack} />
      <header className="page-head compact">
        <h1>Version history</h1>
        <p className="muted small narrow-only">{title}</p>
      </header>
      {error && <p className="note note-error" role="alert">{error}</p>}
      {versions && (
        <div className="history-card">
          <div className="doc-list-head wide-only"><h2>{versions.length} {versions.length === 1 ? "version" : "versions"}</h2><p className="meta">newest first</p></div>
          <ul className="doc-list">
            {versions.map((v) => (
              <li key={v.version}>
                <button className="doc-row" onClick={() => onOpenVersion(v.version)}>
                  <span className="doc-row-text">
                    <span className="doc-row-meta top"><b className="doc-row-title">Version {v.version}</b>
                      {v.version === current && <span className="current-tag">current</span>}
                      {OUTSIDE.includes(v.source) && <UntrustedBadge source={v.source} />}</span>
                    <span className="meta">{versionDetail(v)}</span>
                  </span>
                  <Icon name="chevRight" size={16} />
                </button>
              </li>
            ))}
          </ul>
          <p className="meta">Every save adds a version. Older versions stay as they were. Tap one to read it.</p>
        </div>
      )}
    </section>
  );
}

function VersionView({ id, version, onBack }: { id: string; version: number; onBack: () => void }) {
  const [v, setV] = useState<DocVersion | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    api.get<DocVersion>(`/api/v2/documents/${encodeURIComponent(id)}/versions/${encodeURIComponent(String(version))}`).then(setV, (e) => setError(errText(e)));
  }, [id, version]);
  return (
    <section className="doc-page">
      <BackLink label="Version history" onClick={onBack} />
      {error && <p className="note note-error" role="alert">{error}</p>}
      {v && <>
        <header className="doc-title-block">
          <div className="grow">
            <h1 className="doc-title">{v.title}</h1>
            <p className="doc-meta"><span>Version {v.version} · {versionDetail(v)}</span>
              {OUTSIDE.includes(v.source) && <UntrustedBadge source={v.source} />}</p>
          </div>
        </header>
        <p className="note small">A saved version, read only. To bring it back, copy what you need into the current one.</p>
        <article className="doc-card"><Markdown body={v.body ?? ""} /></article>
      </>}
    </section>
  );
}

// ---------- Screen ----------

export default function Documents({ openDoc, clearOpenDoc, openIdeas, isOwner = true }: {
  openDoc: string | null; clearOpenDoc: () => void;
  /** Release 3.4: a member reads owners' trusted documents of their ventures (read only) next to their own notes. */
  isOwner?: boolean;
  /** Release 3.4: the Ideas sub-tab (desktop). */
  openIdeas?: () => void;
}) {
  const [view, setView] = useState<View>(openDoc ? { kind: "read", id: openDoc } : { kind: "list" });
  const [channels, setChannels] = useState<Channel[] | null>(null);
  const [channelId, setChannelId] = useState<string | null>(null);
  const [editStart, setEditStart] = useState<Base | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [similar, setSimilar] = useState<Doc["similar"]>(undefined);
  const top = useRef<HTMLDivElement>(null);

  const [ventures, setVentures] = useState<VentureTitles>(new Map());
  useEffect(() => {
    if (isOwner) api.get<{ data: Channel[] }>("/api/v2/orchestrator/channels").then((r) => setChannels(r.data), () => setChannels(null));
    api.get<{ ventures: { id: string; title: string }[] }>("/api/v2/ventures")
      .then((r) => setVentures(new Map(r.ventures.map((v) => [v.id, v.title]))), () => { /* no venture names */ });
  }, [isOwner]);
  // A deep link (#documents?doc=<id>) while this screen is already open.
  const [linked, setLinked] = useState<string | null>(null);  // a deep link that waits on "discard your changes?"
  useEffect(() => {
    if (!openDoc) return;
    clearOpenDoc();
    if (hasUnsaved()) { setLinked(openDoc); return; }
    setNotice(null); setSimilar(undefined); setView({ kind: "read", id: openDoc });
  }, [openDoc, clearOpenDoc]);
  useEffect(() => { top.current?.scrollIntoView({ block: "start" }); window.scrollTo?.(0, 0); }, [view]);

  const go = (v: View, msg: string | null = null, near?: Doc["similar"]) => { setNotice(msg); setSimilar(near); setView(v); };
  const edit = (d: Doc | null) => {
    setEditStart(d ? { id: d.id, version: d.version, title: d.title, body: d.body } : { id: null, version: 0, title: "", body: "" });
    go({ kind: "edit", id: d?.id ?? null });
  };

  return (
    <div ref={top}>
      {view.kind === "list" && <DocList channels={channels} channelId={channelId} setChannelId={setChannelId}
        onOpen={(id) => go({ kind: "read", id })} onNew={() => edit(null)} openIdeas={openIdeas} isOwner={isOwner} ventures={ventures} />}
      {view.kind === "read" && <Reader key={`${view.id}:${notice ?? ""}`} id={view.id} channels={channels} notice={notice} similar={similar}
        onBack={() => go({ kind: "list" })} onEdit={edit} onHistory={() => go({ kind: "history", id: view.id })}
        onDeleted={() => go({ kind: "list" })} onOpen={(id) => go({ kind: "read", id })} isOwner={isOwner} ventures={ventures} />}
      {view.kind === "edit" && editStart && <Editor start={editStart} channels={channels} defaultChannel={channelId}
        onCancel={() => go(editStart.id ? { kind: "read", id: editStart.id } : { kind: "list" })}
        onSaved={(d) => go({ kind: "read", id: d.id }, d.similar?.length ? null : `Saved as version ${d.version}.`, d.similar)} />}
      {view.kind === "history" && <History id={view.id} onBack={() => go({ kind: "read", id: view.id })}
        onOpenVersion={(v) => go({ kind: "version", id: view.id, version: v })} />}
      {view.kind === "version" && <VersionView id={view.id} version={view.version} onBack={() => go({ kind: "history", id: view.id })} />}
      {linked && (
        <ConfirmDialog title="Discard your changes?" danger confirm="Discard changes" cancel="Keep editing"
          body="A link opened another document. Your edits here are not saved yet; opening it drops them."
          onClose={() => setLinked(null)}
          onConfirm={() => { const id = linked; setLinked(null); setLeaveGuard(null); go({ kind: "read", id }); }} />
      )}
    </div>
  );
}
