// Release 3.6 Task 6: under an orchestrator answer, the "take me there" buttons (labels made by the app from its own records)
// and the panels the app draws inside the answer from its own APIs. The orchestrator's text is never used for either.
import { useCallback, useEffect, useState } from "react";
import { api, type Lead, type WeekVenture, type WeekView } from "./api";
import { Icon } from "./icons";
import { go, leadsQuery, PANEL_FAILED, panelLeads, panelTitle, planVenture, shownLinks, type OrchLink,
  type OrchPanel } from "./orchLinks.ts";
import { LeadCard } from "./screens/Leads";
import { Planned } from "./screens/Week";


export function OrchLinks({ links }: { links?: OrchLink[] }) {
  const shown = shownLinks(links);
  if (!shown.length) return null;
  return (
    <div className="loki-links">
      {shown.map((l) => (
        <button key={l.hash} type="button" className="loki-link" onClick={() => go(l.hash)}>
          <span className="grow">{l.label}</span><Icon name="chevRight" size={14} />
        </button>
      ))}
    </div>
  );
}

type Load<T> = { state: "loading" } | { state: "failed" } | { state: "ok"; data: T };

function useLoad<T>(load: () => Promise<T>): [Load<T>, () => void] {
  const [got, setGot] = useState<Load<T>>({ state: "loading" });
  const [n, setN] = useState(0);
  useEffect(() => {
    let stop = false;
    setGot({ state: "loading" });
    load().then((data) => { if (!stop) setGot({ state: "ok", data }); }).catch(() => { if (!stop) setGot({ state: "failed" }); });
    return () => { stop = true; };
  }, [load, n]);
  return [got, useCallback(() => setN((x) => x + 1), [])];
}

function Failed({ retry }: { retry: () => void }) {
  return (
    <p className="loki-panel-failed small" role="status"><span className="grow">{PANEL_FAILED}</span>
      <button type="button" className="link strong" onClick={retry}>Retry</button></p>
  );
}

const LEAD_ROWS = 10;  // shown in the answer; the rest are one tap away in Leads

function LeadsPanel({ panel }: { panel: Extract<OrchPanel, { kind: "leads" }> }) {
  const url = leadsQuery(panel.args);
  const load = useCallback(() => api.get<{ leads: Lead[] }>(url).then((r) => panelLeads(r.leads)), [url]);
  const [got, retry] = useLoad(load);
  return (
    <section className="loki-panel" aria-label={panelTitle(panel)}>
      <p className="loki-panel-head"><b className="grow">{panelTitle(panel)}</b>
        {got.state === "ok" && <span className="small muted">{got.data.length}</span>}</p>
      {got.state === "loading" && <p className="small muted">Loading…</p>}
      {got.state === "failed" && <Failed retry={retry} />}
      {got.state === "ok" && !got.data.length && <p className="small muted">No leads match.</p>}
      {got.state === "ok" && got.data.length > 0 && (
        <ul className="loki-panel-leads">
          {got.data.slice(0, LEAD_ROWS).map((l) => <LeadCard key={l.id} l={l} onOpen={() => go(`#leads?lead=${l.id}`)} />)}
        </ul>
      )}
      {got.state === "ok" && got.data.length > LEAD_ROWS && (
        <button type="button" className="link strong" onClick={() => go("#leads")}>All {got.data.length} in Leads</button>
      )}
    </section>
  );
}

function PlanPanel({ panel }: { panel: Extract<OrchPanel, { kind: "weekly_plan" }> }) {
  const { agent, venture_id } = panel.args;
  const load = useCallback(async () => {
    const { current } = await api.get<{ current: string }>("/api/v2/weeks");
    const view = await api.get<WeekView>(`/api/v2/weeks/${encodeURIComponent(current)}`);
    return planVenture<WeekVenture>(view.scorecard?.ventures ?? [], { agent, venture_id });
  }, [agent, venture_id]);
  const [got, retry] = useLoad(load);
  return (
    <section className="loki-panel" aria-label={panelTitle(panel)}>
      <p className="loki-panel-head"><b className="grow">{panelTitle(panel)}</b></p>
      {got.state === "loading" && <p className="small muted">Loading…</p>}
      {got.state === "failed" && <Failed retry={retry} />}
      {got.state === "ok" && (got.data ? <Planned ventures={[got.data]} embedded />
        : <p className="small muted">No venture is mapped to {agent} this week.</p>)}
    </section>
  );
}

export function OrchPanels({ panels }: { panels?: OrchPanel[] }) {
  const shown = (Array.isArray(panels) ? panels : []).filter((p) => p && (p.kind === "leads" || p.kind === "weekly_plan")).slice(0, 2);
  if (!shown.length) return null;
  return <>{shown.map((p, n) => p.kind === "leads" ? <LeadsPanel key={n} panel={p} /> : <PlanPanel key={n} panel={p} />)}</>;
}
