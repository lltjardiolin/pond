// Reminders (spec 14.3): the due Reminder card in the orchestrator (Done, Snooze) and the reminders list (open, done) where the owner
// edits or deletes their own. The orchestrator creates them ("remind me Monday to call Mark"); no time given means 09:00 local.
import { useState } from "react";
import { createPortal } from "react-dom";
import { api, errorText, type Reminder } from "../api";
import { ConfirmDialog } from "../ConfirmDialog";
import { Empty } from "../components";
import { taintLabel } from "../connectText";
import { currentPerson } from "../personal";
import { Icon } from "../icons";
import { localClock, localDay, localDaysAhead, localLabel } from "../localtime";
import { SnoozeChip } from "../Snooze";
import { orchName } from "../orchestrator.ts";

const COMES_BACK = "It comes back then.";
const path = (r: Reminder, action = "") => `/api/v2/reminders/${encodeURIComponent(r.id)}${action ? `/${action}` : ""}`;

/** A reminder that is due: Done or Snooze. */
export function ReminderCard({ r, onChanged }: { r: Reminder; onChanged: () => void }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const done = async () => {
    setBusy(true);
    setErr(null);
    try { await api.post(path(r, "done")); onChanged(); } catch (e) { setErr(errorText(e, "Couldn't mark it done.")); } finally { setBusy(false); }
  };
  const snooze = async (until: string) => { await api.post(path(r, "snooze"), { until }); onChanged(); };
  return (
    <div className="proposal reminder-card">
      <p className="eyebrow card-eyebrow"><Icon name="bellGold" size={14} />Reminder · due {localDaysAhead(r.next_at, Date.now()) === 0
        ? localClock(r.next_at) : localLabel(r.next_at)}</p>
      <h3>{r.text}</h3>
      {r.taint_source && <p className="card-suggested"><Icon name="alert" size={14} /><span>Suggested after reading: {taintLabel(r.taint_source, currentPerson())}</span></p>}
      <p className="small muted">Set on {localDay(r.created_at)}{r.snoozed_until ? `, snoozed to ${localLabel(r.snoozed_until)}` : ""}.</p>
      <div className="card-actions">
        <button className="primary big" disabled={busy} onClick={done}>{busy ? "Saving…" : "Done"}</button>
        <SnoozeChip big note={COMES_BACK} onPick={snooze} />
      </div>
      {err && <p className="note note-error small" role="alert">{err}</p>}
    </div>
  );
}

function ReminderRow({ r, onChanged }: { r: Reminder; onChanged: () => void }) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(r.text);
  const [when, setWhen] = useState("");
  const [deleting, setDeleting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const open = r.status === "open";

  async function act(fn: () => Promise<unknown>, fail: string) {
    setBusy(true);
    setErr(null);
    try { await fn(); onChanged(); return true; } catch (e) { setErr(errorText(e, fail)); return false; } finally { setBusy(false); }
  }

  return (
    <li className={`rem-row${open ? "" : " rem-done"}${r.due ? " rem-due" : ""}`}>
      <button type="button" className="rem-check" aria-label={open ? `Mark "${r.text}" done` : "Done"} disabled={!open || busy}
        onClick={() => act(() => api.post(path(r, "done")), "Couldn't mark it done.")}>
        <Icon name={open ? "circle" : "circleDone"} size={22} /></button>
      {editing ? (
        <form className="rem-edit" onSubmit={async (e) => {
          e.preventDefault();
          const body: { text?: string; due_at?: string } = {};
          if (text.trim() && text.trim() !== r.text) body.text = text.trim();
          if (when.trim()) body.due_at = when.trim();
          if (!Object.keys(body).length) { setEditing(false); return; }
          if (await act(() => api.patch(path(r), body), "Couldn't save the reminder.")) { setEditing(false); setWhen(""); }
        }}>
          <input aria-label="Reminder" value={text} maxLength={500} onChange={(e) => setText(e.target.value)} />
          {open && <input aria-label="New time (local)" value={when} maxLength={40} onChange={(e) => setWhen(e.target.value)}
            placeholder={`New time, e.g. "friday 10:00" (now ${localLabel(r.next_at)})`} />}
          <div className="row tight">
            <button className="primary" disabled={busy || !text.trim()}>Save</button>
            <button type="button" className="link strong" onClick={() => { setEditing(false); setText(r.text); setWhen(""); setErr(null); }}>Cancel</button>
          </div>
        </form>
      ) : (
        <div className="grow rem-main">
          <p className="rem-text">{r.text}</p>
          {r.taint_source && <p className="card-suggested bare small"><Icon name="alert" size={14} /><span>Suggested after reading: {taintLabel(r.taint_source, currentPerson())}</span></p>}
          <p className={`small ${open ? "rem-when" : "muted"}`}>{open ? (r.due ? `Due ${localLabel(r.next_at)}` : localLabel(r.next_at))
            : `Done ${r.done_at ? localDay(r.done_at) : ""}`}</p>
          {r.due && open && <div className="rem-snooze"><SnoozeChip note={COMES_BACK}
            onPick={async (until) => { await api.post(path(r, "snooze"), { until }); onChanged(); }} /></div>}
        </div>
      )}
      {!editing && <span className="rem-tools">
        <button type="button" className="icon-btn ghost" aria-label={`Edit "${r.text}"`} onClick={() => setEditing(true)}>
          <Icon name="pencil" size={18} /></button>
        <button type="button" className="icon-btn ghost" aria-label={`Delete "${r.text}"`} onClick={() => setDeleting(true)}>
          <Icon name="trash" size={18} /></button>
      </span>}
      {err && <p className="note note-error small rem-err" role="alert">{err}</p>}
      {deleting && createPortal(<ConfirmDialog title="Delete this reminder?" body={`"${r.text}" is removed from your list.`}
        confirm="Delete" danger busy={busy} onClose={() => setDeleting(false)}
        onConfirm={async () => { if (await act(() => api.del(path(r)), "Couldn't delete the reminder.")) setDeleting(false); }} />, document.body)}
    </li>
  );
}

export function RemindersPanel({ open, done, onChanged }: { open: Reminder[] | null; done: Reminder[]; onChanged: () => void }) {
  if (!open) return <p className="muted">Loading…</p>;
  return (
    <div className="reminders-panel">
      <p className="move-label">Open · {open.length}</p>
      <ul className="rem-list">{open.map((r) => <ReminderRow key={r.id} r={r} onChanged={onChanged} />)}</ul>
      {!open.length && <Empty>No open reminders.</Empty>}
      {done.length > 0 && <>
        <p className="move-label">Done · {done.length}</p>
        <ul className="rem-list">{done.map((r) => <ReminderRow key={r.id} r={r} onChanged={onChanged} />)}</ul>
      </>}
      <div className="rem-tip">
        <p>To add one, tell {orchName()}: "remind me Friday to send the invoice".</p>
        <p className="small muted">No time given means 09:00, local time.</p>
      </div>
    </div>
  );
}
