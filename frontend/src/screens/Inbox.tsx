import { useEffect, useState } from "react";
import { api, type Notice } from "../api";
import { Empty, When } from "../components";

export default function Inbox({ onOpen, onRead }: {
  onOpen: (link: Notice["link"]) => void; onRead: () => void;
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
                <span className="small block">{n.body}</span>
              </span>
            </button>
          </li>
        ))}
        {!items.length && <Empty>Nothing yet.</Empty>}
      </ul>
    </section>
  );
}
