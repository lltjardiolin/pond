// Settings → Memory → Vault (Release 3.2a, Figma row "10 RELEASE 3.2a VAULT"). The person's own memory vault: notes
// per kind, refused notes, the link graph's last run and today's use, ICM greyed, Rebuild vault (owner, passkey).
// Note titles come from the person's own records, some from documents saved by other apps: plain text only.
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { api, errorText, type VaultStatus } from "../api";
import { Icon, type IconName } from "../icons";
import { localDayWord, localTime } from "../localtime";
import { orchName } from "../orchestrator.ts";
import { withStepUp } from "../passkey";
import { graphView, KIND_LABEL, refusalText, share, since, type Tone } from "../vaultText";

const POLL_MS = 2000;  // while a rebuild runs

function Pill({ tone, label }: { tone: Tone; label: string }) {
  return <span className={`pill pill-${tone} vault-pill`}><i aria-hidden />{label}</span>;
}

function Head({ icon, title, sub, pill }: { icon: IconName; title: string; sub?: string; pill?: ReactNode }) {
  return (
    <div className="vault-head">
      <span className="r3-icon-tile"><Icon name={icon} size={18} /></span>
      <div className="grow"><b>{title}</b>{sub && <span className="muted">{sub}</span>}</div>
      {pill}
    </div>
  );
}

function Meter({ label, used, limit, full }: { label: string; used: number; limit: number; full: boolean }) {
  return (
    <div className={`vault-meter${full ? " full" : ""}`}>
      <div className="vault-meter-top"><span className="muted">{label}</span><b>{used} of {limit}</b></div>
      <div className="vault-meter-bar" role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={limit}
        aria-valuenow={Math.min(used, limit)}>
        <span style={{ width: `${share(used, limit)}%` }} />
      </div>
    </div>
  );
}

const TILES: [string, string][] = [
  ["memory", "Memories"], ["document", "Documents"], ["playbook", "Playbooks"], ["plan", "Morning plans"],
  ["report", "Evening reports"], ["agent_report", "Tracker reports"],
];

function open(kind: string, id: string) {
  if (kind === "document") location.hash = `documents?doc=${encodeURIComponent(id)}`;
  else if (kind === "memory") location.hash = `orchestrator?memory=${encodeURIComponent(id)}`;
}

function VaultCard({ st, now }: { st: VaultStatus; now: number }) {
  const counts = st.counts ?? {};
  const notes = st.notes ?? 0;
  const records = st.row_notes ?? notes;  // "Empty" counts records only, not link-target stubs
  const refused = st.refused?.length ?? 0;
  const rb = st.rebuilding;
  const updated = st.last_reconcile ? ` · updated ${localDayWord(st.last_reconcile, now)} ${localTime(st.last_reconcile)}` : "";
  if (!records && !rb) {
    return (
      <div className="card vault-card vault-area-vault">
        <Head icon="vaultDoc" title="Your vault" sub="0 notes" pill={<Pill tone="idle" label="Empty" />} />
        <p className="muted vault-copy">Nothing here yet. Notes appear as you confirm memories, save documents and approve
          playbooks and plans.</p>
      </div>
    );
  }
  return (
    <div className="card vault-card vault-area-vault">
      {rb
        ? <Head icon="vaultDoc" title="Your vault" sub={`Started ${localTime(rb.started_at)} by ${rb.by} · ${since(rb.started_at, now)}`}
          pill={<Pill tone="accent" label="Rebuilding" />} />
        : <Head icon="vaultDoc" title="Your vault" sub={`${notes} notes · ${st.links ?? 0} links${updated}`}
          pill={<Pill tone="ok" label="Up to date" />} />}
      {rb && <Meter label="Notes rewritten" used={rb.done} limit={Math.max(rb.total, rb.done)} full={false} />}
      <div className="vault-tiles">
        {TILES.map(([k, label]) => (
          <div key={k} className="vault-tile"><b>{counts[k] ?? 0}</b><span>{label}</span></div>
        ))}
        <div className="vault-tile wide">
          <b>{counts.agent ?? 0} · {counts.venture ?? 0} · {counts.person ?? 0}</b>
          <span>Agents · ventures · people (link targets)</span>
        </div>
      </div>
      {!rb && <p className="muted vault-foot">{refused
        ? <>{refused} note{refused === 1 ? "" : "s"} refused. <span className="wide-inline">See Refused notes.</span>
          <span className="narrow-only-inline">See below.</span></>
        : "No notes refused. Checked every hour."}</p>}
      {st.rebuild_failed_at && !rb && (
        <p className="r3-warn small"><Icon name="vaultAlertWarn" size={16} />The last rebuild didn't finish. Search still
          uses the notes from before it.</p>
      )}
    </div>
  );
}

