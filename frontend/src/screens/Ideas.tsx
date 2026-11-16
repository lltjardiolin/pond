// Ideas (Release 3.4, spec 18.2, Figma row 12: 116:13436, 116:13701, 116:13849, 124:14969): one list of money ideas (ways
// to earn, never a figure) and web-app ideas, each with one next step, an optional venture, an optional write-up (a
// document) and a status. On the desktop it is a Documents sub-tab; on a phone a row under More. Owners see every idea,
// the pending block ("Waiting for your OK"), Add idea and the edits; a member reads the confirmed ideas of their ventures
// only (an idea with no venture is seen by owners only). Titles and next steps the orchestrator saved from outside text are
// untrusted: rendered as React text only. The app parks an idea after 30 days untouched; editing a parked idea keeps
// it parked (status is explicit: only Active wakes it).
import { useCallback, useEffect, useMemo, useState } from "react";
import { api, ApiError, errorText, type DocSummary, type Idea, type IdeaKind, type IdeaStatus, type IdeasList, type MyVentures, type Venture } from "../api";
import { Empty, MineToggle } from "../components";
import { Icon } from "../icons";
import {
  docCount, IDEA_STATUS_LABEL, IDEA_STATUSES, ideaFieldOf, ideaRefusal, ideaSub, KIND_FILTER, KIND_LABEL, kindLabel, KINDS,
  ordered, parkedLine, pendingIdeaFrom, type IdeaField,
} from "../ideaText";
import { ago } from "../format";
import { Overlay } from "./Channels";
import { PendingBlock, VentureChip } from "./Leads";

import { orchName } from "../orchestrator.ts";
const DOC_LIMIT = 50;  // the documents API's maximum page
type StatusFilter = IdeaStatus | "all";
const NO_VENTURE_HINT = "An idea with no venture is seen by owners only.";
const PENDING_INTRO = () => `${orchName()} suggested these after reading mail or other outside text, so they wait for you. Save adds one to `
  + "the list; Discard deletes it. Pending ideas are deleted after 7 days if not saved.";

/** "Documents · 23 | Ideas · 5" (desktop): the Documents screen's two sub-tabs. A count left undefined is read here; null
 * means the screen is still reading it and passes it in when it lands (no second request). */
export function DocsSubTabs({ current, docs, ideas, onDocuments, onIdeas }: {
  current: "documents" | "ideas"; docs?: string | null; ideas?: number | null; onDocuments: () => void; onIdeas: () => void;
}) {
  const [docsN, setDocsN] = useState<string | null>(null);
  const [ideasN, setIdeasN] = useState<number | null>(null);
  useEffect(() => {
    if (docs === undefined) {
      api.get<{ data: DocSummary[] }>(`/api/v2/documents?limit=${DOC_LIMIT}`).then((r) => setDocsN(docCount(r.data.length, DOC_LIMIT)))
        .catch(() => { /* the tab shows no count */ });
    }
    if (ideas === undefined) {
      // A refusal (403 for the outside-hosted account, which is never offered this tab anyway) just shows no count.
      api.get<IdeasList>("/api/v2/ideas").then((r) => setIdeasN(r.ideas.filter((i) => !i.pending).length)).catch(() => { /* no count */ });
    }
  }, [docs, ideas]);
  const d = docs ?? docsN;
  const n = ideas ?? ideasN;
  return (
    <div className="segmented idea-subtabs lead-wide" role="tablist" aria-label="Documents or ideas">
      <button type="button" role="tab" aria-selected={current === "documents"} className={current === "documents" ? "active" : ""}
        onClick={current === "documents" ? undefined : onDocuments}>Documents{d !== null && ` · ${d}`}</button>
      <button type="button" role="tab" aria-selected={current === "ideas"} className={current === "ideas" ? "active" : ""}
        onClick={current === "ideas" ? undefined : onIdeas}>Ideas{n !== null && ` · ${n}`}</button>
    </div>
  );
}

