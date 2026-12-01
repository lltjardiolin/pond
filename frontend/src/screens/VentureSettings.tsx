// Settings -> Ventures (Release 3.3, spec 17.0; Figma row 11, revision 1: 98:11253 desktop, 98:11629 phone, 99:12809
// light). The businesses the weekly plan and the Friday scorecard are grouped by: each row maps main agents (the planner like any
// other) and mail accounts; an account belongs to one venture at most, an agent may be in several (Release 3.7: its
// chip says "also in X, Y"). The backend's own message is shown
// for a bad name or a conflict. A read-only user sees the same panel without edit controls (and no addresses).
// Release 3.10 Task 11: each venture has a Brand row (owners) that opens its Brand page (VentureBrand).
import { useCallback, useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { api, errorText, type Integration, type Venture, type VenturesView } from "../api";
import { Icon } from "../icons";
import { accountCount, agentLabel, alsoIn, archivedLine, mapsNothing, sentence } from "../ventureText";
import { BRAND_LABEL } from "../studioText";
import VentureBrand from "./VentureBrand";

type Kind = "agent" | "address";
type RowError = { message: string; bad?: { kind: Kind; value: string } };
type Option = { value: string; label: string; hint?: string };

const without = <T,>(m: Record<string, T>, key: string): Record<string, T> => {
  const out = { ...m };
  delete out[key];
  return out;
};

/** A dashed "+ Agent" / "+ Account" (or "Map to…") control with a small list to pick from: a disclosure (the trigger
 * names the list it controls; no menu role is claimed), focus moves into the list on open and back to the trigger on
 * Escape or a pick. */
function PickMenu({ label, options, empty, disabled, onPick, className = "vs-add" }: {
  label: string; options: Option[]; empty: string; disabled: boolean; onPick: (value: string) => void; className?: string;
}) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const listId = useId();
  useEffect(() => {
    if (!open) return;
    list.current?.querySelector<HTMLElement>("button")?.focus();
    const away = (e: MouseEvent) => { if (box.current && !box.current.contains(e.target as Node)) setOpen(false); };
    document.addEventListener("mousedown", away);
    return () => document.removeEventListener("mousedown", away);
  }, [open]);
  const close = () => { setOpen(false); trigger.current?.focus(); };
  const onKey = (e: KeyboardEvent) => { if (e.key === "Escape" && open) { e.stopPropagation(); close(); } };
  return (
    <div className="vs-menu-wrap" ref={box} onKeyDown={onKey}>
      <button type="button" ref={trigger} className={className} aria-expanded={open} aria-controls={open ? listId : undefined}
        disabled={disabled} onClick={() => setOpen((v) => !v)}>
        {className === "vs-add" && <Icon name="plusSm" size={12} />}{label}
      </button>
      {open && (
        <div className="vs-menu" role="group" aria-label={label} id={listId} ref={list}>
          {options.length ? options.map((o) => (
            <button type="button" key={o.value} onClick={() => { close(); onPick(o.value); }}>
              <span>{o.label}</span>{o.hint && <span className="muted small">{o.hint}</span>}
            </button>
          )) : <p className="muted small">{empty}</p>}
        </div>
      )}
    </div>
  );
}

function Token({ label, onRemove, bad = false, also }: { label: string; onRemove?: () => void; bad?: boolean; also?: string | null }) {
  return (
    <span className={`vs-token${bad ? " vs-token-bad" : ""}`}>
      <span>{label}{also && <span className="vs-also"> · {also}</span>}</span>
      {onRemove && <button type="button" className="vs-x" aria-label={bad ? `Dismiss ${label}` : `Remove ${label}`} onClick={onRemove}>
        <Icon name={bad ? "xBad" : "x"} size={12} /></button>}
    </span>
  );
}

