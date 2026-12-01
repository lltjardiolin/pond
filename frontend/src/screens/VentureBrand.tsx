// Settings → Ventures → <venture> → Brand (Release 3.10 Task 11; owners only). The venture's brand
// note (the owner's own words are saved directly; an agent's answer kept from a card is outside text until the owner
// saves it as their own, which clears its mark), the stale line after 90 days, one logo (PNG or JPG, at most 2 MB) and
// one hint on how the orchestrator gets the brand from the venture's agent. The note is shown as text only, never as
// HTML.
import { useCallback, useEffect, useRef, useState } from "react";
import { brandApi, errorText, type BrandNote } from "../api";
import { ConfirmDialog } from "../ConfirmDialog";
import { Icon } from "../icons";
import { setLeaveGuard } from "../leaveGuard";
import { localLabel } from "../localtime";
import {
  BRAND_LABEL, brandHint, brandLead, brandStale, brandWrittenBy, LOGO_NONE, LOGO_REMOVED, LOGO_SAVED, logoProblem, logoSize,
  NOTE_EMPTY, NOTE_MAX, NOTE_SAVED, noteCount, REMOVE_LOGO_BODY, REMOVE_LOGO_TITLE, SAVE_AS_YOURS, staleLine,
} from "../studioText";

type Msg = { text: string; error?: boolean } | null;
const Note = ({ msg }: { msg: Msg }) => msg
  ? <p className={`note small${msg.error ? " note-error" : ""}`} role={msg.error ? "alert" : "status"}>{msg.text}</p> : null;
const DISCARD = { title: "Discard your brand note changes?", body: "Your edits to the note are not saved yet." };

