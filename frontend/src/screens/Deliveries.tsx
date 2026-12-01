// Release 3.10 Task 12: the files an agent handed over (deliver_file), on its page (the Files tab and one line in the
// Talk box) and on the Tasks rows. Owners only: a member's page and Tasks never read them (the routes answer 403).
// Titles, venture names and error words are shown as plain text; the Drive link is Google's own https address only.
import { useEffect, useState } from "react";
import { errorText, pondApi, type Delivery, type DriveState } from "../api";
import { Icon } from "../icons";
import { bytesLabel } from "../pondText";
import {
  actionLabel, CLOSE_PREVIEW, deliveryLine, DOWNLOAD, driveLink, fileName, HIDE_PREVIEW, kindLabel,
  OPEN_IN_DRIVE, PREVIEW, PREVIEW_FAILED, PREVIEW_LOADING, SAVE_STARTED, talkLine, type DeliveryAction,
} from "../studioText";

/** Opens Settings → Google (Drive's row). */
const openGoogle = () => { location.hash = "settings?section=calendar"; };

/** A delivery's one action as a button: Save to Google Drive (the tap), Save it again (a failed save) or Open
 * Settings → Google (Drive to connect). The tap answers 202 at once; `onDone` reads the rows again. */
export function DeliveryButton({ id, action, onDone, onSaid, className = "" }: {
  id: string; action: Exclude<DeliveryAction, null>; onDone: () => void;
  /** What happened, in plain words (the save started, or the server's refusal). */
  onSaid: (text: string, error?: boolean) => void; className?: string;
}) {
  const [busy, setBusy] = useState(false);
  if (action === "connect") return <button type="button" className={className} onClick={openGoogle}>{actionLabel(action)}</button>;
  const save = async () => {
    setBusy(true);
    try {
      await pondApi.saveDelivery(id);
      onSaid(SAVE_STARTED);
    } catch (e) {
      onSaid(errorText(e, "Couldn't start the save. Try again."), true);
    } finally {
      setBusy(false);
      onDone();
    }
  };
  return <button type="button" className={className || (action === "save" ? "primary" : "")} disabled={busy} onClick={() => void save()}>
    {busy ? "Saving…" : actionLabel(action)}</button>;
}

/** The Drive link of a saved delivery (only Google's own address). */
function DriveLink({ url, label = OPEN_IN_DRIVE }: { url: string | null | undefined; label?: string }) {
  const href = driveLink(url);
  if (!href) return null;
  return <a className="link strong dl-drive" href={href} target="_blank" rel="noopener noreferrer">{label}<Icon name="ext" size={14} /></a>;
}

/** Final review I1: a PDF shown inside the app, full screen. The file is read with the app's own sign-in (a fetch),
 * kept as a blob: address and shown in a frame of it; a home-screen app's new tab is a browser sheet without that
 * sign-in. A refusal is shown in plain words, with Download as the way out. */
export function PdfPreview({ agentId, d, onClose }: { agentId: string; d: Delivery; onClose: () => void }) {
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    let made: string | null = null;
    pondApi.previewBlob(agentId, d.path, d.id).then((blob) => {
      if (!live) return;
      made = URL.createObjectURL(blob.type === "application/pdf" ? blob : new Blob([blob], { type: "application/pdf" }));
      setUrl(made);
    }).catch((e: unknown) => { if (live) setError(errorText(e, PREVIEW_FAILED)); });
    return () => { live = false; if (made) URL.revokeObjectURL(made); };
  }, [agentId, d.path, d.id]);
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [onClose]);
  const name = fileName(d.title, d.kind);
  return (
    <div className="overlay pdf-overlay" role="dialog" aria-modal="true" aria-label={`${PREVIEW} ${name}`}>
      <div className="pdf-frame">
        <div className="pdf-head">
          <b className="grow pond-file-name">{d.title}</b>
          <a className="dl-button" href={pondApi.deliveryDownloadUrl(d.id)} download aria-label={`${DOWNLOAD} ${name}`}>
            <Icon name="download" size={16} />{DOWNLOAD}</a>
          <button type="button" className="primary" onClick={onClose} autoFocus>{CLOSE_PREVIEW}</button>
        </div>
        {error ? <p className="small ind-text-bad pdf-said" role="alert">{error}</p>
          : url ? <iframe className="pdf-view" src={url} title={`${PREVIEW} ${name}`} />
          : <p className="small muted pdf-said" role="status">{PREVIEW_LOADING}</p>}
      </div>
    </div>
  );
}

/** The Files tab's first part: every file the agent handed over, newest first, each with its state, Download, a
 * preview (PDF and MP4) and the Drive link. */
