// Release 3.6 Task 5: thumbs up/down under a finished orchestrator answer, then an optional one-line note (Save / Skip). The
// rating is saved at the tap; the note is added to it. Only for the owner's review in Settings → the orchestrator feedback.
import { useEffect, useRef, useState } from "react";
import { api, errorText } from "./api";
import { feedbackBody, NOTE_CHARS, NOTE_PLACEHOLDER, noteOut, SAVED_MS, SAVED_TEXT, tapped, type Feedback, type Rating } from "./orchFeedback.ts";

export default function OrchRating({ turnId, feedback, onChange, noNote = false }: {
  turnId: string; feedback: Feedback | null | undefined; onChange: (f: Feedback | null) => void;
  /** An answer already purged of Apollo results keeps no note (the server drops it), so none is asked for. */
  noNote?: boolean;
}) {
  const [noteOpen, setNoteOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const field = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (!saved) return;
    const t = window.setTimeout(() => setSaved(false), SAVED_MS);
    return () => window.clearTimeout(t);
  }, [saved]);
  useEffect(() => { if (noteOpen) field.current?.focus(); }, [noteOpen]);

  const put = async (rating: Rating | 0, note: string | null | undefined) => {
    setErr(null); setBusy(true);
    try {
      const r = await api.put<{ feedback: Feedback | null }>(`/api/v2/orchestrator/turns/${encodeURIComponent(turnId)}/feedback`,
        feedbackBody(rating, note));
      onChange(r.feedback);
      return r.feedback;
    } catch (e) {
      setErr(errorText(e, "Couldn't save that. Try again."));
      return undefined;
    } finally { setBusy(false); }
  };

  async function tap(thumb: Rating) {
    const next = tapped(feedback?.rating, thumb);
    setSaved(false);
    const r = await put(next, feedback?.note);
    if (r === undefined) return;
    if (r && !noNote) { setDraft(r.note ?? ""); setNoteOpen(true); } else { setNoteOpen(false); if (r) setSaved(true); }
  }

  async function save() {
    if (!feedback) return;
    const r = await put(feedback.rating, noteOut(draft));
    if (r !== undefined) { setNoteOpen(false); setSaved(true); }
  }

  const rating = feedback?.rating ?? null;
  return (
    <div className="loki-rate">
      <div className="loki-rate-row">
        <button type="button" className={`loki-thumb${rating === 1 ? " on" : ""}`} aria-label="Good answer" aria-pressed={rating === 1}
          disabled={busy} onClick={() => tap(1)}><span aria-hidden>👍</span></button>
        <button type="button" className={`loki-thumb${rating === -1 ? " on" : ""}`} aria-label="Bad answer" aria-pressed={rating === -1}
          disabled={busy} onClick={() => tap(-1)}><span aria-hidden>👎</span></button>
        {!noteOpen && feedback?.note && <span className="small muted loki-rate-note">“{feedback.note}”</span>}
        {saved && <span className="small muted" role="status">{SAVED_TEXT}</span>}
      </div>
      {noteOpen && feedback && (
        <form className="loki-rate-form" onSubmit={(e) => { e.preventDefault(); save(); }}>
          <input ref={field} value={draft} maxLength={NOTE_CHARS} placeholder={NOTE_PLACEHOLDER} aria-label="Note for this rating"
            onChange={(e) => setDraft(e.target.value)} onKeyDown={(e) => { if (e.key === "Escape") setNoteOpen(false); }} />
          <button type="submit" className="primary" disabled={busy}>Save</button>
          <button type="button" disabled={busy} onClick={() => setNoteOpen(false)}>Skip</button>
        </form>
      )}
      {err && <p className="small warn" role="alert">{err}</p>}
    </div>
  );
}