export default function VentureBrand({ venture, onBack }: { venture: { id: string; title: string }; onBack: () => void }) {
  const [note, setNote] = useState<BrandNote | null>(null);
  const [draft, setDraft] = useState("");
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<Msg>(null);
  const [logoMsg, setLogoMsg] = useState<Msg>(null);
  const [logoKey, setLogoKey] = useState(0);
  const [askRemove, setAskRemove] = useState(false);
  const [askBack, setAskBack] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const dirty = useRef(false);

  const load = useCallback(async () => {
    try { const n = await brandApi.get(venture.id); setNote(n); setDraft(n.text); setLoadErr(null); }
    catch (e) { setLoadErr(errorText(e, "Couldn't load the brand note.")); }
  }, [venture.id]);
  useEffect(() => { void load(); }, [load]);

  dirty.current = note !== null && draft.trim() !== note.text;
  useEffect(() => {
    setLeaveGuard(() => dirty.current, DISCARD);
    const onUnload = (e: BeforeUnloadEvent) => { if (dirty.current) e.preventDefault(); };
    addEventListener("beforeunload", onUnload);
    return () => { setLeaveGuard(null); removeEventListener("beforeunload", onUnload); };
  }, []);

  const back = () => { if (dirty.current) setAskBack(true); else onBack(); };

  async function save() {
    setBusy(true);
    setMsg(null);
    try {
      const n = await brandApi.save(venture.id, draft);
      setNote(n); setDraft(n.text);
      setMsg({ text: n.text ? NOTE_SAVED : "Brand note cleared." });
    } catch (e) { setMsg({ text: errorText(e, "Couldn't save the brand note. Try again."), error: true }); }
    finally { setBusy(false); }
  }

  async function upload(file: File) {
    const problem = logoProblem(file);
    if (problem) { setLogoMsg({ text: problem, error: true }); return; }
    setBusy(true);
    setLogoMsg(null);
    try {
      const r = await brandApi.uploadLogo(venture.id, file);
      setNote((n) => (n ? { ...n, logo: r.logo } : n));
      setLogoKey((k) => k + 1);
      setLogoMsg({ text: LOGO_SAVED });
    } catch (e) { setLogoMsg({ text: errorText(e, "Couldn't upload the logo. Try again."), error: true }); }
    finally { setBusy(false); if (picker.current) picker.current.value = ""; }
  }

  async function removeLogo() {
    setBusy(true);
    setLogoMsg(null);
    try {
      await brandApi.removeLogo(venture.id);
      setNote((n) => (n ? { ...n, logo: null } : n));
      setAskRemove(false);
      setLogoMsg({ text: LOGO_REMOVED });
    } catch (e) { setAskRemove(false); setLogoMsg({ text: errorText(e, "Couldn't remove the logo. Try again."), error: true }); }
    finally { setBusy(false); }
  }

  const head = (
    <>
      <button type="button" className="link pond-back" onClick={back}><Icon name="back" size={16} />Ventures</button>
      <div className="brand-head"><h2 className="grow">{venture.title} · {BRAND_LABEL}</h2></div>
      <p className="muted small">{brandLead()}</p>
    </>
  );
  if (!note) return <section className="r3-card brand-page">{head}
    {loadErr ? <p className="note note-error small" role="alert">{loadErr}</p> : <p className="small muted">Loading…</p>}</section>;

  const has = note.text !== "";
  const stale = has && brandStale(note.updated_at);
  const over = draft.length > NOTE_MAX;
  // An agent's note saved unchanged becomes the owner's own: Save stays on for it.
  const canSave = !busy && !over && (dirty.current || (note.outside && has));
  return (
    <section className="r3-card brand-page" aria-label={`${venture.title} brand`}>
      {head}
      <div className="brand-block">
        <div className="brand-note-head">
          <b className="grow">Brand note</b>
          {has && <span className={`pill vault-pill ${note.outside ? "pill-warn" : "pill-ok"}`}><i aria-hidden />
            {brandWrittenBy(note)}</span>}
        </div>
        {has && note.updated_at && <p className="small muted">Saved {localLabel(note.updated_at)}.</p>}
        {!has && <p className="small muted">{NOTE_EMPTY}</p>}
        {has && note.outside && <p className="card-suggested"><Icon name="alert" size={14} /><span>{SAVE_AS_YOURS}</span></p>}
        {stale && <p className="note note-warn small">{staleLine(note.agent)}</p>}
        <label className="brand-note-label">
          <span className="sr-only">Brand note for {venture.title}</span>
          <textarea rows={10} value={draft} disabled={busy} aria-invalid={over} onChange={(e) => setDraft(e.target.value)}
            placeholder={"Voice: plain and warm. Words we use: …\nColours: #0B3D2E, #F2C14E\nFonts: …\nTagline: …"} />
        </label>
        <p className={`small${over ? " ind-text-bad" : " muted"}`}>{noteCount(draft)}{over && " · A brand note is at most 4,000 characters."}</p>
        <div className="row">
          <button type="button" className="primary" disabled={!canSave} onClick={() => void save()}>{busy ? "Saving…" : "Save"}</button>
          {dirty.current && <button type="button" disabled={busy} onClick={() => setDraft(note.text)}>Cancel</button>}
        </div>
        <Note msg={msg} />
        <p className="small muted brand-hint">{brandHint(note.agent, venture.title)}</p>
      </div>
      <div className="brand-block">
        <div className="brand-note-head"><b className="grow">Logo</b>
          {note.logo && <span className="small muted">{note.logo.mime === "image/png" ? "PNG" : "JPG"} · {logoSize(note.logo.size)}</span>}</div>
        {note.logo
          ? <div className="brand-logo-box"><img key={logoKey} className="brand-logo-preview" src={`${brandApi.logoUrl(venture.id)}?v=${logoKey}`}
              alt={`${venture.title} logo`} /></div>
          : <p className="small muted">{LOGO_NONE}</p>}
        <input ref={picker} type="file" hidden accept=".png,.jpg,.jpeg,image/png,image/jpeg"
          onChange={(e) => { const f = e.target.files?.[0]; if (f) void upload(f); }} />
        <div className="row">
          <button type="button" disabled={busy} onClick={() => picker.current?.click()}><Icon name="upload" size={16} />
            {note.logo ? "Replace" : "Upload"}</button>
          {note.logo && <button type="button" className="danger" disabled={busy} onClick={() => setAskRemove(true)}>Remove</button>}
        </div>
        <Note msg={logoMsg} />
      </div>
      {askRemove && <ConfirmDialog title={REMOVE_LOGO_TITLE} body={REMOVE_LOGO_BODY} confirm="Remove" danger busy={busy}
        onConfirm={removeLogo} onClose={() => setAskRemove(false)} />}
      {askBack && <ConfirmDialog title={DISCARD.title} body={DISCARD.body} confirm="Discard changes" cancel="Keep editing" danger
        onConfirm={() => { setAskBack(false); dirty.current = false; onBack(); }} onClose={() => setAskBack(false)} />}
    </section>
  );
}