function VentureRow({ v, view, integrations, error, busy, save, clearError, archive, openBrand }: {
  v: Venture; view: VenturesView; integrations: Integration[]; error: RowError | undefined; busy: boolean;
  save: (v: Venture, body: Partial<Pick<Venture, "title" | "agent_keys" | "mail_addresses">>, bad?: RowError["bad"]) => Promise<boolean>;
  clearError: () => void; archive: () => void; openBrand: () => void;
}) {
  const edit = view.can_edit;
  const [title, setTitle] = useState(v.title);
  useEffect(() => { setTitle(v.title); }, [v.title]);
  const owner = (key: string, kind: Kind) => view.ventures.find((o) => o.id !== v.id
    && (kind === "agent" ? o.agent_keys.includes(key) : o.mail_addresses.includes(key)))?.title;
  const label = (key: string) => agentLabel(key, view.agents, integrations);
  const titleError = error && !error.bad ? error.message : null;

  async function saveTitle() {
    const next = title.trim().replace(/\s+/g, " ");
    if (!next || next === v.title) { setTitle(v.title); if (titleError) clearError(); return; }
    await save(v, { title: next });
  }

  const agentOptions: Option[] = view.agents.filter((a) => !v.agent_keys.includes(a.agent_key))
    // Release 3.7: an agent may be in several ventures, so one already elsewhere is simply added ("also in X")
    .map((a) => ({ value: a.agent_key, label: label(a.agent_key), hint: alsoIn(a.agent_key, view.ventures, v.id) ?? undefined }));
  const accountOptions: Option[] = view.addresses.filter((a) => !v.mail_addresses.includes(a))
    .map((a) => ({ value: a, label: a, hint: owner(a, "address") && `in ${owner(a, "address")}` }));
  const bad = error?.bad;

  return (
    <li className={`vs-row${error ? " vs-row-bad" : ""}`}>
      <div className="vs-row-head">
        <div className={`vs-title${titleError ? " vs-title-bad" : ""}`}>
          {edit ? (
            <input aria-label={`Name of ${v.title}`} value={title} maxLength={60} disabled={busy}
              aria-invalid={!!titleError} onChange={(e) => setTitle(e.target.value)} onBlur={saveTitle}
              onKeyDown={(e) => {
                if (e.key === "Enter") (e.target as HTMLInputElement).blur();
                if (e.key === "Escape") { setTitle(v.title); clearError(); }
              }} />
          ) : <b>{v.title}</b>}
          <span className="vs-slug">#{v.slug}</span>
        </div>
        {/* No blur save on the way to Archive (parked T8 M5): a rename typed but not saved is dropped with the archive. */}
        {edit && <button type="button" className="vs-archive" disabled={busy} aria-label={`Archive ${v.title}`}
          onMouseDown={(e) => e.preventDefault()} onClick={() => { setTitle(v.title); archive(); }}>
          <Icon name="box" size={14} /><span className="wide-inline">Archive</span></button>}
      </div>
      {titleError && <p className="vs-error" role="alert"><Icon name="ban" size={14} /><span>{sentence(titleError)}</span></p>}
      <div className="vs-fields">
        <div className="vs-field">
          <span className="vs-label">Agents</span>
          <div className="vs-tokens">
            {v.agent_keys.map((k) => <Token key={k} label={label(k)} also={alsoIn(k, view.ventures, v.id)}
              onRemove={edit && !busy ? () => save(v, { agent_keys: v.agent_keys.filter((x) => x !== k) }) : undefined} />)}
            {bad?.kind === "agent" && <Token bad label={label(bad.value)} onRemove={clearError} />}
            {edit && <PickMenu label="Agent" options={agentOptions} empty="Every main agent is in this venture." disabled={busy}
              onPick={(k) => save(v, { agent_keys: [...v.agent_keys, k] }, { kind: "agent", value: k })} />}
            {!edit && !v.agent_keys.length && <span className="muted small">None</span>}
          </div>
          {bad?.kind === "agent" && <p className="vs-error" role="alert"><Icon name="ban" size={14} /><span>{sentence(error!.message)}</span></p>}
        </div>
        <div className="vs-field">
          <span className="vs-label">Mail accounts</span>
          <div className="vs-tokens">
            {edit ? <>
              {v.mail_addresses.map((a) => <Token key={a} label={a}
                onRemove={!busy ? () => save(v, { mail_addresses: v.mail_addresses.filter((x) => x !== a) }) : undefined} />)}
              {bad?.kind === "address" && <Token bad label={bad.value} onRemove={clearError} />}
              <PickMenu label="Account" options={accountOptions} disabled={busy}
                empty="No other mail accounts of yours. Add one under Settings → Email."
                onPick={(a) => save(v, { mail_addresses: [...v.mail_addresses, a] }, { kind: "address", value: a })} />
            </> : <span className="muted small">{accountCount(v.mail_accounts)}</span>}
          </div>
          {bad?.kind === "address" && <p className="vs-error" role="alert"><Icon name="ban" size={14} /><span>{sentence(error!.message)}</span></p>}
        </div>
        {edit && <div className="vs-field">
          <span className="vs-label">{BRAND_LABEL}</span>
          <button type="button" className="link strong vs-brand" aria-label={`Brand of ${v.title}`} onClick={openBrand}>
            Note and logo<Icon name="chevRight" size={14} /></button>
        </div>}
      </div>
      {mapsNothing(v) && <p className="meta">Nothing mapped yet: its scorecard row shows — until you add an agent or an account.</p>}
    </li>
  );
}

