import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, mainProfiles, type Integration, type Message, type SessionDetail, type SessionSummary } from "../api";
import { Empty, ErrorNote, NotInVentures, SourceTag, When } from "../components";
import { Icon } from "../icons";
import { isDenied } from "../mine";
import { contentText, tokens } from "../format";
import Composer from "../Composer";

export interface Scope { integrationId: string; profileKey: string }

const LONG = 1400;

function MessageView({ m }: { m: Message }) {
  const [open, setOpen] = useState(false);
  const text = contentText(m.content);
  const isTool = m.role === "tool" || m.display_kind === "tool";
  const long = text.length > LONG;
  if (!text.trim() && !isTool) return null;
  return (
    <li className={`msg msg-${m.role}${isTool ? " msg-toolish" : ""}`}>
      <div className="msg-meta">
        <b>{m.role === "user" ? "You / channel" : m.role === "assistant" ? "Agent" : m.role}</b>
        {m.sender_label && <span className="tag">{m.sender_label}</span>}
        {m.origin_hint === "cron_delivery" && <span className="tag tag-cron">scheduled delivery</span>}
        <When iso={m.timestamp} />
      </div>
      {isTool && !open ? (
        <button className="link" onClick={() => setOpen(true)}>Show tool output ({text.length.toLocaleString()} chars)</button>
      ) : (
        <div className="msg-body">{long && !open ? text.slice(0, LONG) + "…" : text}</div>
      )}
      {long && !isTool && !open && <button className="link" onClick={() => setOpen(true)}>Show all</button>}
    </li>
  );
}

/** A failed read: a member's venture boundary (403) is the warn card, anything else the usual error note. */
function ReadError({ error }: { error: unknown }) {
  if (isDenied(error)) return <NotInVentures>That session belongs to an agent outside your ventures. Members only see their own
    ventures; an owner can add one in Settings → People. The attempt is logged.</NotInVentures>;
  return <ErrorNote error={error} />;
}