function IdeaPill({ status }: { status: IdeaStatus }) {
  return <span className={`pill ${status === "active" ? "pill-ok" : "pill-idle"} vault-pill`}><i aria-hidden />{IDEA_STATUS_LABEL[status]}</span>;
}

/** A write-up this viewer cannot read (403/404: an owner's document not shared with them): plain text, nothing to click. */
const NOT_SHARED = "Write-up not shared with you";
/** A write-up's title: a string, NOT_READABLE (403/404), or undefined while it is being read. */
const NOT_READABLE = null;
type DocTitle = string | null | undefined;

function WriteUpCell({ id, title, openDoc }: { id: string | null | undefined; title: DocTitle; openDoc: (id: string) => void }) {
  if (!id || title === undefined) return null;
  if (title === NOT_READABLE) return <span className="small muted idea-doc-none">{NOT_SHARED}</span>;
  return <WriteUp title={title} onOpen={() => openDoc(id)} />;
}

/** The linked write-up: opens the document in Documents. Sits above the row's own open button. */
function WriteUp({ title, onOpen }: { title: string; onOpen: () => void }) {
  return (
    <button type="button" className="link idea-doc" onClick={onOpen} title={`Open ${title} in Documents`}>
      <Icon name="doc" size={14} /><span>{title}</span></button>
  );
}

const rowClass = (i: Idea) => (i.status === "parked" ? " parked" : i.status === "done" ? " done" : "");

/** Desktop row (R3.4 / Idea row, 109:12579): the title is the row's button, stretched over it; the write-up is its own. */
function IdeaRow({ i, docTitle, active, onOpen, openDoc }: {
  i: Idea; docTitle: DocTitle; active: boolean; onOpen: () => void; openDoc: (id: string) => void;
}) {
  return (
    <li className={`idea-row${rowClass(i)}${active ? " active" : ""}`}>
      <span className="idea-col-idea">
        <button type="button" className="idea-open" aria-current={active} onClick={onOpen}>{i.title}</button>
        <span className="muted">{ideaSub(i)}</span>
      </span>
      <span className="idea-col-venture">{i.venture && <VentureChip title={i.venture.title} />}</span>
      <span className="idea-col-next">
        <span>{i.next_step || <span className="muted">No next step</span>}</span>
        {i.parked_note && <span className="idea-parked-note">{i.parked_note}</span>}
      </span>
      <span className="idea-col-doc"><WriteUpCell id={i.document_id} title={docTitle} openDoc={openDoc} /></span>
      <span className="idea-col-status"><IdeaPill status={i.status} /></span>
    </li>
  );
}

/** Phone card (R3.4 / Idea card, 109:12613), and the master list beside an open idea. */
function IdeaCard({ i, docTitle, active, onOpen, openDoc }: {
  i: Idea; docTitle: DocTitle; active: boolean; onOpen: () => void; openDoc: (id: string) => void;
}) {
  return (
    <li className={`idea-card${rowClass(i)}${active ? " active" : ""}`}>
      <span className="idea-card-top">
        <button type="button" className="idea-open grow" aria-current={active} onClick={onOpen}>{i.title}</button>
        <IdeaPill status={i.status} />
      </span>
      <span className="idea-card-sub muted">{kindLabel(i.kind)}{i.venture && <VentureChip title={i.venture.title} />}</span>
      {i.next_step && <span className="idea-card-next">Next: {i.next_step}</span>}
      {i.parked_note && <span className="idea-parked-note">{i.parked_note}</span>}
      <WriteUpCell id={i.document_id} title={docTitle} openDoc={openDoc} />
    </li>
  );
}

interface Draft { title: string; kind: IdeaKind; venture_id: string; next_step: string }
const draftOf = (i: Idea): Draft => ({ title: i.title, kind: i.kind, venture_id: i.venture?.id ?? "", next_step: i.next_step });
type Errors = Partial<Record<IdeaField, string>>;

function errorsOf(e: unknown, fallback: string): Errors {
  if (e instanceof ApiError && e.status === 422 && typeof e.detail === "string") return { [ideaFieldOf(e.detail)]: ideaRefusal(e.detail) };
  return { form: errorText(e, fallback) };
}