export default function VentureSettings({ integrations }: { integrations: Integration[] }) {
  const [view, setView] = useState<VenturesView | null>(null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [rowErr, setRowErr] = useState<Record<string, RowError>>({});
  const [name, setName] = useState("");
  const [addErr, setAddErr] = useState<string | null>(null);
  const [archivedOpen, setArchivedOpen] = useState(true);
  const [archivedErr, setArchivedErr] = useState<Record<string, string>>({});
  const [brandOf, setBrandOf] = useState<{ id: string; title: string } | null>(null);

  const load = useCallback(() => api.get<VenturesView>("/api/v2/ventures").then((r) => { setView(r); setLoadErr(null); })
    .catch((e) => setLoadErr(errorText(e, "Couldn't load the ventures."))), []);
  useEffect(() => { load(); }, [load]);

  const clearRow = (id: string) => setRowErr((m) => without(m, id));

  async function save(v: Venture, body: Partial<Pick<Venture, "title" | "agent_keys" | "mail_addresses">>, bad?: RowError["bad"]) {
    setBusy(true);
    try {
      await api.patch(`/api/v2/ventures/${encodeURIComponent(v.id)}`, body);
      clearRow(v.id);
      await load();
      return true;
    } catch (e) {
      setRowErr((m) => ({ ...m, [v.id]: { message: errorText(e, "Couldn't save that. Try again."), bad } }));
      return false;
    } finally { setBusy(false); }
  }

  async function run(fn: () => Promise<unknown>, onError: (message: string) => void) {
    setBusy(true);
    try { await fn(); await load(); } catch (e) { onError(errorText(e, "Couldn't do that. Try again.")); } finally { setBusy(false); }
  }

  const archive = (v: Venture) => run(async () => {
    await api.post(`/api/v2/ventures/${encodeURIComponent(v.id)}/archive`);
    clearRow(v.id);
  }, (message) => setRowErr((m) => ({ ...m, [v.id]: { message } })));

  const restore = (v: Venture) => run(async () => {
    await api.post(`/api/v2/ventures/${encodeURIComponent(v.id)}/restore`);
    setArchivedErr((m) => without(m, v.id));
  }, (message) => setArchivedErr((m) => ({ ...m, [v.id]: message })));

  async function add() {
    const title = name.trim().replace(/\s+/g, " ");
    if (!title) return;
    setAddErr(null);
    await run(async () => { await api.post("/api/v2/ventures", { title }); setName(""); }, setAddErr);
  }

  if (!view) return <div className="r3-settings">{loadErr ? <p className="note note-error" role="alert">{loadErr}</p>
    : <p className="muted small">Loading…</p>}</div>;

  const edit = view.can_edit;
  if (brandOf && edit) return <div className="r3-settings"><VentureBrand venture={brandOf} onBack={() => { setBrandOf(null); window.scrollTo?.(0, 0); }} /></div>;
  const ventureOptions = view.ventures.map((v) => ({ value: v.id, label: v.title }));
  const unmapped = [
    ...view.unmapped.agents.map((k) => ({ kind: "agent" as Kind, value: k, title: view.agents.find((a) => a.agent_key === k)?.agent ?? k,
      sub: (() => { const c = integrations.find((i) => i.id === k.split(":", 1)[0])?.display_name; return c ? `Agent · ${c}` : "Agent"; })() })),
    ...view.unmapped.addresses.map((a) => ({ kind: "address" as Kind, value: a, title: a, sub: "Your mail account" })),
  ];
  const place = (kind: Kind, value: string, id: string) => {
    const v = view.ventures.find((x) => x.id === id);
    if (!v) return;
    void save(v, kind === "agent" ? { agent_keys: [...v.agent_keys, value] } : { mail_addresses: [...v.mail_addresses, value] },
      { kind, value });
  };

  return (
    <div className="vs-cols">
      <div className="vs-main">
        {loadErr && <p className="note note-error" role="alert">{loadErr}</p>}
        <section className="r3-card vs-card" aria-label="Ventures">
          <h3>Ventures · {view.ventures.length}</h3>
          {!edit && <p className="muted small">Read only: an owner adds, renames, maps, archives and restores ventures.</p>}
          <ul className="vs-list">
            {view.ventures.map((v) => (
              <VentureRow key={v.id} v={v} view={view} integrations={integrations} error={rowErr[v.id]} busy={busy}
                save={save} clearError={() => clearRow(v.id)} archive={() => archive(v)}
                openBrand={() => { setBrandOf({ id: v.id, title: v.title }); window.scrollTo?.(0, 0); }} />
            ))}
          </ul>
          {!view.ventures.length && <p className="muted small">No ventures yet.</p>}
          {edit && (
            <form className={`vs-new${addErr ? " vs-new-bad" : ""}`} onSubmit={(e) => { e.preventDefault(); void add(); }}>
              <label className="vs-label" htmlFor="vs-new-name">Add venture</label>
              <div className="vs-new-row">
                <input id="vs-new-name" placeholder="New venture name" value={name} maxLength={60} aria-invalid={!!addErr}
                  onChange={(e) => { setName(e.target.value); if (addErr) setAddErr(null); }} />
                <button type="submit" className="primary" disabled={busy || !name.trim()}>Add venture</button>
              </div>
              {addErr && <p className="vs-error" role="alert"><Icon name="ban" size={14} /><span>{sentence(addErr)}</span></p>}
            </form>
          )}
        </section>
      </div>
      <div className="vs-side">
        {unmapped.length > 0 && (
          <section className="r3-card vs-unmapped" aria-label="Not mapped">
            <div className="vs-card-head"><Icon name="alert" size={16} /><h3 className="grow">Not mapped</h3>
              <span className="pill pill-warn vault-pill"><i aria-hidden />{unmapped.length}</span></div>
            <p className="muted small">Their work counts in no venture. The Friday scorecard lists them under “Not mapped” until you place them.</p>
            <ul className="vs-side-list">
              {unmapped.map((u) => (
                <li key={`${u.kind}:${u.value}`} className="vs-side-row">
                  <span className="grow"><b className="block">{u.title}</b><span className="meta">{u.sub}</span></span>
                  {edit && <PickMenu label="Map to…" className="vs-map" options={ventureOptions} empty="Add a venture first."
                    disabled={busy} onPick={(id) => place(u.kind, u.value, id)} />}
                </li>
              ))}
            </ul>
          </section>
        )}
        {view.archived.length > 0 && (
          <section className="r3-card vs-archived" aria-label="Archived ventures">
            <h3 className="vs-fold-h">
              <button type="button" className="vs-card-head vs-fold" aria-expanded={archivedOpen} onClick={() => setArchivedOpen((o) => !o)}>
                <Icon name="box" size={16} /><span className="grow">Archived · {view.archived.length}</span>
                <span className={`vs-chev${archivedOpen ? " open" : ""}`}><Icon name="chev" size={16} /></span>
              </button>
            </h3>
            {archivedOpen && <>
              <ul className="vs-side-list">
                {view.archived.map((v) => (
                  <li key={v.id} className="vs-side-row vs-side-wrap">
                    <span className="grow"><b className="block">{v.title}</b><span className="meta">{archivedLine(v)}</span></span>
                    {edit && <button type="button" disabled={busy} aria-label={`Restore ${v.title}`} onClick={() => restore(v)}>Restore</button>}
                    {archivedErr[v.id] && <p className="vs-error" role="alert"><Icon name="ban" size={14} /><span>{sentence(archivedErr[v.id])}</span></p>}
                  </li>
                ))}
              </ul>
              <p className="muted small">Archived ventures get no weekly plan and are not sent to the planner.</p>
            </>}
          </section>
        )}
        <section className="r3-card vs-rules" aria-label="How mapping works">
          <h3>How mapping works</h3>
          <ul className="vs-rule-list muted">
            <li>An agent or a mail account belongs to one venture at most.</li>
            <li>A name is the business’s name, 2 to 40 characters, 1 to 4 words, not an instruction.</li>
            <li>The short name after # is set when you add a venture and never changes.</li>
            <li>Renaming keeps the venture’s plans and history.</li>
          </ul>
        </section>
      </div>
    </div>
  );
}
