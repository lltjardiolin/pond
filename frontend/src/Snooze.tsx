// Snooze (spec 14.3): 1 hour, this evening 18:00, tomorrow 09:00, next Monday 09:00, or a picked time, all local.
// Each preset shows its real time and date so "tomorrow" just after midnight is not a surprise.
import { useState } from "react";
import { createPortal } from "react-dom";
import { errorText } from "./api";
import { Icon } from "./icons";
import { localInput, localInputToIso, snoozePresets } from "./localtime";
import { Overlay } from "./screens/Channels";

export function SnoozeMenu({ anchor, note, onPick, onClose }: {
  anchor: DOMRect | null; note: string; onPick: (until: string) => Promise<void>; onClose: () => void;
}) {
  const [now] = useState(() => Date.now());
  const [picking, setPicking] = useState(false);
  const [value, setValue] = useState(() => localInput(now + 2 * 3600_000));
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function pick(until: string) {
    setBusy(true);
    setErr(null);
    try { await onPick(until); onClose(); } catch (e) { setErr(errorText(e, "Couldn't snooze. Try again.")); } finally { setBusy(false); }
  }

  return (
    <Overlay label="Snooze until" anchor={anchor} onClose={onClose} className="snooze-menu">
      <p className="move-label snooze-head">Snooze until</p>
      {snoozePresets(now).map((p) => (
        <button key={p.spec} type="button" className="snooze-item" disabled={busy} onClick={() => pick(p.spec)}>
          <span className="grow">{p.label}</span><span className="snooze-when">{p.when}</span>
        </button>
      ))}
      <hr className="ch-divider" />
      {picking ? (
        <form className="snooze-pick" onSubmit={(e) => {
          e.preventDefault();
          const iso = localInputToIso(value);
          if (iso) pick(iso); else setErr("Pick a date and a time.");
        }}>
          <label className="step-label" htmlFor="snooze-at">Date and time (local)</label>
          <input id="snooze-at" type="datetime-local" value={value} min={localInput(now)} max={localInput(now + 30 * 86400_000)}
            onChange={(e) => setValue(e.target.value)} />
          <button className="primary" disabled={busy || !value}>{busy ? "Snoozing…" : "Snooze"}</button>
        </form>
      ) : (
        <button type="button" className="snooze-item snooze-custom" disabled={busy} onClick={() => setPicking(true)}>
          <Icon name="clockGold" size={16} /><span className="grow">Pick a time…</span>
        </button>
      )}
      <p className="small muted snooze-note">{note}</p>
      {err && <p className="note note-error small" role="alert">{err}</p>}
    </Overlay>
  );
}

/** The "Snooze" chip that opens the menu, or "Snoozed until …" once snoozed. */
export function SnoozeChip({ note, onPick, label = "Snooze", big }: {
  note: string; onPick: (until: string) => Promise<void>; label?: string; big?: boolean;
}) {
  const [anchor, setAnchor] = useState<DOMRect | null | undefined>(undefined);
  return (
    <>
      <button type="button" className={big ? "big snooze-big" : "snooze-chip"} aria-haspopup="dialog"
        onClick={(e) => setAnchor(e.currentTarget.getBoundingClientRect())}>
        {!big && <Icon name="alarm" size={14} />}{label}</button>
      {/* On document.body: a card inside a blurred (backdrop-filter) pane would otherwise be the fixed menu's frame. */}
      {anchor !== undefined && createPortal(
        <SnoozeMenu anchor={anchor} note={note} onPick={onPick} onClose={() => setAnchor(undefined)} />, document.body)}
    </>
  );
}