function FieldError({ text }: { text?: string }) {
  return text ? <p className="vs-error" role="alert"><Icon name="alertSm" size={14} /><span>{text}</span></p> : null;
}

function KindSeg({ value, onChange, disabled }: { value: IdeaKind; onChange: (k: IdeaKind) => void; disabled?: boolean }) {
  return (
    <div className="segmented idea-kind-seg" role="group" aria-label="Kind">
      {KINDS.map((k) => <button key={k} type="button" className={value === k ? "active" : ""} aria-pressed={value === k} disabled={disabled}
        onClick={() => onChange(k)}>{KIND_LABEL[k]}</button>)}
    </div>
  );
}

/** Add idea: saved at once (an owner typed it). The desktop card (116:13436) or the phone sheet (116:13849). */
function AddIdea({ ventures, sheet, onSaved, onCancel }: {
  ventures: Venture[]; sheet: boolean; onSaved: (i: Idea) => void; onCancel: () => void;
}) {
  const [d, setD] = useState<Draft>({ title: "", kind: "money", venture_id: "", next_step: "" });
  const [busy, setBusy] = useState(false);
  const [errs, setErrs] = useState<Errors>({});
  const set = (k: keyof Draft, v: string) => { setD({ ...d, [k]: v }); setErrs({ ...errs, [k === "venture_id" ? "venture" : k]: undefined, form: undefined }); };

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setErrs({});
    try {
      const r = await api.post<{ idea: Idea }>("/api/v2/ideas", {
        title: d.title.trim(), kind: d.kind, venture_id: d.venture_id || null, next_step: d.next_step.trim() });
      onSaved(r.idea);
    } catch (err) { setErrs(errorsOf(err, "Couldn't add the idea. Try again.")); } finally { setBusy(false); }
  }
  return (
    <form className={`idea-add${sheet ? " idea-add-sheet" : " card"}`} onSubmit={save} noValidate aria-label="Add idea">
      <h2>Add idea</h2>
      <div className="idea-add-fields">
        <label className="idea-f idea-f-title">Title<input value={d.title} maxLength={120} onChange={(e) => set("title", e.target.value)}
          aria-invalid={!!errs.title} className={errs.title ? "bad" : ""} autoComplete="off" placeholder="Booking page for small gyms" required /></label>
        <div className="idea-f"><span>Kind</span><KindSeg value={d.kind} onChange={(k) => set("kind", k)} disabled={busy} /></div>
        <label className="idea-f">Venture (optional)<select value={d.venture_id} onChange={(e) => set("venture_id", e.target.value)} aria-invalid={!!errs.venture}>
          <option value="">No venture</option>
          {ventures.map((v) => <option key={v.id} value={v.id}>{v.title}</option>)}
        </select></label>
        <label className="idea-f">Next step<input value={d.next_step} maxLength={1000} onChange={(e) => set("next_step", e.target.value)}
          aria-invalid={!!errs.next_step} className={errs.next_step ? "bad" : ""} autoComplete="off" placeholder="One short line, no amounts" /></label>
        {!sheet && <button type="submit" className="primary idea-add-go" disabled={busy || !d.title.trim()}>Add</button>}
      </div>
      <FieldError text={errs.title} /><FieldError text={errs.kind} /><FieldError text={errs.venture} /><FieldError text={errs.next_step} />
      {errs.form && <p className="note note-error" role="alert">{errs.form}</p>}
      <p className="small muted idea-add-hint">{!d.venture_id && <>{NO_VENTURE_HINT} </>}One next step per idea. No amounts: a title or next
        step with a price or figure is refused. “Money idea” is a kind of idea, a way to earn, never a figure.</p>
      <div className="idea-add-actions">
        {sheet && <button type="submit" className="primary big" disabled={busy || !d.title.trim()}>Add idea</button>}
        <button type="button" className="link strong" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

/** An open idea (116:13849): status, the fields (owners edit them), the linked write-up. */
function IdeaDetail({ idea, owner, ventures, docs, docTitle, onBack, onChanged, openDoc }: {
  idea: Idea; owner: boolean; ventures: Venture[]; docs: DocSummary[]; docTitle: DocTitle;
  onBack: () => void; onChanged: (i: Idea) => void; openDoc: (id: string) => void;
}) {
  const [d, setD] = useState<Draft>(draftOf(idea));
  const [busy, setBusy] = useState(false);
  const [errs, setErrs] = useState<Errors>({});
  const [picking, setPicking] = useState(false);
  useEffect(() => { setD(draftOf(idea)); setErrs({}); setPicking(false); }, [idea]);
  const base = draftOf(idea);
  const dirty = d.title.trim() !== base.title || d.kind !== base.kind || d.venture_id !== base.venture_id || d.next_step.trim() !== base.next_step;
  const set = (k: keyof Draft, v: string) => { setD({ ...d, [k]: v }); setErrs({ ...errs, [k === "venture_id" ? "venture" : k]: undefined, form: undefined }); };

  async function patch(body: Record<string, unknown>) {
    setBusy(true); setErrs({});
    try { onChanged((await api.patch<{ idea: Idea }>(`/api/v2/ideas/${encodeURIComponent(idea.id)}`, body)).idea); }
    catch (e) { setErrs(errorsOf(e, "Couldn't save that. Try again.")); }
    finally { setBusy(false); }
  }
  function saveFields(e: React.FormEvent) {
    e.preventDefault();
    const body: Record<string, unknown> = {};
    if (d.title.trim() !== base.title) body.title = d.title.trim();
    if (d.kind !== base.kind) body.kind = d.kind;
    if (d.venture_id !== base.venture_id) body.venture_id = d.venture_id || null;
    if (d.next_step.trim() !== base.next_step) body.next_step = d.next_step.trim();
    if (Object.keys(body).length) patch(body);
  }
  const parked = parkedLine(idea);
  const linked = idea.document_id ? docs.find((x) => x.id === idea.document_id) ?? null : null;
  const showDoc = idea.document_id !== undefined;  // the outside-hosted account gets no document link at all
  const docId = idea.document_id ?? null;
  return (
    <article className="lead-detail idea-detail">
      <button type="button" className="link back lead-back" onClick={onBack}>‹ Ideas</button>
      <div>
        <h2 className="idea-detail-title">{idea.title}</h2>
        <p className="lead-detail-sub muted">{kindLabel(idea.kind)}{idea.venture ? <VentureChip title={idea.venture.title} />
          : <span className="small">No venture · seen by owners only</span>}</p>
      </div>
      {parked && <p className="idea-parked-box" role="status">{parked}</p>}
      <p className="vs-label">Status</p>
      {owner ? (
        <div className="segmented lead-seg idea-status-seg" role="group" aria-label="Status">
          {IDEA_STATUSES.map((s) => (
            <button key={s} type="button" className={idea.status === s ? "active" : ""} aria-pressed={idea.status === s}
              disabled={busy || dirty} onClick={() => { if (idea.status !== s) patch({ status: s }); }}>{IDEA_STATUS_LABEL[s]}</button>
          ))}
        </div>
      ) : <p className="lead-detail-status"><IdeaPill status={idea.status} /></p>}
      {owner && dirty && <p className="small muted idea-hint" role="status">Save or cancel your changes below before changing the status.</p>}
      {owner ? (
        <form className="idea-edit" onSubmit={saveFields} noValidate>
          <label className="idea-f">Title<input value={d.title} maxLength={120} onChange={(e) => set("title", e.target.value)}
            aria-invalid={!!errs.title} className={errs.title ? "bad" : ""} autoComplete="off" /></label>
          <FieldError text={errs.title} />
          <div className="idea-f"><span>Kind</span><KindSeg value={d.kind} onChange={(k) => set("kind", k)} disabled={busy} /></div>
          <label className="idea-f">Venture (optional)<select value={d.venture_id} onChange={(e) => set("venture_id", e.target.value)} aria-invalid={!!errs.venture}>
            <option value="">No venture</option>
            {idea.venture && !ventures.some((v) => v.id === idea.venture?.id) && <option value={idea.venture.id}>{idea.venture.title}</option>}
            {ventures.map((v) => <option key={v.id} value={v.id}>{v.title}</option>)}
          </select></label>
          {!d.venture_id && <p className="field-hint muted idea-hint">{NO_VENTURE_HINT}</p>}
          <FieldError text={errs.venture} />
          <label className="idea-f">Next step<input value={d.next_step} maxLength={1000} onChange={(e) => set("next_step", e.target.value)}
            aria-invalid={!!errs.next_step} className={errs.next_step ? "bad" : ""} autoComplete="off" placeholder="One short line, no amounts" /></label>
          <FieldError text={errs.next_step} />
          {dirty && (
            <div className="idea-edit-actions">
              <button type="submit" className="primary" disabled={busy || !d.title.trim()}>Save changes</button>
              <button type="button" className="link strong" onClick={() => { setD(base); setErrs({}); }}>Cancel</button>
              {idea.status === "parked" && <span className="small muted">Saving keeps it parked.</span>}
            </div>
          )}
        </form>
      ) : <>
        <p className="vs-label">Next step</p>
        <p className="lead-detail-text">{idea.next_step || <span className="muted">No next step</span>}</p>
      </>}
      {showDoc && <>
        <p className="vs-label">Write-up</p>
        {docId ? (
          <div className="idea-writeup">
            <span className="doc-empty-badge small-badge"><Icon name="doc" size={20} /></span>
            {docTitle === NOT_READABLE ? <span className="grow idea-writeup-text"><b>{NOT_SHARED}</b>
              <span className="small muted">An owner linked a document you can't open.</span></span> : <>
              <span className="grow idea-writeup-text"><b>{docTitle ?? "Linked document"}</b>
                <span className="small muted">Document{linked ? ` · edited ${ago(linked.updated_at)}` : ""}</span></span>
              <button type="button" className="link strong" onClick={() => openDoc(docId)}>Open</button>
            </>}
          </div>
        ) : <p className="small muted idea-nodoc">No write-up linked.</p>}
        {owner && !picking && (
          <button type="button" className="link strong idea-change-doc" onClick={() => setPicking(true)}>
            {idea.document_id ? "Change the linked document" : "Link a write-up"}</button>
        )}
        {owner && picking && (
          <label className="idea-f">Linked document
            <select autoFocus value={idea.document_id ?? ""} disabled={busy}
              onChange={(e) => { setPicking(false); const v = e.target.value || null; if (v !== (idea.document_id ?? null)) patch({ document_id: v }); }}
              onBlur={() => setPicking(false)}>
              <option value="">No write-up</option>
              {docId && !linked && <option value={docId}>{docTitle || NOT_SHARED}</option>}
              {docs.map((x) => <option key={x.id} value={x.id}>{x.title}</option>)}
            </select>
          </label>
        )}
        <FieldError text={errs.document} />
      </>}
      {errs.form && <p className="note note-error" role="alert">{errs.form}</p>}
      <p className="small muted lead-foot">Untouched for 30 days moves an idea to Parked; the app does this on its own (no model).
        {owner ? " Changing the text keeps a parked idea parked: pick Active to wake it. Ideas are never deleted: Done or Parked is the way out."
          : " An owner wakes a parked idea by setting it Active."}</p>
    </article>
  );
}

export default function Ideas({ isOwner, openMore, openDocuments, openDoc }: {
  isOwner: boolean;
  /** Phone: Ideas is a row under More, so the header's back returns there. */
  openMore?: () => void;
  /** Desktop: the Documents sub-tab. */
  openDocuments: () => void;
  /** A linked write-up opens in Documents. */
  openDoc: (id: string) => void;
}) {
  const [ideas, setIdeas] = useState<Idea[] | null>(null);
  const [mineHint, setMineHint] = useState<string | null>(null);
  const [mine, setMine] = useState(false);
  const [status, setStatus] = useState<StatusFilter>("active");
  const [kind, setKind] = useState<IdeaKind | "">("");
  const [venture, setVenture] = useState("");
  const [sel, setSel] = useState<string | null>(null);
  const [adding, setAdding] = useState<"card" | "sheet" | null>(null);
  const [ventures, setVentures] = useState<Venture[]>([]);
  const [myVentures, setMyVentures] = useState<MyVentures["ventures"]>([]);
  const [docs, setDocs] = useState<DocSummary[]>([]);
  const [extraTitles, setExtraTitles] = useState<Record<string, string | null>>({});  // null: 403/404, not readable
  const [docsN, setDocsN] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const r = await api.get<IdeasList>(`/api/v2/ideas${mine ? "?mine=true" : ""}`);
      setIdeas(r.ideas); setMineHint(r.mine_hint); setError(null);
    } catch (e) {
      setError(e instanceof ApiError && e.status === 403 ? "Not in your ventures." : errorText(e, "Couldn't load the ideas."));
      setIdeas((l) => l ?? []);
    }
  }, [mine]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    api.get<MyVentures>("/api/v2/people/me/ventures").then((r) => setMyVentures(r.ventures)).catch(() => { /* the subtitle stays general */ });
    api.get<{ data: DocSummary[] }>(`/api/v2/documents?limit=${DOC_LIMIT}`).then((r) => { setDocs(r.data); setDocsN(docCount(r.data.length, DOC_LIMIT)); })
      .catch(() => { /* titles read one by one; the sub-tab shows no count */ });
    if (isOwner) api.get<{ ventures: Venture[] }>("/api/v2/ventures").then((r) => setVentures(r.ventures)).catch(() => { /* Add idea offers No venture */ });
  }, [isOwner]);

  // A write-up's title: from the documents page, else read on its own (older than the page, or a member's shared one).
  const titles = useMemo(() => {
    const m: Record<string, string | null> = { ...extraTitles };
    docs.forEach((x) => { m[x.id] = x.title; });
    return m;
  }, [docs, extraTitles]);
  const missing = useMemo(() => [...new Set((ideas ?? []).map((i) => i.document_id).filter((x): x is string => !!x && !(x in titles)))], [ideas, titles]);
  useEffect(() => {
    if (!missing.length) return;
    let stop = false;
    Promise.all(missing.map((id) => api.get<{ title: string }>(`/api/v2/documents/${encodeURIComponent(id)}`)
      .then((r) => [id, r.title] as const,
        (e) => [id, e instanceof ApiError && (e.status === 403 || e.status === 404) ? NOT_READABLE : "Linked document"] as const)))
      .then((rows) => { if (!stop) setExtraTitles((t) => ({ ...t, ...Object.fromEntries(rows) })); });
    return () => { stop = true; };
  }, [missing]);
  const titleOf = (i: Idea): DocTitle => (i.document_id ? titles[i.document_id] : undefined);

  const all = useMemo(() => ideas ?? [], [ideas]);
  const pending = isOwner ? all.filter((i) => i.pending) : [];
  const confirmed = all.filter((i) => !i.pending);
  const narrowed = confirmed.filter((i) => (!kind || i.kind === kind) && (!venture || i.venture?.id === venture));
  const count = (s: IdeaStatus) => narrowed.filter((i) => i.status === s).length;
  // Active shows the parked ones under it (they are asleep, not gone); Done only on Done or All.
  const shown = ordered(narrowed.filter((i) => (status === "all" ? true : status === "active" ? i.status !== "done" : i.status === status)));
  const ventureOptions = useMemo(() => {
    const m = new Map<string, string>();
    all.forEach((i) => { if (i.venture) m.set(i.venture.id, i.venture.title); });
    return [...m.entries()].sort((a, b) => a[1].localeCompare(b[1]));
  }, [all]);
  const open = all.find((i) => i.id === sel) ?? null;

  async function decide(id: string, save: boolean) {
    const i = pending.find((x) => x.id === id);
    if (!i) return;
    setBusy(id); setNotice(null); setError(null);
    try {
      if (save) await api.post(`/api/v2/ideas/${encodeURIComponent(id)}/confirm`);
      else await api.del(`/api/v2/ideas/${encodeURIComponent(id)}`);
      setNotice(save ? `“${i.title}” is on the list now.` : `“${i.title}” was discarded.`);
      await load();
    } catch (e) { setError(errorText(e, "Couldn't change that. Try again.")); } finally { setBusy(null); }
  }
  const changed = (i: Idea) => setIdeas((xs) => (xs ? xs.map((x) => (x.id === i.id ? i : x)) : xs));
  const startAdd = () => { setSel(null); setAdding(window.matchMedia("(max-width: 900px)").matches ? "sheet" : "card"); };
  const added = (i: Idea) => { setAdding(null); setNotice(`“${i.title}” was added.`); load(); };
  const clearFilters = () => { setStatus("active"); setKind(""); setVenture(""); };

  const vtitles = myVentures.map((v) => v.title).join(", ");
  const sub = !isOwner
    ? `Read only · your ventures: ${vtitles || "none yet"}. Ask an owner to change an idea.`
    : mine && vtitles ? `Showing my ventures: ${vtitles}. Turn off to see all${ventures.length ? ` ${ventures.length}` : ""}.`
      : `Notes and drafts saved by you, ${orchName()}, Claude and ChatGPT, and your ideas.`;
  const parkedFrom = status === "active" ? shown.findIndex((i) => i.status === "parked") : -1;
  const parkedN = count("parked");

  const filters = (
    <div className="lead-filters idea-filters">
      <div className="segmented lead-seg" role="group" aria-label="Status">
        {(["active", "parked", "done", "all"] as StatusFilter[]).map((s) => (
          <button key={s} type="button" className={status === s ? "active" : ""} aria-pressed={status === s} onClick={() => setStatus(s)}>
            {s === "all" ? "All" : `${IDEA_STATUS_LABEL[s]} · ${count(s)}`}</button>
        ))}
      </div>
      <span className="idea-kind-chips lead-wide">
        <button type="button" className={`idea-chip${kind === "" ? " on" : ""}`} aria-pressed={kind === ""} onClick={() => setKind("")}>All kinds</button>
        {KINDS.map((k) => <button key={k} type="button" className={`idea-chip${kind === k ? " on" : ""}`} aria-pressed={kind === k}
          onClick={() => setKind(kind === k ? "" : k)}>{KIND_FILTER[k]}</button>)}
      </span>
      {ventureOptions.length > 1 && (
        <select className="lead-pill-select lead-venture-select lead-wide" aria-label="Venture" value={venture} onChange={(e) => setVenture(e.target.value)}>
          <option value="">All ventures</option>
          {ventureOptions.map(([id, t]) => <option key={id} value={id}>{t}</option>)}
        </select>
      )}
    </div>
  );

  const rowProps = (i: Idea) => ({ i, docTitle: titleOf(i), active: i.id === sel, onOpen: () => { setAdding(null); setSel(i.id); }, openDoc });
  return (
    <section className="leads ideas">
      <header className="dec-head leads-head">
        {openMore && <button type="button" className="link back lead-head-back lead-narrow" onClick={openMore}>‹ More</button>}
        <div className="grow">
          <h1><span className="lead-wide-i">Documents</span><span className="lead-narrow-i">Ideas</span></h1>
          <p className={`muted small lead-sub${isOwner && !(mine && vtitles) ? " lead-sub-default" : ""}`}>{sub}</p>
        </div>
        {isOwner ? <>
          <MineToggle mine={mine} setMine={setMine} />
          <button type="button" className="primary lead-wide lead-add-btn" onClick={startAdd}>Add idea</button>
        </> : <span className="pill pill-idle vault-pill"><i aria-hidden />Read only</span>}
      </header>
      <DocsSubTabs current="ideas" ideas={ideas ? confirmed.length : null} docs={docsN} onDocuments={openDocuments} onIdeas={() => undefined} />
      {mineHint && <p className="note note-warn small" role="status">{mineHint}</p>}
      {error && <p className="note note-error" role="alert">{error}</p>}
      {notice && <p className="note small" role="status">{notice}</p>}
      {ideas === null && <p className="muted">Loading…</p>}
      {ideas !== null && (
        <div className={`leads-body${open ? " has-detail" : ""}`}>
          <div className="leads-list">
            {confirmed.length > 0 && filters}
            {adding === "card" && <AddIdea ventures={ventures} sheet={false} onSaved={added} onCancel={() => setAdding(null)} />}
            {pending.length > 0 && <PendingBlock busy={busy} intro={PENDING_INTRO()}
              items={pending.map((i) => ({ id: i.id, title: i.title, next: i.next_step, from: pendingIdeaFrom(i), created_at: i.created_at }))}
              onSave={(id) => decide(id, true)} onDiscard={(id) => decide(id, false)} />}
            {confirmed.length === 0 ? (
              <div className="lead-empty">
                <h3>No ideas yet</h3>
                {isOwner ? <>
                  <p className="small muted">Add a money idea (a way to earn) or a web-app idea here, or tell {orchName()} “save an idea: a booking page for small
                    gyms”. Each idea gets one next step and, if you like, a write-up from Documents.</p>
                  {adding !== "card" && <button type="button" className="primary" onClick={startAdd}>Add idea</button>}
                </> : <p className="small muted">No ideas in your ventures yet.</p>}
              </div>
            ) : shown.length === 0 ? (
              <Empty>No ideas match these filters. <button type="button" className="link strong" onClick={clearFilters}>Clear filters</button></Empty>
            ) : <>
              <div className="card idea-table">
                <div className="idea-heads" aria-hidden><span>Idea</span><span>Venture</span><span>Next step</span><span>Write-up</span>
                  <span className="idea-col-status">Status</span></div>
                <ul className="idea-rows">{shown.map((i, n) => (
                  <IdeaCardWithHead key={i.id} head={n === parkedFrom ? `Parked · ${parkedN}` : null}><IdeaRow {...rowProps(i)} /></IdeaCardWithHead>
                ))}</ul>
                <p className="small muted lead-table-foot">Untouched for 30 days moves an idea to Parked; the app does this on its own (no model).
                  {isOwner ? " Open a parked idea and pick Active to wake it." : ""} A write-up is a document{isOwner ? " you link" : ""}; it opens in Documents.</p>
              </div>
              <ul className="idea-cards">
                {shown.map((i, n) => (
                  <IdeaCardWithHead key={i.id} head={n === parkedFrom ? `Parked · ${parkedN}` : null}><IdeaCard {...rowProps(i)} /></IdeaCardWithHead>
                ))}
              </ul>
            </>}
            {isOwner && confirmed.length > 0 && <button type="button" className="primary big lead-narrow lead-add-big" onClick={startAdd}>Add idea</button>}
          </div>
          {open && (
            <div className="split-detail leads-detail">
              <IdeaDetail idea={open} owner={isOwner} ventures={ventures} docs={docs} docTitle={titleOf(open)} onBack={() => setSel(null)}
                onChanged={changed} openDoc={openDoc} />
            </div>
          )}
        </div>
      )}
      {adding === "sheet" && (
        <Overlay label="Add idea" onClose={() => setAdding(null)} className="idea-sheet">
          <AddIdea ventures={ventures} sheet onSaved={added} onCancel={() => setAdding(null)} />
        </Overlay>
      )}
    </section>
  );
}

/** The "PARKED · 1" heading before the first parked row or card under Active (the Active count is active ideas only). */
function IdeaCardWithHead({ head, children }: { head: string | null; children: React.ReactNode }) {
  return <>{head && <li className="idea-group-head" aria-hidden>{head}</li>}{children}</>;
}
