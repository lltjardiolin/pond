import { useEffect, useState } from "react";
import { api, ApiError, type DriveState, type Integration, type Proposal, type Task } from "../api";
import { TaskDeliveries } from "./Deliveries";
import { deliveriesMoving } from "../studioText";
import ProposalCard from "../ProposalCard";
import { Empty, When } from "../components";

const EXEC: Record<string, string> = {
  created: "Created", queued: "Queued", dispatching: "Dispatching", running: "Running",
  awaiting_approval: "Awaiting approval", blocked: "Blocked", completed_reported: "Agent reported done",
  failed: "Failed", cancelled: "Cancelled",
};
const VERIF: Record<string, string> = {
  not_requested: "", pending_evidence: "Waiting for result", review_required: "Needs your review",
  verified: "Accepted by you", rejected: "Rejected by you", not_applicable: "",
};

type Filter = "review" | "open" | "done";

export default function Tasks({ openSession, integrations }: { openSession: (sessionId: string) => void; integrations: Integration[] }) {
  const [proposals, setProposals] = useState<Proposal[]>([]);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [filter, setFilter] = useState<Filter>("review");
  const [rejecting, setRejecting] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  // Release 3.10 Task 12: what the viewer's Drive needs, for a delivery's line (sent only when a task has one)
  const [drive, setDrive] = useState<DriveState | null>(null);

  const load = async () => {
    const r = await api.get<{ data: Task[]; drive?: DriveState }>("/api/v2/tasks");
    setTasks(r.data);
    setDrive(r.drive ?? null);
    setProposals((await api.get<{ data: Proposal[] }>("/api/v2/proposals")).data.filter((p) => p.status === "proposed"));
  };
  useEffect(() => { load(); const t = setInterval(load, 15000); return () => clearInterval(t); }, []);
  // a delivery saving (or about to): read again sooner, so "saved" shows without waiting 15 s
  const moving = deliveriesMoving(tasks.flatMap((t) => t.deliveries ?? []), drive);
  useEffect(() => {
    if (!moving) return;
    const t = setInterval(() => { if (!document.hidden) load(); }, 4000);
    return () => clearInterval(t);
  }, [moving]);

  async function decide(t: Task, accept: boolean) {
    setError(null);
    try {
      if (accept) await api.post(`/api/v2/tasks/${encodeURIComponent(t.id)}/accept`);
      else await api.post(`/api/v2/tasks/${encodeURIComponent(t.id)}/reject`, { reason });
      setRejecting(null);
      setReason("");
      load();
    } catch (e) {
      setError(e instanceof ApiError ? String(e.detail) : "Failed");
    }
  }

  const groups: Record<Filter, Task[]> = {
    review: tasks.filter((t) => t.verification_status === "review_required"),
    open: tasks.filter((t) => ["created", "queued", "dispatching", "running", "awaiting_approval", "blocked"].includes(t.execution_state)),
    done: tasks.filter((t) => ["verified", "rejected"].includes(t.verification_status) || ["failed", "cancelled"].includes(t.execution_state)),
  };

  return (
    <section>
      <header className="page-head">
        <h1>Tasks</h1>
        <p className="muted">An agent saying it's done is only <i>reported</i>. A task is complete when you accept it.</p>
      </header>
      {proposals.length > 0 && (
        <div className="group">
          <h2>Suggestions awaiting your approval</h2>
          {proposals.map((p) => <ProposalCard key={p.id} p={p} integrations={integrations} onTrack={() => load()}
            onChange={() => load()} />)}
        </div>
      )}
      <div className="segmented" role="tablist">
        {(["review", "open", "done"] as Filter[]).map((f) => (
          <button key={f} role="tab" aria-selected={filter === f} className={filter === f ? "active" : ""} onClick={() => setFilter(f)}>
            {f === "review" ? "Needs review" : f === "open" ? "In progress" : "Done"} <span className="count">{groups[f].length}</span>
          </button>
        ))}
      </div>
      {error && <p className="note note-error">{error}</p>}
      <ul className="task-list">
        {groups[filter].map((t) => (
          <li key={t.id} className="card">
            <div className="card-head">
              <div>
                <h2>{t.title || t.goal}</h2>
                <p className="muted small">{t.integration_name} · {t.profile_name} · created <When iso={t.created_at} /></p>
              </div>
              <span className={`tag tag-v-${t.verification_status}`}>{VERIF[t.verification_status] || EXEC[t.execution_state]}</span>
            </div>
            <p className="small"><b>Execution:</b> {EXEC[t.execution_state] ?? t.execution_state}
              {t.native_run_id && <span className="muted"> · run <code>{t.native_run_id}</code></span>}</p>
            {t.acceptance.length > 0 && (
              <ul className="checks">{t.acceptance.map((a, n) => <li key={n}>{a}</li>)}</ul>
            )}
            {t.result_excerpt && <blockquote className="excerpt">{t.result_excerpt}</blockquote>}
            {t.decision_reason && <p className="small muted">Your note: {t.decision_reason}</p>}
            <TaskDeliveries items={t.deliveries ?? []} drive={drive} onChanged={() => void load()} />
            <div className="row">
              {t.session_id && <button onClick={() => openSession(t.session_id!)}>Open conversation</button>}
              {t.verification_status === "review_required" && rejecting !== t.id && (
                <>
                  <button className="primary" onClick={() => decide(t, true)}>Accept</button>
                  <button className="danger" onClick={() => setRejecting(t.id)}>Reject…</button>
                </>
              )}
            </div>
            {rejecting === t.id && (
              <div className="row">
                <input placeholder="What's wrong or missing?" value={reason} onChange={(e) => setReason(e.target.value)} />
                <button className="danger" disabled={!reason.trim()} onClick={() => decide(t, false)}>Reject</button>
                <button onClick={() => setRejecting(null)}>Cancel</button>
              </div>
            )}
          </li>
        ))}
        {!groups[filter].length && <Empty>{filter === "review" ? "Nothing waiting for your review." : "No tasks here."}</Empty>}
      </ul>
    </section>
  );
}
