// Leads (Release 3.4, spec 18.1, Figma row 12: 110:12536, 112:12666, 112:12914, 113:12964, 113:13093, 113:13189,
// 113:13297): who each venture is talking to, one next step, when we last heard, and a status. Not a CRM: no prices or
// deal values. Owners see every lead, the pending block ("Waiting for your OK"), Add lead and the edits; a member reads
// the confirmed leads of their ventures only, without the address or who saved it. Names, companies and next steps can
// come from mail or Apollo: untrusted text, rendered as React text only.
import { useCallback, useEffect, useMemo, useState } from "react";
import { api, ApiError, errorText, type Lead, type LeadStatus, type LeadsList, type MyVentures, type Venture } from "../api";
import { Empty, MineToggle, TrustChip } from "../components";
import { Icon } from "../icons";
import {
  contactLine, contactText, duplicateText, fieldOf, followUpAsk, isStale, leadDay, leadTitle, pendingExpiry, pendingFrom,
  refusalText, sameLead, sourceDetail, sourceLabel, STALE_DAYS, STATUS_LABEL, STATUSES, staleBanner, type LeadField,
} from "../leadText";
import type { DecisionLink } from "./Decisions";

import { orchName } from "../orchestrator.ts";
/** A link into Leads: the stale filter from Catch me up, or one lead (from Mail). */
export interface LeadsFocus { stale?: boolean; fromCatchup?: boolean; lead?: string; n: number }
type StatusFilter = LeadStatus | "all";

export const VentureChip = ({ title }: { title: string }) => <span className="lead-venture">{title}</span>;
const PENDING_INTRO = () => `${orchName()} found these after reading mail or an Apollo search, so they wait for you. Save keeps one as a lead; `
  + "Discard deletes it. Anything not saved is deleted after 7 days.";

function StatusPill({ status }: { status: LeadStatus }) {
  const tone = status === "active" || status === "won" ? "pill-ok" : "pill-idle";
  return <span className={`pill ${tone} vault-pill`}><i aria-hidden />{STATUS_LABEL[status]}</span>;
}

function Contact({ l }: { l: Lead }) {
  const stale = isStale(l);
  return (
    <span className="lead-contact">
      <span className={`lead-contact-line${stale ? " warn" : ""}`}>{stale && <i aria-hidden className="lead-dot" />}{contactText(l)}</span>
      {l.last_contact && <TrustChip label={l.last_contact.label} />}
    </span>
  );
}

/** Desktop table row (R3.4 / Lead row, 109:12471). No email column. */
function LeadRow({ l, owner, onOpen }: { l: Lead; owner: boolean; onOpen: () => void }) {
  const detail = sourceDetail(l, owner);
  return (
    <li>
      <button type="button" className={`lead-row${isStale(l) ? " stale" : ""}`} onClick={onOpen}>
        <span className="lead-col-lead"><b>{l.name}</b>{l.company && <span className="muted">{l.company}</span>}</span>
        <span className="lead-col-venture">{l.venture ? <VentureChip title={l.venture.title} /> : <span className="muted small">None</span>}</span>
        <span className="lead-col-source"><span>{sourceLabel(l.source)}</span>{detail && <span className="muted">{detail}</span>}</span>
        <span className="lead-col-next">{l.next_step || <span className="muted">No next step</span>}</span>
        <span className="lead-col-contact"><Contact l={l} /></span>
        <span className="lead-col-status"><StatusPill status={l.status} /></span>
      </button>
    </li>
  );
}

/** Phone card and the desktop master list (R3.4 / Lead card, 109:12507). */
export function LeadCard({ l, active, onOpen }: { l: Lead; active?: boolean; onOpen: () => void }) {
  const stale = isStale(l);
  return (
    <li>
      <button type="button" className={`lead-card${stale ? " stale" : ""}${active ? " active" : ""}`} aria-current={active} onClick={onOpen}>
        <span className="lead-card-top"><b className="grow">{l.name}</b><StatusPill status={l.status} /></span>
        <span className="lead-card-sub muted">{[l.company, sourceLabel(l.source)].filter(Boolean).join(" · ")}
          {l.venture && <VentureChip title={l.venture.title} />}</span>
        {l.next_step && <span className="lead-card-next">Next: {l.next_step}</span>}
        <span className="lead-card-contact">
          <span className={`lead-contact-line${stale ? " warn" : " muted"}`}>{stale && <i aria-hidden className="lead-dot" />}{contactLine(l)}</span>
          {l.last_contact && <TrustChip label={l.last_contact.label} />}
        </span>
      </button>
    </li>
  );
}