function RefusedCard({ st }: { st: VaultStatus }) {
  const refused = st.refused ?? [];
  const hidden = st.hidden ?? [];
  if (!refused.length && !hidden.length) return null;
  return (
    <div className={`card vault-card vault-area-refused${refused.length ? " vault-refused" : ""}`}>
      <div className="vault-head">
        <div className="grow"><b className="vault-h3">{refused.length ? "Refused notes" : "Hidden amounts"}</b></div>
        {refused.length
          ? <Pill tone="warn" label={`${refused.length} refused`} />
          : <Pill tone="idle" label={`${hidden.length}${st.hidden_more ? "+" : ""} hidden`} />}
      </div>
      <p className="muted vault-copy">{refused.length
        ? `These records are still in the app. Only their vault notes are missing, so ${orchName()} and Chat can't find them by link.`
        : "These notes are in the vault with [amount] in place of each figure."}</p>
      <ul className="vault-rows">
        {refused.map((r) => {
          const t = refusalText(r.reason, r.kind);
          return (
            <li key={`r:${r.kind}:${r.db_id}`}>
              <div className="vault-row-top"><b>{r.title}</b><span className="muted">{KIND_LABEL[r.kind] ?? r.kind}</span></div>
              <span className="vault-reason warn"><i aria-hidden />{t.label}</span>
              <p className="muted">{t.advice}</p>
              {(r.kind === "document" || r.kind === "memory") && (
                <button className="link" onClick={() => open(r.kind, r.db_id)}>Open {r.kind} ›</button>
              )}
            </li>
          );
        })}
        {hidden.map((h) => (
          <li key={`h:${h.kind}:${h.db_id}`}>
            <div className="vault-row-top"><b>{h.title}</b><span className="muted">{KIND_LABEL[h.kind] ?? h.kind}</span></div>
            <span className="vault-reason idle"><i aria-hidden />Amount hidden</span>
            <p className="muted">Saved with [amount] in place of the figure. Nothing to do.</p>
            {(h.kind === "document" || h.kind === "memory") && (
              <button className="link" onClick={() => open(h.kind, h.db_id)}>Open {h.kind} ›</button>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

function GraphCard({ st, now }: { st: VaultStatus; now: number }) {
  const g = st.graph;
  if (!g) return null;
  const v = graphView(g, st.row_notes ?? st.notes ?? 0, st.app_links ?? 0, now);
  const sub = g.graphify ? `Graphify ${g.graphify_version ?? ""} · adds links between notes`.replace("Graphify  ·", "Graphify ·")
    : "Adds links between notes";
  return (
    <div className="card vault-card vault-area-graph">
      <Head icon="vaultLink" title="Link graph" sub={sub} pill={<Pill tone={v.pill.tone} label={v.pill.label} />} />
      {!g.graphify && <p className="vault-copy">Graphify isn't installed yet; search uses the app's own links.</p>}
      {v.banner && (
        <p className={`vault-banner ${v.banner.tone}`}>
          <Icon name={v.banner.tone === "bad" ? "vaultAlertBad" : "vaultAlertWarn"} size={16} />{v.banner.text}</p>
      )}
      <dl className="vault-kv">
        {v.rows.map(([k, val]) => <div key={k}><dt className="muted">{k}</dt><dd>{val}</dd></div>)}
      </dl>
      {v.meters && <>
        <hr className="vault-rule" />
        <p className="vault-eyebrow muted">TODAY</p>
        <div className="vault-meters">
          <Meter label="Runs" used={g.today.runs} limit={g.limits.runs_per_day} full={v.full} />
          <Meter label="Notes, last run" used={v.lastNotes} limit={g.limits.notes_per_run}
            full={v.full || v.lastNotes >= g.limits.notes_per_run} />
        </div>
      </>}
      <p className="muted vault-foot">{v.foot}</p>
    </div>
  );
}

function NeverCard({ notFound = 0 }: { notFound?: number }) {
  return (
    <div className="card vault-card vault-area-never">
      <Head icon="shield" title="Never in the vault" />
      <p className="muted vault-copy">Mail, money, attachments and passwords are never put in the vault. Amounts show as
        [amount], your private details as [personal].</p>
      <hr className="vault-rule" />
      <div className="set-row vault-icm">
        <div className="grow"><b>Smarter recall (ICM)</b><p className="muted small">Not installed. Nothing to turn on yet.</p></div>
        <button type="button" role="switch" aria-checked={false} aria-label="Smarter recall (ICM)" disabled
          className="toggle"><span className="knob" /></button>
      </div>
      {notFound > 0 && <p className="muted vault-foot">This week {orchName()} said it couldn't find something {notFound}{" "}
        time{notFound === 1 ? "" : "s"} while a matching note was in the vault.</p>}
    </div>
  );
}

export default function MemorySettings({ openPeople }: { openPeople: () => void }) {
  const [st, setSt] = useState<VaultStatus | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(() => Date.now());

  const load = useCallback(async () => {
    try { setSt(await api.get<VaultStatus>("/api/v2/memory/vault")); setNow(Date.now()); setMsg(null); }
    catch (e) { setMsg(errorText(e, "Couldn't load your vault. Refresh to try again.")); }
  }, []);
  useEffect(() => { load(); }, [load]);
  const rebuilding = !!st?.rebuilding;
  useEffect(() => {
    if (!rebuilding) return;
    const t = window.setInterval(load, POLL_MS);
    return () => window.clearInterval(t);
  }, [rebuilding, load]);

  const rebuild = async () => {
    setBusy(true);
    setMsg(null);
    try { await withStepUp(() => api.post("/api/v2/memory/vault/rebuild")); await load(); }
    catch (e) { setMsg(errorText(e, "Couldn't start the rebuild. Try again.")); }
    finally { setBusy(false); }
  };

  const foot = <p className="muted vault-foot vault-area-foot">{orchName()} and Chat read the vault only through the app. Every
    hit shows who vouches for it.</p>;
  if (!st) return <>{msg ? <p className="note note-error" role="alert">{msg}</p> : <p className="muted">Loading…</p>}</>;

  if (!st.enabled) {
    return (
      <div className="vault-panel">
        <div className="vault-col">
          <div className="card vault-card vault-area-vault">
            <Head icon="vaultDoc" title="Your vault" sub={st.name ? `Signed in as ${st.name}` : undefined}
              pill={<Pill tone="idle" label="Off" />} />
            <p className="vault-copy">Your vault is off. {orchName()} and Chat still use your confirmed memory notes and Documents
              search. They just can't follow links between your records.</p>
            <p className="r3-note"><Icon name="alertNote" size={16} />Any owner can turn it on in Settings → Account →
              People. It asks for their passkey.</p>
            <button className="link vault-link" onClick={openPeople}>Open People ›</button>
          </div>
          <NeverCard />
          {foot}
        </div>
      </div>
    );
  }

  return (
    <div className="vault-panel">
      <div className="vault-col">
        <VaultCard st={st} now={now} />
        <NeverCard notFound={st.not_found_week} />
        <div className="vault-rebuild vault-area-rebuild">
          <button className="big" disabled={busy || rebuilding} onClick={rebuild}>{rebuilding ? "Rebuilding…" : "Rebuild vault"}</button>
          <p className="muted">{rebuilding ? "Search keeps using the old notes until this finishes."
            : "Rewrites every note from the app's records. Search keeps working. Asks for your passkey if your last check was over 10 minutes ago."}</p>
        </div>
        {msg && <p className="note note-error vault-area-rebuild" role="alert">{msg}</p>}
        {foot}
      </div>
      <div className="vault-col">
        <GraphCard st={st} now={now} />
        <RefusedCard st={st} />
      </div>
    </div>
  );
}
