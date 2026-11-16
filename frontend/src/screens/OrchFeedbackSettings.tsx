// Settings → the orchestrator feedback (Release 3.6 Task 5): the answers the owner rated, newest first (at most 100), with their notes,
// for their own review. Each row opens its conversation. The orchestrator never reads this list.
import { useEffect, useState } from "react";
import { api, errorText } from "../api";
import { Empty } from "../components";
import { localLabel } from "../localtime";
import { QUESTION_CHARS, threadLink, thumb, type FeedbackRow } from "../orchFeedback.ts";

type Filter = "all" | "bad";

export default function OrchFeedbackSettings() {
  const [filter, setFilter] = useState<Filter>("all");
  const [rows, setRows] = useState<FeedbackRow[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    setErr(null);
    api.get<{ data: FeedbackRow[] }>(`/api/v2/orchestrator/feedback${filter === "bad" ? "?rating=-1" : ""}`)
      .then((r) => { if (live) setRows(r.data); })
      .catch((e) => { if (live) { setRows([]); setErr(errorText(e, "Couldn't load the ratings.")); } });
    return () => { live = false; };
  }, [filter]);
  return (
    <div className="r3-settings">
      <div className="panel-switches fb-filter" role="group" aria-label="Show">
        {(["all", "bad"] as Filter[]).map((f) => (
          <button key={f} type="button" aria-pressed={filter === f} className={filter === f ? "active" : ""}
            onClick={() => setFilter(f)}>{f === "all" ? "All" : "Bad only"}</button>
        ))}
      </div>
      {err && <p className="note note-error" role="alert">{err}</p>}
      {rows && !rows.length && !err && <Empty>No ratings yet.</Empty>}
      {rows && rows.length > 0 && (
        <ul className="fb-list">
          {rows.map((r) => {
            const link = threadLink(r.thread_id);
            return (
              <li key={r.turn_id} className="fb-row">
                <span className="fb-thumb" role="img" aria-label={r.rating === 1 ? "Good answer" : "Bad answer"}>{thumb(r.rating)}</span>
                <div className="grow fb-text">
                  <b>{r.question.slice(0, QUESTION_CHARS)}</b>
                  {r.note && <p className="fb-note">{r.note}</p>}
                  <span className="muted small block">{localLabel(r.created_at)}</span>
                </div>
                {link && <a className="fb-open" href={link}>Open</a>}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
