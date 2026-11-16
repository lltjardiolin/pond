// Apollo results in an orchestrator answer (Release 3.4 Task 12, Figma 124:14587): the rows of the answer that cite an Apollo
// record, in a dashed untrusted block with the UNKNOWN chip and "Save as lead" on each row, and the notice that
// replaces them once the 24-hour purge ran. Names and companies are the orchestrator's wording of Apollo's data: untrusted text,
// rendered as React text only. Saving uses the Leads rules (leads.save) through POST /api/v2/leads/from-apollo, which
// takes the Apollo id from the turn's own citation and keeps the apollo mark on the lead.
import { useEffect, useState } from "react";
import { api, ApiError, errorText, type Lead, type Turn, type Venture } from "./api";
import { TrustChip } from "./components";
import { apolloPrefill, apolloRows, purgeText, type ApolloRow } from "./connectText";
import { Icon } from "./icons";
import { fieldOf, refusalText } from "./leadText";

import { orchName } from "./orchestrator.ts";
let venturesOnce: Promise<Venture[]> | null = null;
const loadVentures = () => {
  venturesOnce ??= api.get<{ ventures: Venture[] }>("/api/v2/ventures").then((r) => r.ventures).catch(() => {
    venturesOnce = null;
    return [];
  });
  return venturesOnce;
};

function SaveForm({ turnId, row, onSaved, onCancel }: {
  turnId: string; row: ApolloRow; onSaved: (l: Lead) => void; onCancel: () => void;
}) {
  const [name, setName] = useState(() => apolloPrefill(row).name);
  const [company, setCompany] = useState(() => apolloPrefill(row).company);
  const [ventureId, setVentureId] = useState("");
  const [nextStep, setNextStep] = useState("");
  const [ventures, setVentures] = useState<Venture[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    loadVentures().then((v) => { if (live) setVentures(v); });
    return () => { live = false; };
  }, []);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await api.post<{ lead: Lead }>("/api/v2/leads/from-apollo", {
        turn_id: turnId, citation: row.id, name: name.trim(), company: company.trim(), venture_id: ventureId || null,
        next_step: nextStep.trim() });
      onSaved(r.lead);
    } catch (err) {
      if (err instanceof ApiError && err.status === 422 && typeof err.detail === "string" && fieldOf(err.detail) !== "form") {
        setError(refusalText(err.detail));
      } else if (err instanceof ApiError && err.status === 409) {
        setError(`${name.trim()}${company.trim() ? ` at ${company.trim()}` : ""} is already a lead. Open Leads to see it.`);
      } else setError(errorText(err, "Couldn't save the lead. Try again."));
    } finally { setBusy(false); }
  }

  return (
    <form className="apollo-save" onSubmit={save} noValidate>
      <p className="small muted">{row.record === "company" ? `Type who to follow up with at this company. The company name is Apollo’s, as ${orchName()} wrote it.`
        : `Check the name and company: they are Apollo’s, as ${orchName()} wrote them.`}</p>
      <label>Name<input value={name} maxLength={200} autoComplete="off" onChange={(e) => setName(e.target.value)} /></label>
      <label>Company<input value={company} maxLength={400} autoComplete="off" onChange={(e) => setCompany(e.target.value)} /></label>
      <label>Venture<select value={ventureId} onChange={(e) => setVentureId(e.target.value)}>
        <option value="">No venture</option>
        {(ventures ?? []).map((v) => <option key={v.id} value={v.id}>{v.title}</option>)}
      </select></label>
      <label>Next step (optional)<input value={nextStep} maxLength={1000} autoComplete="off" onChange={(e) => setNextStep(e.target.value)} /></label>
      {error && <p className="note small note-error" role="alert">{error}</p>}
      <div className="apollo-save-actions">
        <button type="submit" className="primary" disabled={busy || !name.trim()}>{busy ? "Saving…" : "Save lead"}</button>
        <button type="button" className="link strong" disabled={busy} onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

/** The "From Apollo" block under an answer that cites Apollo records (nothing when it cites none). */
export function ApolloResults({ turn }: { turn: Pick<Turn, "id" | "answer" | "citations"> }) {
  const rows = apolloRows(turn.answer, turn.citations);
  const [open, setOpen] = useState<string | null>(null);
  const [saved, setSaved] = useState<Record<string, string>>({});
  if (!rows.length) return null;
  return (
    <div className="apollo-block" aria-label="Results from Apollo">
      <div className="apollo-head"><b className="grow">From Apollo</b><TrustChip label="UNKNOWN" /></div>
      <ul className="apollo-rows">
        {rows.map((r) => (
          <li key={r.id} className="apollo-row">
            <div className="apollo-row-main">
              <div className="grow">
                <b>{r.name}</b>
                {r.rest && <span className="small muted block">{r.rest}</span>}
              </div>
              {saved[r.id] !== undefined
                ? <span className="pill pill-ok vault-pill"><i aria-hidden />Saved{saved[r.id] ? ` · ${saved[r.id]}` : ""}</span>
                : open !== r.id && <button type="button" onClick={() => setOpen(r.id)}>Save as lead</button>}
            </div>
            {open === r.id && saved[r.id] === undefined && (
              <SaveForm turnId={turn.id} row={r} onCancel={() => setOpen(null)}
                onSaved={(l) => { setSaved((s) => ({ ...s, [r.id]: l.venture?.title ?? "" })); setOpen(null); }} />
            )}
          </li>
        ))}
      </ul>
      <p className="small muted">{rows.length} shown, for 24 hours. No phones or personal emails; a work email only when Apollo
        marks it verified. Saved leads stay in Leads.</p>
    </div>
  );
}

/** What replaces an answer whose Apollo results the 24-hour purge removed. */
export function ApolloPurged({ at }: { at: string }) {
  return (
    <div className="apollo-purged" role="note">
      <Icon name="lockKey" size={20} />
      <p className="small muted">{purgeText(at)}</p>
    </div>
  );
}