export default function Sessions({ integrations, scope, setScope, focus, clearFocus, askAbout, isOwner = true }: {
  /** Release 3.4: a member reads sessions of their ventures' agents only, and never sends (no message box, no orchestrator). */
  isOwner?: boolean;
  integrations: Integration[]; scope: Scope | null; setScope: (s: Scope) => void;
  focus: string | null; clearFocus: () => void; askAbout: (s: { id: string; title: string }) => void;
}) {
  // Release 3.9 (R14): Pond's own agents have no native sessions; their conversations are on their page.
  const readable = useMemo(() => integrations.flatMap((i) =>
    (i.runtime_kind === "pond" || (i.status_only && i.runtime_kind !== "openclaw") ? [] : mainProfiles(i)).filter((p) => p.connectivity === "online").map((p) => ({ i, p }))), [integrations]);
  const current = scope ?? (readable[0] ? { integrationId: readable[0].i.id, profileKey: readable[0].p.profile_key } : null);

  const [list, setList] = useState<SessionSummary[]>([]);
  const [listError, setListError] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);
  const [filter, setFilter] = useState("");
  const [sourceFilter, setSourceFilter] = useState("all");
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<SessionDetail | null>(null);
  const [detailError, setDetailError] = useState<unknown>(null);
  const bottom = useRef<HTMLDivElement>(null);

  const loadList = useCallback(async () => {
    if (!current) return;
    setLoading(true);
    setListError(null);
    try {
      const q = new URLSearchParams({ integration_id: current.integrationId, profile_key: current.profileKey, limit: "100" });
      setList((await api.get<{ data: SessionSummary[] }>(`/api/v2/sessions?${q}`)).data);
    } catch (e) {
      setListError(e);
      setList([]);
    } finally {
      setLoading(false);
    }
  }, [current?.integrationId, current?.profileKey]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => { if (!focus) { setSelected(null); setDetail(null); } loadList(); }, [loadList]); // eslint-disable-line react-hooks/exhaustive-deps

  async function open(id: string, quiet = false) {
    if (!quiet) { setSelected(id); setDetail(null); }
    setDetailError(null);
    try {
      const d = await api.get<SessionDetail>(`/api/v2/sessions/${encodeURIComponent(id)}/messages`);
      setDetail(d);
      return d;
    } catch (e) {
      setDetailError(e);
      return null;
    } finally {
      requestAnimationFrame(() => bottom.current?.scrollIntoView({ block: "end" }));
    }
  }

  useEffect(() => {
    if (!focus) return;
    open(focus).then((d) => {
      if (d && (d.session.integration_id !== current?.integrationId || d.session.profile_key !== current?.profileKey)) {
        setScope({ integrationId: d.session.integration_id, profileKey: d.session.profile_key });
      }
      clearFocus();
    });
  }, [focus]); // eslint-disable-line react-hooks/exhaustive-deps

  const integration = integrations.find((i) => i.id === current?.integrationId);
  const profile = integration?.profiles.find((p) => p.profile_key === current?.profileKey);
  const openclawSend = integration?.runtime_kind === "openclaw" && integration.session_send;
  const sendReason = openclawSend
    ? (list.find((x) => x.id === selected)?.sendable === false ? "This is an automation session (cron, sub-agent or import); it can't be continued from here."
      : profile?.connectivity !== "online" ? "This agent isn't reachable right now." : "")
    : integration?.status_only
    ? "Read-only here. To give this agent work, ask the orchestrator to suggest a task and approve it."
    : !integration?.send_verified ? "Sending isn't verified for this environment yet."
    : integration.contract_state !== "ok" ? "Agent version changed; sending is paused until contract tests pass."
    : profile?.connectivity !== "online" ? "This agent isn't reachable right now." : "";

  const sources = useMemo(() => ["all", ...new Set(list.map((s) => s.source ?? "unknown"))], [list]);
  const shown = list.filter((s) =>
    (sourceFilter === "all" || (s.source ?? "unknown") === sourceFilter) &&
    (!filter || `${s.title ?? ""} ${s.preview ?? ""} ${s.native_session_id}`.toLowerCase().includes(filter.toLowerCase())));
  const summary = list.find((s) => s.id === selected);

  if (!current) return <section><h1>Sessions</h1><Empty>No readable agent profiles yet.</Empty></section>;

  return (
    <section className={`split${selected ? " has-detail" : ""}`}>
      <div className="split-list">
        <header className="page-head compact">
          <h1>Sessions</h1>
          <select aria-label="Agent profile" value={`${current.integrationId}|${current.profileKey}`}
            onChange={(e) => { const [integrationId, profileKey] = e.target.value.split("|"); setScope({ integrationId, profileKey }); }}>
            {readable.map(({ i, p }) => (
              <option key={`${i.id}|${p.profile_key}`} value={`${i.id}|${p.profile_key}`}>{i.display_name} · {p.display_name}</option>
            ))}
          </select>
        </header>
        <div className="filters">
          <input type="search" placeholder="Search titles" value={filter} onChange={(e) => setFilter(e.target.value)} />
          <select aria-label="Source" value={sourceFilter} onChange={(e) => setSourceFilter(e.target.value)}>
            {sources.map((s) => <option key={s} value={s}>{s === "all" ? "All sources" : s}</option>)}
          </select>
          <button onClick={loadList} disabled={loading}>{loading ? "…" : "Refresh"}</button>
        </div>
        <ReadError error={listError} />
        <ul className="session-list">
          {shown.map((s) => (
            <li key={s.id}>
              <button className={`session${s.id === selected ? " active" : ""}`} onClick={() => open(s.id)}>
                <span className="session-title">{s.title || s.preview || s.native_session_id}</span>
                <span className="session-meta">
                  <SourceTag source={s.source} />
                  {s.message_count != null && <span>{s.message_count} msgs</span>}
                  {!!s.participants?.length && <span>with {s.participants.join(", ")}</span>}
                  <When iso={s.last_active_at} />
                </span>
              </button>
            </li>
          ))}
          {!loading && !shown.length && !listError && <Empty>No sessions match.</Empty>}
        </ul>
      </div>

      <div className="split-detail">
        {!selected && <Empty>Select a session to read it.</Empty>}
        {selected && (
          <>
            <header className="detail-head">
              <button className="link back" onClick={() => setSelected(null)}>← Sessions</button>
              <h2>{summary?.title || detail?.session.title || "Session"}</h2>
              {isOwner && <button className="link" onClick={() => askAbout({ id: selected, title: summary?.title || detail?.session.title || "this conversation" })}>
                ✦ Ask about this conversation</button>}
              <p className="muted small">
                <SourceTag source={summary?.source ?? detail?.session.source ?? null} /> · {summary?.model ?? ""}
                {summary?.input_tokens ? <> · {tokens(summary.input_tokens)} used so far</> : null}
                {" · "}<code>{detail?.session.live_tip_native_session_id ?? summary?.native_session_id}</code>
              </p>
            </header>
            <ReadError error={detailError} />
            {!detail && !detailError && <p className="muted">Loading live from the agent…</p>}
            {detail && (
              <div className="messages-scroll">
                <ol className="messages">{detail.data.map((m, n) => <MessageView key={m.native_message_id ?? n} m={m} />)}</ol>
                <div ref={bottom} />
                <p className="muted small center">Read live <When iso={detail.observed_at} />. History is not stored by the command center.</p>
              </div>
            )}
            {!isOwner && <p className="read-only-box small"><Icon name="lock" size={16} />Read only. Members can't message agents.</p>}
            {isOwner && openclawSend && !sendReason && (
              <p className="muted small">Goes into this session only. The agent's reply shows here and is not posted to
                Telegram or any other channel. No automatic retry.</p>
            )}
            {isOwner && <Composer key={selected} sessionId={selected} enabled={!sendReason && navigator.onLine}
              disabledReason={sendReason || "You're offline."} heavyTokens={summary?.input_tokens ?? null}
              onReplied={() => { open(selected, true); loadList(); }} />}
          </>
        )}
      </div>
    </section>
  );
}
