// An in-app confirmation (never window.confirm): a sheet on a phone, a dialog on a wider screen. Focus starts on
// Cancel, so Enter or Space right after it opens never confirms a destructive action.
import { Overlay } from "./screens/Channels";

export function ConfirmDialog({ title, body, confirm, cancel = "Cancel", danger, busy, onConfirm, onClose, children }: {
  title: string; body: string; confirm: string; cancel?: string; danger?: boolean; busy?: boolean;
  onConfirm: () => void; onClose: () => void; children?: React.ReactNode;
}) {
  return (
    <Overlay label={title} onClose={onClose} className="confirm-sheet" initialFocus=".confirm-cancel">
      <div className="move-head"><h2>{title}</h2><p>{body}</p></div>
      {children}
      <div className="confirm-actions">
        <button className={`big${danger ? " danger danger-solid" : " primary"}`} disabled={busy} onClick={onConfirm}>{confirm}</button>
        <button className="big confirm-cancel" disabled={busy} onClick={onClose}>{cancel}</button>
      </div>
    </Overlay>
  );
}