export function DeliveryList({ agentId, items, drive, onChanged, focus = null }: {
  agentId: string; items: Delivery[]; drive: DriveState | null; onChanged: () => void;
  /** A delivery to show first (a notice's link). */
  focus?: string | null;
}) {
  const [open, setOpen] = useState<string | null>(null);
  const [pdf, setPdf] = useState<Delivery | null>(null);
  const [said, setSaid] = useState<{ id: string; text: string; error?: boolean } | null>(null);
  const rows = focus ? [...items.filter((d) => d.id === focus), ...items.filter((d) => d.id !== focus)] : items;
  return (
    <ul className="pond-list dl-list">
      {rows.map((d) => {
        const { text, action } = deliveryLine({ ...d, drive });
        const state = text.slice(d.title.length + 3);
        return (
          <li key={d.id} className={`dl-row${d.id === focus ? " dl-focus" : ""}`}>
            <div className="dl-main">
              <Icon name="doc" size={16} />
              <div className="grow pond-row-text">
                <b className="pond-file-name">{d.title}</b>
                <span className="small muted">{kindLabel(d.kind)} · {bytesLabel(d.size)}{d.venture ? ` · ${d.venture}` : ""}</span>
                <span className={`small${d.status === "failed" ? " ind-text-bad" : d.status === "saved" ? "" : " muted"}`}>{state}</span>
              </div>
            </div>
            <div className="dl-actions">
              <a className="dl-button" href={pondApi.deliveryDownloadUrl(d.id)} download aria-label={`${DOWNLOAD} ${fileName(d.title, d.kind)}`}>
                <Icon name="download" size={16} />{DOWNLOAD}</a>
              {/* A PDF opens inside the app, full screen (final review I1); a video plays here */}
              {d.kind === "pdf" && <button type="button" aria-haspopup="dialog" onClick={() => setPdf(d)}
                aria-label={`${PREVIEW} ${fileName(d.title, d.kind)}`}>{PREVIEW}</button>}
              {d.kind === "video" && <button type="button" aria-expanded={open === d.id} onClick={() => setOpen(open === d.id ? null : d.id)}>
                {open === d.id ? HIDE_PREVIEW : PREVIEW}</button>}
              {action && <DeliveryButton id={d.id} action={action} onDone={onChanged} onSaid={(t, error) => setSaid({ id: d.id, text: t, error })} />}
              <DriveLink url={d.drive_link} />
            </div>
            {said?.id === d.id && <p className={`small${said.error ? " ind-text-bad" : " muted"}`} role="status">{said.text}</p>}
            {open === d.id && d.kind === "video" && <div className="dl-preview">
              <video controls preload="metadata" src={pondApi.previewUrl(agentId, d.path, d.id)} aria-label={`${PREVIEW} ${fileName(d.title, d.kind)}`} />
            </div>}
          </li>
        );
      })}
      {pdf && <li className="dl-pdf-host"><PdfPreview agentId={agentId} d={pdf} onClose={() => setPdf(null)} /></li>}
    </ul>
  );
}

/** The Talk box's line under the answer that handed a file over: "<title>.<ext> · saving to your Drive…", "· saved"
 * (with the Drive link) or "· Download · Save to Google Drive". */
export function TalkDeliveryLine({ d, drive, onChanged }: { d: Delivery; drive: DriveState | null; onChanged: () => void }) {
  const [said, setSaid] = useState<{ text: string; error?: boolean } | null>(null);
  const line = talkLine({ ...d, drive });
  return (
    <div className="dl-talk small">
      <Icon name="doc" size={14} />
      <span className="grow pond-file-name">{line.text}
        {line.buttons && <> · <a className="link" href={pondApi.deliveryDownloadUrl(d.id)} download>{DOWNLOAD}</a> · </>}
        {d.status === "saved" && <> · <DriveLink url={d.drive_link} /></>}</span>
      {line.action && (line.buttons
        ? <DeliveryButton id={d.id} action="save" onDone={onChanged} onSaid={(text, error) => setSaid({ text, error })} className="link strong" />
        : <DeliveryButton id={d.id} action={line.action} onDone={onChanged} onSaid={(text, error) => setSaid({ text, error })} className="link strong" />)}
      {said && <span className={`dl-said${said.error ? " ind-text-bad" : " muted"}`} role="status">{said.text}</span>}
    </div>
  );
}

/** A Tasks row's deliveries: the line and the action button for each. */
export function TaskDeliveries({ items, drive, onChanged }: {
  items: { id: string; title: string; kind: string; status: string; marked: boolean; error: string | null; mine: boolean;
    can_save: boolean; drive_link?: string }[];
  drive: DriveState | null; onChanged: () => void;
}) {
  const [said, setSaid] = useState<{ id: string; text: string; error?: boolean } | null>(null);
  if (!items.length) return null;
  return (
    <ul className="dl-task">
      {items.map((d) => {
        const { text, action } = deliveryLine({ ...d, drive });
        return (
          <li key={d.id}>
            <Icon name="doc" size={14} />
            <span className="grow pond-file-name small">{text}</span>
            {action && <DeliveryButton id={d.id} action={action} onDone={onChanged} onSaid={(t, error) => setSaid({ id: d.id, text: t, error })}
              className={action === "save" ? "primary" : ""} />}
            <DriveLink url={d.drive_link} />
            {said?.id === d.id && <span className={`small dl-said${said.error ? " ind-text-bad" : " muted"}`} role="status">{said.text}</span>}
          </li>
        );
      })}
    </ul>
  );
}

