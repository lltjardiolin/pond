import { useEffect, useState } from "react";
import { api, type Notice } from "../api";
import { Empty, When } from "../components";
import { driveLink, noticeAction, OPEN_IN_DRIVE } from "../studioText";
import { DeliveryButton } from "./Deliveries";

/** Release 3.10 Task 12: a file notice's own buttons (an owner's): Save to Google Drive (the tap), Save it again (a
 * failed save), Open Settings → Google (Drive to connect), or Open in Drive (saved). Tapping the notice itself opens
 * the agent's Files tab. */
function FileActions({ n, onDone }: { n: Notice; onDone: () => void }) {
  const [said, setSaid] = useState<{ text: string; error?: boolean } | null>(null);
  const action = noticeAction(n.kind, n.body, !!n.link.final);
  const drive = n.kind === "file_saved" ? driveLink(n.link.drive_link) : null;
  if (!n.link.delivery || (!action && !drive)) return null;
  return (
    <div className="inbox-actions">
      {action && <DeliveryButton id={n.link.delivery} action={action} onDone={onDone} onSaid={(text, error) => setSaid({ text, error })}
        className={action === "save" ? "primary" : ""} />}
      {drive && <a className="link strong dl-drive" href={drive} target="_blank" rel="noopener noreferrer">{OPEN_IN_DRIVE}</a>}
      {said && <span className={`small${said.error ? " ind-text-bad" : " muted"}`} role="status">{said.text}</span>}
    </div>
  );
}

export default function Inbox({ onOpen, onRead, isOwner = false }: {
  onOpen: (link: Notice["link"]) => void; onRead: () => void;
  /** Release 3.10: file notices are an owner's only (a member never gets one); their buttons show for owners. */
  isOwner?: boolean;
}) {
  const [items, setItems] = useState<Notice[]>([]);
  const load = async () => setItems((await api.get<{ data: Notice[] }>("/api/v2/notifications")).data);
  useEffect(() => { load(); }, []);

  async function readAll() {
    await api.post("/api/v2/notifications/read-all");
    await load();
    onRead();
  }

  return (
    <section>
      <header className="page-head row" style={{ justifyContent: "space-between" }}>
        <div>
          <h1>Inbox</h1>
          <p className="muted">Replies, reviews and failures from your agents. No Telegram needed.</p>
        </div>
        <button onClick={readAll} disabled={!items.some((n) => !n.read_at)}>Mark all read</button>
      </header>
      <ul className="inbox">
        {items.map((n) => (
          <li key={n.id} className={n.read_at ? "" : "unread"}>
            <button className="inbox-item" onClick={() => onOpen(n.link)}>
              <span className={`kind kind-${n.kind}`} aria-hidden />
              <span>
                <b>{n.title}</b>
                <span className="muted small"> · <When iso={n.created_at} /></span>
                <span className="small block inbox-body">{n.body}</span>
              </span>
            </button>
            {isOwner && n.kind.startsWith("file_") && <FileActions n={n} onDone={() => void load()} />}
          </li>
        ))}
        {!items.length && <Empty>Nothing yet.</Empty>}
      </ul>
    </section>
  );
}