/** A row of "Waiting for your OK": what the orchestrator saved from outside text, shown in full (never clipped). */
export interface PendingRow { id: string; title: string; next?: string; from: string; created_at: string }

/** "Waiting for your OK" (R3.4 / Pending item, 109:12508): owners only. Shared by Leads and Ideas. */
export function PendingBlock({ items, intro, busy, onSave, onDiscard }: {
  items: PendingRow[]; intro: string; busy: string | null; onSave: (id: string) => void; onDiscard: (id: string) => void;
}) {
  const now = Date.now();
  return (
    <section className="lead-pending" aria-label="Waiting for your OK">
      <div className="lead-pending-head"><h2 className="grow">Waiting for your OK</h2>
        <span className="pill lead-count-pill vault-pill"><i aria-hidden />{items.length}</span></div>
      <p className="small muted lead-pending-lead">{intro}</p>
      <ul className="lead-pending-list">
        {items.map((r) => (
          <li key={r.id} className="lead-pending-item">
            <div className="lead-pending-text">
              <b>{r.title}</b>
              {r.next && <span className="lead-pending-next">Next: {r.next}</span>}
              <span className="small muted">{r.from}</span>
              <span className="lead-pending-chips"><TrustChip label="UNKNOWN" /><span className="small muted">{pendingExpiry(r.created_at, now)}</span></span>
            </div>
            <div className="lead-pending-actions">
              <button type="button" className="primary" disabled={busy !== null} onClick={() => onSave(r.id)}>Save</button>
              <button type="button" className="lead-discard" disabled={busy !== null} onClick={() => onDiscard(r.id)}>Discard</button>
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}

function historyOf(l: Lead) {
  const rows: { key: string; at: string; text: string; label: "VERIFIED" | "AGENT-REPORTED" | "OWNER-CONFIRMED" | "UNKNOWN" }[] = [];
  if (l.last_contact) {
    rows.push({ key: "contact", at: l.last_contact.at, label: l.last_contact.label,
      text: l.last_contact.by === "mail" ? `Last mail with ${l.name}` : `${l.venture ? `The ${l.venture.title} agent` : "An agent"} replied about this lead` });
  }
  const how = l.source === "mail" ? "from mail" : l.source === "apollo" ? "from an Apollo search" : "by hand";
  rows.push({ key: "saved", at: l.created_at, label: l.pending ? "UNKNOWN" : "OWNER-CONFIRMED",
    text: l.pending ? `${orchName()} found this lead ${how}` : `Saved ${how}` });
  return rows;
}

function LeadDetail({ lead, owner, onBack, onChanged, openOrch }: {
  lead: Lead; owner: boolean; onBack: () => void; onChanged: (l: Lead) => void; openOrch: (link: DecisionLink) => void;
}) {
  const [step, setStep] = useState(lead.next_step);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { setStep(lead.next_step); setError(null); }, [lead.id, lead.next_step]);
  const dirty = step.trim() !== lead.next_step;

  async function patch(body: Partial<Pick<Lead, "status" | "next_step">>) {
    setBusy(true); setError(null);
    try { onChanged((await api.patch<{ lead: Lead }>(`/api/v2/leads/${encodeURIComponent(lead.id)}`, body)).lead); }
    catch (e) { setError(e instanceof ApiError && typeof e.detail === "string" ? refusalText(e.detail) : errorText(e, "Couldn't save that. Try again.")); }
    finally { setBusy(false); }
  }
  const ask = () => openOrch({ ask: followUpAsk(lead) });
  const c = lead.last_contact;
  return (
    <article className="lead-detail">
      <button type="button" className="link back lead-back" onClick={onBack}>‹ Leads</button>
      <div className="lead-detail-head">
        <div className="grow">
          <h2>{lead.name}</h2>
          <p className="lead-detail-sub muted">{lead.company && <span>{lead.company}</span>}{lead.venture && <VentureChip title={lead.venture.title} />}</p>
        </div>
        {owner && <button type="button" className="lead-wide lead-ask" onClick={ask}>Ask {orchName()} to draft a follow-up</button>}
      </div>
      <p className="vs-label">Status</p>
      {owner ? (
        <div className="segmented lead-seg" role="group" aria-label="Status">
          {STATUSES.map((s) => (
            <button key={s} type="button" className={lead.status === s ? "active" : ""} aria-pressed={lead.status === s}
              disabled={busy} onClick={() => { if (lead.status !== s) patch({ status: s }); }}>{STATUS_LABEL[s]}</button>
          ))}
        </div>
      ) : <p className="lead-detail-status"><StatusPill status={lead.status} /></p>}
      <p className="vs-label">Next step</p>
      {owner ? (
        <form className="lead-step" onSubmit={(e) => { e.preventDefault(); if (dirty) patch({ next_step: step.trim() }); }}>
          <input value={step} maxLength={1000} aria-label="Next step" aria-invalid={!!error}
            className={error ? "bad" : ""} onChange={(e) => setStep(e.target.value)} placeholder="One short line, no amounts" />
          <span className="lead-step-actions">
            <button type="submit" className="primary" disabled={busy || !dirty}><span className="lead-wide-i">Save</span><span className="lead-narrow-i">Save next step</span></button>
            {dirty && <button type="button" className="link strong" onClick={() => setStep(lead.next_step)}>Cancel</button>}
          </span>
        </form>
      ) : <p className="lead-detail-text">{lead.next_step || <span className="muted">No next step</span>}</p>}
      {error && <p className="vs-error" role="alert"><Icon name="alertSm" size={14} />{error}</p>}
      <div className="lead-facts">
        <div className="lead-fact">
          <p className="vs-label">Last contact</p>
          <b>{c ? contactText(lead) : "No contact yet"}</b>
          {c && <span className="small muted">{leadDay(c.at)}, {c.by === "mail" ? "from the mail dates" : "from an agent's reply"}</span>}
          {!c && isStale(lead) && <span className="small warn">{contactText(lead)} since it was saved</span>}
          {c && <TrustChip label={c.label} />}
        </div>
        <div className="lead-fact">
          <p className="vs-label">Source</p>
          <b>{sourceLabel(lead.source)}</b>
          {owner && <span className="small muted">{lead.saved_by ? `Saved by ${lead.saved_by}, ${leadDay(lead.created_at)}` : `Saved ${leadDay(lead.created_at)}`}</span>}
          {!lead.pending && <TrustChip label="OWNER-CONFIRMED" />}
        </div>
        {owner && (
          <div className="lead-fact">
            <p className="vs-label">Email</p>
            <b className="lead-email">{lead.email || "No address"}</b>
            <span className="small muted">{lead.source === "mail" ? "From the thread. " : ""}Owners only; members never see it.</span>
          </div>
        )}
      </div>
      <p className="vs-label">History</p>
      <ul className="lead-history">
        {historyOf(lead).map((h) => (
          <li key={h.key}><span className="small muted lead-history-day">{leadDay(h.at)}</span><span className="grow">{h.text}</span>
            <TrustChip label={h.label} /></li>
        ))}
      </ul>
      {owner && <button type="button" className="big lead-narrow lead-ask-big" onClick={ask}>Ask {orchName()} to draft a follow-up</button>}
      <p className="small muted lead-foot">{owner ? `${orchName()}'s draft requests take the name from this list, and nothing is sent without your card. ` : ""}
        Leads are never deleted: Lost or Parked is the way out. No prices or deal values: a next step with an amount is refused.</p>
    </article>
  );
}

interface Draft { name: string; company: string; venture_id: string; next_step: string; email: string }
const EMPTY: Draft = { name: "", company: "", venture_id: "", next_step: "", email: "" };

/** Add lead (113:13093): saved at once as source "owner". A 409 shows under Name, a 422 under its field. */
function AddLead({ ventures, leads, onSaved, onCancel, onOpen }: {
  ventures: Venture[]; leads: Lead[]; onSaved: (l: Lead) => void; onCancel: () => void; onOpen: (id: string) => void;
}) {
  const [d, setD] = useState<Draft>(EMPTY);
  const [busy, setBusy] = useState(false);
  const [errs, setErrs] = useState<Partial<Record<LeadField, string>>>({});
  const [dup, setDup] = useState<Lead | null>(null);
  const set = (k: keyof Draft) => (e: { target: { value: string } }) => { setD({ ...d, [k]: e.target.value }); setErrs({ ...errs, [k === "venture_id" ? "venture" : k]: undefined }); if (k === "name" || k === "company") setDup(null); };

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setErrs({}); setDup(null);
    try {
      const r = await api.post<{ lead: Lead }>("/api/v2/leads", {
        name: d.name.trim(), company: d.company.trim(), venture_id: d.venture_id || null, next_step: d.next_step.trim(),
        email: d.email.trim() || null });
      onSaved(r.lead);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        const existing = sameLead(leads, d.name, d.company);
        setDup(existing);
        setErrs({ name: duplicateText(existing, typeof err.detail === "string" ? err.detail : "already a lead") });
      } else if (err instanceof ApiError && err.status === 422 && typeof err.detail === "string") {
        setErrs({ [fieldOf(err.detail)]: refusalText(err.detail) });
      } else setErrs({ form: errorText(err, "Couldn't save the lead. Try again.") });
    } finally { setBusy(false); }
  }
  const err = (k: LeadField) => errs[k] && <p className="vs-error" role="alert"><Icon name="alertSm" size={14} /><span>{errs[k]}
    {k === "name" && dup && <> <button type="button" className="link strong lead-open-dup" onClick={() => onOpen(dup.id)}>Open it instead.</button></>}</span></p>;
  return (
    <div className="lead-add">
      <button type="button" className="link back lead-back" onClick={onCancel}>‹ Leads</button>
      <h2 className="lead-add-title">Add lead</h2>
      <p className="small muted lead-add-lead">Saved at once and marked OWNER-CONFIRMED, because you typed it.</p>
      <form className="card lead-form" onSubmit={save} noValidate>
        <label>Name<input value={d.name} maxLength={200} onChange={set("name")} aria-invalid={!!errs.name} className={errs.name ? "bad" : ""}
          autoComplete="off" required /></label>
        {err("name")}
        <label>Company<input value={d.company} maxLength={400} onChange={set("company")} aria-invalid={!!errs.company} className={errs.company ? "bad" : ""} autoComplete="off" /></label>
        {err("company")}
        <label>Venture<select value={d.venture_id} onChange={set("venture_id")} aria-invalid={!!errs.venture}>
          <option value="">No venture</option>
          {ventures.map((v) => <option key={v.id} value={v.id}>{v.title}</option>)}
        </select></label>
        {err("venture")}
        <label>Next step<input value={d.next_step} maxLength={1000} onChange={set("next_step")} aria-invalid={!!errs.next_step}
          className={errs.next_step ? "bad" : ""} autoComplete="off" /></label>
        {err("next_step")}
        <label>Work email (optional)<input type="email" value={d.email} maxLength={400} onChange={set("email")} aria-invalid={!!errs.email}
          className={errs.email ? "bad" : ""} placeholder="name@company.example" autoComplete="off" /></label>
        {err("email")}
        <p className="field-hint muted lead-email-hint">With an email, last contact comes from mail dates and is VERIFIED.</p>
        {errs.form && <p className="note note-error" role="alert">{errs.form}</p>}
        <div className="lead-form-actions">
          <button type="submit" className="primary big" disabled={busy || !d.name.trim()}>Save lead</button>
          <button type="button" className="link strong" onClick={onCancel}>Cancel</button>
        </div>
      </form>
      <div className="card lead-rules">
        <h3>Other things the form refuses</h3>
        <ul className="vs-rule-list lead-rule-list muted">
          <li>A name is 1 to 4 words, with no address and nothing that reads like an instruction.</li>
          <li>The venture must be one of yours (members can't add leads).</li>
          <li>A next step is one short line, no links.</li>
        </ul>
      </div>
      <p className="small muted">Or say it to {orchName()}: “add Mark Ruiz from Bayside Logistics as a Globex lead”.</p>
    </div>
  );
}

export default function Leads({ isOwner, focus, clearFocus, openOrch, openMore, openCatchup }: {
  isOwner: boolean; focus?: LeadsFocus | null; clearFocus?: () => void; openOrch: (link: DecisionLink) => void;
  /** Phone: Leads is reached from More (and from Catch me up), so the header's back returns there. */
  openMore?: () => void; openCatchup?: () => void;
}) {
  const [leads, setLeads] = useState<Lead[] | null>(null);
  const [mineHint, setMineHint] = useState<string | null>(null);
  const [mine, setMine] = useState(false);
  const [status, setStatus] = useState<StatusFilter>("active");
  const [venture, setVenture] = useState("");
  const [stale, setStale] = useState(false);
  const [fromCatchup, setFromCatchup] = useState(false);
  const [sel, setSel] = useState<string | null>(null);
  const [selLead, setSelLead] = useState<Lead | null>(null);
  const [adding, setAdding] = useState(false);
  const [ventures, setVentures] = useState<Venture[]>([]);
  const [myVentures, setMyVentures] = useState<MyVentures["ventures"]>([]);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const r = await api.get<LeadsList>(`/api/v2/leads${mine ? "?mine=true" : ""}`);
      setLeads(r.leads); setMineHint(r.mine_hint); setError(null);
    } catch (e) {
      setError(e instanceof ApiError && e.status === 403 ? "Not in your ventures." : errorText(e, "Couldn't load the leads."));
      setLeads((l) => l ?? []);
    }
  }, [mine]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    api.get<MyVentures>("/api/v2/people/me/ventures").then((r) => setMyVentures(r.ventures)).catch(() => { /* the subtitle stays general */ });
    if (isOwner) api.get<{ ventures: Venture[] }>("/api/v2/ventures").then((r) => setVentures(r.ventures)).catch(() => { /* Add lead offers No venture */ });
  }, [isOwner]);

  useEffect(() => {
    if (!focus) return;
    clearFocus?.();
    if (focus.stale) { setStale(true); setStatus("active"); setVenture(""); setFromCatchup(!!focus.fromCatchup); setSel(null); setAdding(false); }
    if (focus.lead) { setSel(focus.lead); setAdding(false); }
  }, [focus, clearFocus]);

  // The open lead: from the list, else read on its own (a lead the filters hide, or one just saved from Mail).
  const listed = leads?.find((l) => l.id === sel) ?? null;
  useEffect(() => {
    if (!sel || listed) { setSelLead(null); return; }
    let stop = false;
    api.get<{ lead: Lead }>(`/api/v2/leads/${encodeURIComponent(sel)}`).then((r) => { if (!stop) setSelLead(r.lead); })
      .catch((e) => { if (!stop) { setError(errorText(e, "Couldn't open that lead.")); setSel(null); } });
    return () => { stop = true; };
  }, [sel, listed]);
  const open = listed ?? selLead;

  const all = useMemo(() => leads ?? [], [leads]);
  const pending = isOwner ? all.filter((l) => l.pending) : [];
  const confirmed = all.filter((l) => !l.pending);
  const byVenture = venture ? confirmed.filter((l) => l.venture?.id === venture) : confirmed;
  const count = (s: StatusFilter) => (s === "all" ? byVenture.length : byVenture.filter((l) => l.status === s).length);
  const staleN = byVenture.filter(isStale).length;
  const shown = byVenture.filter((l) => (stale ? isStale(l) : status === "all" || l.status === status));
  const ventureOptions = useMemo(() => {
    const m = new Map<string, string>();
    all.forEach((l) => { if (l.venture) m.set(l.venture.id, l.venture.title); });
    return [...m.entries()].sort((a, b) => a[1].localeCompare(b[1]));
  }, [all]);
  const ventureCount = new Set(confirmed.map((l) => l.venture?.id).filter(Boolean)).size;

  async function decide(l: Lead, save: boolean) {
    setBusy(l.id); setNotice(null); setError(null);
    try {
      if (save) await api.post(`/api/v2/leads/${encodeURIComponent(l.id)}/confirm`);
      else await api.del(`/api/v2/leads/${encodeURIComponent(l.id)}`);
      setNotice(save ? `${l.name} is a lead now.` : `${l.name} was discarded.`);
      await load();
    } catch (e) { setError(errorText(e, "Couldn't change that. Try again.")); } finally { setBusy(null); }
  }
  const pickDecide = (id: string, save: boolean) => { const l = pending.find((x) => x.id === id); if (l) decide(l, save); };
  const changed = (l: Lead) => { setLeads((xs) => (xs ? xs.map((x) => (x.id === l.id ? l : x)) : xs)); setSelLead((s) => (s?.id === l.id ? l : s)); };
  const clearFilters = () => { setStale(false); setFromCatchup(false); setStatus("active"); setVenture(""); };
  const pick = (id: string) => { setAdding(false); setSel(id); };

  const titles = myVentures.map((v) => v.title).join(", ");
  const sub = !isOwner
    ? `Read only · your ventures: ${titles || "none yet"}. Ask an owner to change a lead.`
    : mine && titles ? `Showing my ventures: ${titles}. Turn off to see all${ventures.length ? ` ${ventures.length}` : ""}.`
      : "Who each venture is talking to, the next step, and when they last heard from us. No prices or deal values.";
  const detail = adding || !!open;
  const back = fromCatchup && openCatchup ? { label: "Catch me up", go: openCatchup } : openMore ? { label: "More", go: openMore } : null;

  const statusSeg = (
    <div className="segmented lead-seg lead-wide" role="group" aria-label="Status">
      {(["active", "won", "lost", "parked", "all"] as StatusFilter[]).map((s) => (
        <button key={s} type="button" className={!stale && status === s ? "active" : ""} aria-pressed={!stale && status === s}
          onClick={() => { setStatus(s); setStale(false); setFromCatchup(false); }}>
          {s === "all" ? `All · ${count("all")}` : `${STATUS_LABEL[s]} · ${count(s)}`}</button>
      ))}
    </div>
  );
  const filters = (
    <div className="lead-filters">
      {statusSeg}
      <select className="lead-pill-select lead-narrow" aria-label="Status" value={stale ? "active" : status}
        onChange={(e) => { setStatus(e.target.value as StatusFilter); setStale(false); setFromCatchup(false); }}>
        {(["active", "won", "lost", "parked", "all"] as StatusFilter[]).map((s) => (
          <option key={s} value={s}>{s === "all" ? `All · ${count("all")}` : `${STATUS_LABEL[s]} · ${count(s)}`}</option>))}
      </select>
      {ventureOptions.length > 1 && (
        <select className="lead-pill-select lead-venture-select" aria-label="Venture" value={venture} onChange={(e) => setVenture(e.target.value)}>
          <option value="">All ventures</option>
          {ventureOptions.map(([id, t]) => <option key={id} value={id}>{t}</option>)}
        </select>
      )}
      <button type="button" className={`lead-stale-chip${stale ? " on" : ""}`} aria-pressed={stale}
        onClick={() => { setStale(!stale); if (stale) setFromCatchup(false); }}>
        <span className="lead-wide-i">No contact {STALE_DAYS}+ days · {staleN}</span><span className="lead-narrow-i">No contact {STALE_DAYS}+ · {staleN}</span></button>
      <span className="grow" />
      <span className="small muted lead-wide-i">{confirmed.length} lead{confirmed.length === 1 ? "" : "s"} · {ventureCount} venture{ventureCount === 1 ? "" : "s"}</span>
    </div>
  );

  return (
    <section className="leads">
      <header className="dec-head leads-head">
        {back && <button type="button" className="link back lead-head-back" onClick={back.go}>‹ {back.label}</button>}
        <div className="grow">
          <h1>Leads</h1>
          <p className={`muted small lead-sub${isOwner && !(mine && titles) ? " lead-sub-default" : ""}`}>{sub}</p>
        </div>
        {isOwner ? <>
          <MineToggle mine={mine} setMine={setMine} />
          <button type="button" className="primary lead-wide lead-add-btn" onClick={() => { setSel(null); setAdding(true); }}>Add lead</button>
        </> : <span className="pill pill-idle vault-pill"><i aria-hidden />Read only</span>}
      </header>
      {mineHint && <p className="note note-warn small" role="status">{mineHint}</p>}
      {error && <p className="note note-error" role="alert">{error}</p>}
      {notice && <p className="note small" role="status">{notice}</p>}
      {fromCatchup && stale && (
        <p className="lead-banner" role="status"><span>{staleBanner(staleN)}</span>
          <button type="button" className="link strong" onClick={clearFilters}>Clear filter</button></p>
      )}
      {leads === null && <p className="muted">Loading…</p>}
      {leads !== null && (
        <div className={`leads-body${detail ? " has-detail" : ""}`}>
          <div className="leads-list">
            {filters}
            {pending.length > 0 && !stale && <PendingBlock busy={busy} intro={PENDING_INTRO()}
              items={pending.map((l) => ({ id: l.id, title: leadTitle(l), next: l.next_step, from: pendingFrom(l), created_at: l.created_at }))}
              onSave={(id) => pickDecide(id, true)} onDiscard={(id) => pickDecide(id, false)} />}
            {confirmed.length === 0 ? (
              <div className="lead-empty">
                <h3>No leads yet</h3>
                {isOwner ? <>
                  <p className="small muted">Add one here, tell {orchName()} “add Mark Ruiz from Bayside Logistics as a Globex lead”, or tap “Save as lead?” on a Mail thread.</p>
                  <button type="button" className="primary" onClick={() => { setSel(null); setAdding(true); }}>Add lead</button>
                </> : <p className="small muted">No leads in your ventures yet.</p>}
              </div>
            ) : shown.length === 0 ? (
              <Empty>No leads match these filters. <button type="button" className="link strong" onClick={clearFilters}>Clear filters</button></Empty>
            ) : <>
              <div className="card lead-table">
                <div className="lead-heads" aria-hidden><span className="lead-col-lead">Lead</span><span className="lead-col-venture">Venture</span>
                  <span className="lead-col-source">Source</span><span className="lead-col-next">Next step</span>
                  <span className="lead-col-contact">Last contact</span><span className="lead-col-status">Status</span></div>
                <ul className="lead-rows">{shown.map((l) => <LeadRow key={l.id} l={l} owner={isOwner} onOpen={() => pick(l.id)} />)}</ul>
                <p className="small muted lead-table-foot">“No contact in n days” counts from the last mail either way (VERIFIED) or the last agent
                  reply about this lead (AGENT-REPORTED). Amber from {STALE_DAYS} days. Leads are never deleted: Won, Lost and Parked are the way out.</p>
              </div>
              <ul className="lead-cards">{shown.map((l) => <LeadCard key={l.id} l={l} active={l.id === sel} onOpen={() => pick(l.id)} />)}</ul>
            </>}
            {isOwner && confirmed.length > 0 && <button type="button" className="primary big lead-narrow lead-add-big" onClick={() => { setSel(null); setAdding(true); }}>Add lead</button>}
          </div>
          {detail && (
            <div className="split-detail leads-detail">
              {adding ? <AddLead ventures={ventures} leads={all} onCancel={() => setAdding(false)}
                onOpen={(id) => { setAdding(false); setSel(id); }}
                onSaved={(l) => { setAdding(false); setNotice(`${l.name} is a lead now.`); load().then(() => setSel(l.id)); }} />
                : open && <LeadDetail lead={open} owner={isOwner} onBack={() => setSel(null)} onChanged={changed} openOrch={openOrch} />}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
