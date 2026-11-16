// Settings -> Automations (spec 14.6, Figma 47:6042): the 07:00 morning plan and the 18:00 evening report with Pause /
// Resume and their last run (Release 3.5: "Try again" for a failed morning plan, once, before 12:00), and each agent's playbook (read only: a playbook changes only through an approved card).
import { useCallback, useEffect, useState } from "react";
import { api, companyOf, errorText, type Automation, type Integration, type PlaybookRow } from "../api";
import { Icon } from "../icons";
import { localDayWord } from "../localtime";
import { lastRunLine, nextRun } from "../mailText";
import { orchName } from "../orchestrator.ts";

function Playbook({ p, integrations, openCard }: { p: PlaybookRow; integrations: Integration[]; openCard: (id: string) => void }) {
  const [open, setOpen] = useState(false);
  const pending = p.pending[0];
  const status = pending ? { text: "Waiting", cls: "warn" } : p.active ? { text: "Active", cls: "ok" } : { text: "None yet", cls: "idle" };
  const company = companyOf(p.integration_id, integrations);
  const sub = pending
    ? `Version ${(p.active?.version ?? 0) + 1} · waiting for your OK`
    : p.active ? `Version ${p.active.version} · approved ${p.active.approved_at ? localDayWord(p.active.approved_at, Date.now()) : ""}`.trim()
      : `No playbook yet: ask ${orchName()} to draft one`;
  return (
    <li>
      <button className="pb-row" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <span className="grow pb-text"><b>{p.agent}{company ? ` · ${company}` : ""}</b><span className="muted small block">{sub}</span></span>
        <span className={`pill pill-${status.cls}`}>{status.text}</span>
        <span className={`pb-chev${open ? " open" : ""}`}><Icon name="chevRight" size={16} /></span>
      </button>
      {open && (
        <div className="pb-body">
          {p.active ? <p className="playbook-text">{p.active.text}</p>
            : <p className="small muted">{orchName()} drafts a first playbook from {p.agent}'s recent work when you ask, as a card for you to approve.</p>}
          {p.versions.length > 1 && <p className="small muted">Approved versions: {p.versions.join(", ")}.</p>}
          {pending && <button className="link strong" onClick={() => openCard(pending.card_id)}>Open the waiting card in {orchName()}</button>}
          <p className="small muted">Read only here. To change it, ask {orchName()}; the change is a card you approve.</p>
        </div>
      )}
    </li>
  );
}

export default function AutomationSettings({ integrations, openCard }: { integrations: Integration[]; openCard: (id: string) => void }) {
  const [data, setData] = useState<{ enabled: boolean; data: Automation[] } | null>(null);
  const [books, setBooks] = useState<PlaybookRow[] | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [rerunErr, setRerunErr] = useState<{ name: string; text: string } | null>(null);
  const load = useCallback(() => {
    api.get<{ enabled: boolean; data: Automation[] }>("/api/v2/automations").then(setData)
      .catch((e) => setErr(errorText(e, "Couldn't load the automations.")));
    api.get<{ data: PlaybookRow[] }>("/api/v2/playbooks").then((r) => setBooks(r.data)).catch(() => setBooks([]));
  }, []);
  useEffect(() => { load(); }, [load]);

  async function toggle(a: Automation) {
    setErr(null); setBusy(a.name);
    try {
      const next = await api.patch<Automation>("/api/v2/automations", { name: a.name, paused: !a.paused });
      setData((d) => d && { ...d, data: d.data.map((x) => (x.name === a.name ? next : x)) });
    } catch (e) { setErr(errorText(e, "Couldn't change that. Try again.")); } finally { setBusy(null); }
  }

  async function rerun(a: Automation) {
    setErr(null); setRerunErr(null); setBusy(`rerun:${a.name}`);
    try {
      await api.post<{ started: boolean }>("/api/v2/automations/rerun", { name: a.name });
      load();
    } catch (e) {
      setRerunErr({ name: a.name, text: errorText(e, "Couldn't start it. Try again.") });
      load();
    } finally { setBusy(null); }
  }

  const now = Date.now();
  return (
    <div className="r3-settings">
      {data && !data.enabled && <p className="note note-warn" role="status">Automations are turned off on this server. They need
        UACC_AUTOMATIONS_ENABLED=true (see .env.example). Pause and Resume are kept for when they are on.</p>}
      {err && <p className="note note-error" role="alert">{err}</p>}
      {data?.data.map((a) => (
        <div key={a.name} className={`auto-row${a.paused ? " paused" : ""}`}>
          <span className="r3-icon-tile"><Icon name={a.name === "morning_plan" ? "sunLg" : "moonLg"} size={18} /></span>
          <div className="grow auto-text"><b>{a.label}</b>
            <span className="muted small block">{data.enabled ? nextRun(a.at, a.cutoff, a.last_run?.run_date ?? null, a.paused, now) : `Every day ${a.at} · off on this server`}</span>
            <span className={`small block ${a.last_run?.status === "failed" || a.last_run?.status === "missed" || a.last_run?.status === "interrupted" ? "warn" : "muted"}`}>
              {lastRunLine(a.last_run, now)}</span>
            {a.last_run?.can_rerun && (
              <button className="auto-rerun" disabled={busy !== null} onClick={() => rerun(a)}>
                {busy === `rerun:${a.name}` ? "Starting…" : "Try again"}</button>
            )}
            {rerunErr?.name === a.name && <span className="small block warn" role="alert">{rerunErr.text}</span>}</div>
          <button disabled={busy !== null} aria-pressed={a.paused} onClick={() => toggle(a)}>{a.paused ? "Resume" : "Pause"}</button>
        </div>
      ))}
      <p className="muted small">Missed while the server was down? The plan runs once on recovery if it is before 12:00, the report if it
        is before 23:00. Otherwise they are skipped. Both use your {orchName()} model and count toward the daily spend cap.</p>
      <div className="r3-card">
        <h3>Playbooks</h3>
        <p className="muted small">Each agent's normal day. The 07:00 plan only uses the approved version.</p>
        {books && <ul className="pb-list">{books.map((p) => <Playbook key={p.agent_key} p={p} integrations={integrations} openCard={openCard} />)}</ul>}
        {books && !books.length && <p className="small muted">No main agents are connected yet.</p>}
      </div>
    </div>
  );
}
