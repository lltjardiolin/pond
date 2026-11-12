// Channels and topics on the orchestrator screen (Figma "05 Channels"): the channel list (desktop column, phone sheet), the
// conversation header, the channel menu, the "Filed in" line and the Move sheet / dialog.
import { useEffect, useRef, useState } from "react";
import { api, ApiError, errorText, type Channel, type ChannelRef, type Topic } from "../api";
import { age } from "../format";
import { Icon } from "../icons";
import { orchName } from "../orchestrator.ts";

const NARROW = "(max-width: 900px)";
const isNarrow = () => window.matchMedia(NARROW).matches;

/** "now", "12m", "2h", "yesterday", "3d". */
function topicAge(iso: string): string {
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 120) return "now";
  if (s >= 86400 && s < 2 * 86400) return "yesterday";
  return age(iso);
}

/** The API lists a channel's newest 20 topics; a full channel offers "Show all". */
const TOPICS_SHOWN = 20;
// Channel names become the #name (2-30 lowercase letters, digits and dashes), so the field stops at 30.
const NAME_CHARS = 30;
const NAME_HINT = "2-30 letters, digits or spaces";

const plural = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;

function OrchTag() {
  return <span className="loki-tag" title={`${orchName()} created this channel`}><Icon name="chiefTag" size={10} />made by {orchName()}</span>;
}

/** A bottom sheet on a phone; on a wider screen a centred dialog, or a popover next to `anchor` when given. */
/** `initialFocus`: a selector inside the box to focus first (a confirm dialog starts on Cancel, not on Delete).
 * Tab and Shift+Tab stay inside the box; closing puts focus back where it was. */
export function Overlay({ label, onClose, anchor, className, initialFocus, placement, children }: {
  label: string; onClose: () => void; anchor?: DOMRect | null; className?: string; initialFocus?: string;
  /** "below-start": always under the button, left-aligned with it (kept on screen). Default: beside, else under. */
  placement?: "below-start";
  children: React.ReactNode;
}) {
  const box = useRef<HTMLDivElement>(null);
  const close = useRef(onClose);
  const first = useRef(initialFocus);
  useEffect(() => { close.current = onClose; });
  useEffect(() => {
    const back = document.activeElement as HTMLElement | null;
    const focusable = () => [...(box.current?.querySelectorAll<HTMLElement>(
      "button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex]:not([tabindex='-1'])") ?? [])];
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") { close.current(); return; }
      if (e.key !== "Tab") return;
      const items = focusable();
      if (!items.length) return;
      const i = items.indexOf(document.activeElement as HTMLElement);
      if (e.shiftKey && (i <= 0)) { e.preventDefault(); items[items.length - 1].focus(); }
      else if (!e.shiftKey && (i === -1 || i === items.length - 1)) { e.preventDefault(); items[0].focus(); }
    };
    document.addEventListener("keydown", onKey);
    const start = first.current ? box.current?.querySelector<HTMLElement>(first.current) : null;
    (start ?? box.current?.querySelector<HTMLElement>("input, [aria-checked='true'], button:not(:disabled)"))?.focus();
    return () => { document.removeEventListener("keydown", onKey); back?.focus?.(); };
  }, []);
  const pop = Boolean(anchor) && !isNarrow();
  let style: React.CSSProperties | undefined;
  if (pop && anchor) {
    const W = 260;
    // Beside the button when there is room (the channel column), else under it, right-aligned (the header).
    style = placement === "below-start"
      ? { left: Math.max(8, Math.min(anchor.left, window.innerWidth - 8 - W)), top: anchor.bottom + 6 }
      : anchor.right + 8 + W <= window.innerWidth - 8
      ? { left: anchor.right + 8, top: Math.max(8, Math.min(anchor.top, window.innerHeight - 200)) }
      : { left: Math.max(8, anchor.right - W), top: anchor.bottom + 6 };
  }
  return (
    <div className={`overlay${pop ? " overlay-pop" : ""}`} onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div ref={box} role="dialog" aria-modal="true" aria-label={label} style={style}
        className={`${pop ? "popover" : "sheet"}${className ? ` ${className}` : ""}`}>
        {!pop && <span className="grabber" aria-hidden />}
        {children}
      </div>
    </div>
  );
}

// --- channel list --------------------------------------------------------------------------------------------

/** The server's slug rule (channels.normalise_slug), to find the archived channel a "restore it instead" refers to. */
const slugOf = (title: string) => title.trim().toLowerCase().replace(/^#+/, "").replace(/[\s_]+/g, "-")
  .replace(/[^a-z0-9-]/g, "").replace(/-{2,}/g, "-").replace(/^-+|-+$/g, "");

/** Channels with a main agent first (server recency order among them), then the rest by recency, #general last. */
function orderChannels<T extends Channel>(list: T[]): T[] {
  const general = list.filter((c) => c.slug === "general");
  const rest = list.filter((c) => c.slug !== "general");
  return [...rest.filter((c) => c.main_agent), ...rest.filter((c) => !c.main_agent), ...general];
}

async function restore(c: ChannelRef, onDone: () => void, setErr: (e: string | null) => void) {
  setErr(null);
  try {
    await api.patch(`/api/v2/orchestrator/channels/${encodeURIComponent(c.id)}`, { archived: false });
    onDone();
  } catch (ex) {
    setErr(errorText(ex, "Couldn't restore the channel."));
  }
}

function NewChannel({ archived, onCreated }: { archived: Channel[]; onCreated: (c: ChannelRef) => void }) {
  const [open, setOpen] = useState(false);
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [restorable, setRestorable] = useState<Channel | null>(null);
  if (!open) return <button className="ch-new-btn" onClick={() => setOpen(true)}>New channel</button>;
  const close = () => { setOpen(false); setErr(null); setTitle(""); setRestorable(null); };
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!title.trim()) return;
    setBusy(true);
    setErr(null);
    setRestorable(null);
    try {
      const r = await api.post<{ channel: ChannelRef }>("/api/v2/orchestrator/channels", { title: title.trim() });
      close();
      onCreated(r.channel);
    } catch (ex) {
      setErr(errorText(ex, "Couldn't create the channel."));
      if (ex instanceof ApiError && ex.status === 409) setRestorable(archived.find((c) => c.slug === slugOf(title)) ?? null);
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="ch-form" onSubmit={submit}>
      <input aria-label="New channel name" aria-describedby="ch-new-hint" value={title} maxLength={NAME_CHARS} autoFocus
        onChange={(e) => setTitle(e.target.value)} placeholder="Channel name, e.g. Acme account" />
      <p id="ch-new-hint" className="small muted">{NAME_HINT}</p>
      <div className="row tight">
        <button className="primary" disabled={busy || !title.trim()}>{busy ? "Creating…" : "Create"}</button>
        <button type="button" className="link strong" onClick={close}>Cancel</button>
      </div>
      {err && <p className="note note-error small" role="alert">{err}</p>}
      {restorable && <button type="button" className="primary" onClick={() => restore(restorable, () => {
        const c = restorable; close(); onCreated(c); }, setErr)}>Restore #{restorable.slug}</button>}
    </form>
  );
}

interface ThreadRow { id: string; title: string; topic?: string | null; updated_at: string }

function ArchivedSection({ archived, onChanged }: { archived: Channel[]; onChanged: () => void }) {
  const [open, setOpen] = useState(false);
  const [err, setErr] = useState<Record<string, string | null>>({});
  if (!archived.length) return null;
  return (
    <div className="ch-archived">
      <button className="ch-archived-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="grow">Archived ({archived.length})</span><span className={`chev${open ? " up" : ""}`}><Icon name="chev" size={16} /></span>
      </button>
      {open && (
        <ul className="ch-archived-list">
          {archived.map((c) => (
            <li key={c.id}>
              <div className="ch-archived-row">
                <span className="ch-text"><span className="ch-slug">#{c.slug}</span><span className="ch-title">{c.title}</span></span>
                <button className="ch-restore" onClick={() => restore(c, onChanged,
                  (e) => setErr((x) => ({ ...x, [c.id]: e })))}>Restore</button>
              </div>
              {err[c.id] && <p className="note note-error small" role="alert">{err[c.id]}</p>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** `onPick`: the channel row was clicked: open its newest topic, or a new conversation in it when it has none. */
export function ChannelList({ channels, archived, activeThread, activeChannel, variant, onOpen, onPick, onMenu, onChanged }: {
  channels: Channel[] | null; archived: Channel[]; activeThread: string | null; activeChannel: string | null;
  variant: "column" | "sheet"; onOpen: (threadId: string) => void; onPick: (c: Channel) => void;
  onMenu: (c: Channel, anchor: DOMRect) => void; onChanged: () => void;
}) {
  // A channel is open when tapped open, or by default when it holds the conversation on screen.
  const [toggled, setToggled] = useState<Record<string, boolean>>({});
  const isOpen = (c: Channel) => toggled[c.id] ?? c.id === activeChannel;
  // "Show all": the channel's full conversation list, fetched again whenever the channel list refreshes.
  const [showAll, setShowAll] = useState<Record<string, boolean>>({});
  const [full, setFull] = useState<Record<string, Topic[]>>({});
  const [allErr, setAllErr] = useState<Record<string, string | null>>({});
  useEffect(() => {
    for (const id of Object.keys(showAll).filter((k) => showAll[k])) {
      api.get<{ data: ThreadRow[] }>(`/api/v2/orchestrator/threads?channel_id=${encodeURIComponent(id)}`)
        .then((r) => {
          setFull((f) => ({ ...f, [id]: r.data.map((t) => ({ thread_id: t.id, topic: t.topic || t.title, updated_at: t.updated_at })) }));
          setAllErr((e) => ({ ...e, [id]: null }));
        })
        .catch((ex) => setAllErr((e) => ({ ...e, [id]: errorText(ex, "Couldn't load this channel's conversations.") })));
    }
  }, [channels, showAll]);
  return (
    <div className={`channels channels-${variant}`}>
      <div className="ch-head">
        {variant === "column" ? <p className="ch-eyebrow grow">CHANNELS</p> : (
          <div className="grow">
            <h2 className="ch-sheet-title">Channels</h2>
            <p className="ch-sheet-sub">Tap a channel to open it</p>
          </div>
        )}
        <NewChannel archived={archived} onCreated={(c) => { setToggled((t) => ({ ...t, [c.id]: true })); onChanged(); }} />
      </div>
      {!channels && <p className="muted small ch-loading">Loading channels…</p>}
      <ul className="ch-list">
        {orderChannels(channels ?? []).map((c) => {
          const open = isOpen(c);
          const all = showAll[c.id] && full[c.id];
          const topics = all ? full[c.id] : c.topics;
          return (
            <li key={c.id}>
              <div className={`ch-row${open ? " open" : ""}`}>
                <button className="ch-main" aria-current={c.id === activeChannel ? "true" : undefined}
                  onClick={() => { setToggled((t) => ({ ...t, [c.id]: true })); onPick(c); }}>
                  <span className="ch-unread" aria-hidden />
                  <span className="ch-text">
                    <span className="ch-top"><span className="ch-slug">#{c.slug}</span>{c.created_by === "loki" && <OrchTag />}</span>
                    <span className="ch-title">{c.title}</span>
                  </span>
                  {c.main_agent && <span className="ch-agent">{c.main_agent}</span>}
                </button>
                <button className="ch-toggle" aria-expanded={open} aria-label={`${open ? "Hide" : "Show"} topics in #${c.slug}`}
                  onClick={() => setToggled((t) => ({ ...t, [c.id]: !open }))}>
                  <span className={`chev${open ? " up" : ""}`}><Icon name="chev" size={16} /></span></button>
                <button className="ch-more" aria-label={`#${c.slug} options`} aria-haspopup="dialog"
                  onClick={(e) => onMenu(c, e.currentTarget.getBoundingClientRect())}><Icon name="more" size={18} /></button>
              </div>
              {open && (
                <ul className="ch-topics" aria-label={`Topics in #${c.slug}`}>
                  {topics.map((t) => (
                    <li key={t.thread_id}>
                      <button className={`topic-row${t.thread_id === activeThread ? " active" : ""}`}
                        aria-current={t.thread_id === activeThread ? "true" : undefined} onClick={() => onOpen(t.thread_id)}>
                        <span className="topic-name">{t.topic}</span>
                        <time dateTime={t.updated_at} title={new Date(t.updated_at).toLocaleString()}>{topicAge(t.updated_at)}</time>
                      </button>
                    </li>
                  ))}
                  {!topics.length && <li className="topic-empty">No conversations yet.</li>}
                  {c.topics.length >= TOPICS_SHOWN && (
                    <li>
                      <button className="link topic-all" disabled={showAll[c.id] && !all && !allErr[c.id]}
                        onClick={() => setShowAll((x) => ({ ...x, [c.id]: !x[c.id] }))}>
                        {!showAll[c.id] ? "Show all" : all ? "Show fewer" : allErr[c.id] ? "Show fewer" : "Loading…"}</button>
                      {showAll[c.id] && allErr[c.id] && <p className="note note-error small" role="alert">{allErr[c.id]}</p>}
                    </li>
                  )}
                </ul>
              )}
            </li>
          );
        })}
      </ul>
      <ArchivedSection archived={archived} onChanged={onChanged} />
    </div>
  );
}

// --- channel menu --------------------------------------------------------------------------------------------

export function ChannelMenu({ channel: c, anchor, onClose, onChanged, onMove }: {
  channel: Channel; anchor: DOMRect | null; onClose: () => void; onChanged: () => void; onMove?: () => void;
}) {
  const [renaming, setRenaming] = useState(false);
  const [title, setTitle] = useState(c.title);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const general = c.slug === "general";
  const pop = Boolean(anchor) && !isNarrow();
  const icon = pop ? 16 : 20;

  async function patch(body: { title?: string; archived?: boolean }, fail: string) {
    setBusy(true);
    setErr(null);
    try {
      await api.patch(`/api/v2/orchestrator/channels/${encodeURIComponent(c.id)}`, body);
      onChanged();
      onClose();
    } catch (ex) {
      setErr(errorText(ex, fail));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Overlay label={`#${c.slug} options`} anchor={anchor} onClose={onClose} className="ch-menu">
      <div className="ch-menu-head">
        <p className="ch-menu-slug">#{c.slug}{c.created_by === "loki" && <OrchTag />}</p>
        <p className="ch-menu-sub">{c.title} · {plural(c.topics.length, "topic")}{c.main_agent ? ` · ${c.main_agent}` : ""}</p>
      </div>
      <hr className="ch-divider" />
      {renaming ? (
        <form className="ch-form" onSubmit={(e) => { e.preventDefault(); if (title.trim()) patch({ title: title.trim() }, "Couldn't rename."); }}>
          <label className="step-label" htmlFor="ch-rename">New name</label>
          <input id="ch-rename" aria-describedby="ch-rename-hint" value={title} maxLength={NAME_CHARS}
            onChange={(e) => setTitle(e.target.value)} />
          <p id="ch-rename-hint" className="small muted">{NAME_HINT}. The #name follows the new name.</p>
          <div className="row tight">
            <button className="primary" disabled={busy || !title.trim() || title.trim() === c.title}>{busy ? "Saving…" : "Save"}</button>
            <button type="button" className="link strong" onClick={() => { setRenaming(false); setErr(null); }}>Back</button>
          </div>
        </form>
      ) : <>
        {onMove && (
          <button className="menu-item menu-move" onClick={() => { onClose(); onMove(); }}>
            <Icon name="folder" size={14} /><span className="menu-text"><span className="menu-label">Move this conversation</span></span>
          </button>
        )}
        <button className="menu-item" disabled={general || busy} onClick={() => setRenaming(true)}>
          <Icon name={pop ? "pencilSm" : "pencil"} size={icon} />
          <span className="menu-text"><span className="menu-label">Rename</span></span>
        </button>
        <button className="menu-item danger" disabled={general || busy} onClick={() => {
          if (window.confirm(`Archive #${c.slug}? It leaves the list; its conversations show under #general until you move them.`))
            patch({ archived: true }, "Couldn't archive.");
        }}>
          <Icon name={pop ? "archiveSm" : "archive"} size={icon} />
          <span className="menu-text"><span className="menu-label">Archive</span>
            <span className="menu-hint">Hides it from the list. Its conversations stay searchable.</span></span>
        </button>
        {general && <p className="small muted ch-menu-note">#general can't be renamed or archived.</p>}
      </>}
      {err && <p className="note note-error small" role="alert">{err}</p>}
      {!pop && <button className="big ch-cancel" onClick={onClose}>Cancel</button>}
    </Overlay>
  );
}

// --- conversation header and filed-in line ---------------------------------------------------------------------

export function ConvHeader({ channel, topic, mainAgent, onOpenList, onMenu }: {
  channel: ChannelRef | null; topic: string; mainAgent: string | null; onOpenList: () => void;
  onMenu: ((anchor: DOMRect) => void) | null;
}) {
  return (
    <div className="conv-head">
      <button className="conv-crumb" aria-haspopup="dialog" onClick={onOpenList}
        aria-label={`${channel ? `#${channel.slug}, ` : ""}${topic}. Channels and topics`}>
        <span className="crumb">
          {channel && <><span className="crumb-ch">#{channel.slug}</span><span className="crumb-sep" aria-hidden>›</span></>}
          <span className="crumb-topic">{topic}</span>
          <Icon name="chev" size={16} />
        </span>
        {mainAgent && <span className="conv-agent"><span className="avatar tiny" aria-hidden>{mainAgent.slice(0, 1).toUpperCase()}</span>
          {mainAgent} · main agent</span>}
      </button>
      {onMenu && <button className="conv-more" aria-label="Channel options" aria-haspopup="dialog"
        onClick={(e) => onMenu(e.currentTarget.getBoundingClientRect())}><Icon name="more" size={18} /></button>}
    </div>
  );
}

export function FiledLine({ where, onMove }: { where: string; onMove: (() => void) | null }) {
  return (
    <p className="filed-line"><Icon name="folder" size={14} /><span className="muted">Filed in</span><b>{where}</b>
      {onMove && <><span className="muted" aria-hidden>·</span><button className="link filed-move" onClick={onMove}>Move</button></>}</p>
  );
}

// --- move ----------------------------------------------------------------------------------------------------

const VISIBLE = 4;

function Radio({ on }: { on: boolean }) {
  return on ? <Icon name="radioOn" size={20} /> : <span className="radio" aria-hidden />;
}

export function MoveDialog({ threadId, channel, topic, channels, onClose, onMoved }: {
  threadId: string; channel: ChannelRef | null; topic: string | null; channels: Channel[];
  onClose: () => void; onMoved: (r: { channel: ChannelRef; topic: string | null }) => void;
}) {
  const current = channel?.id ?? null;
  const [target, setTarget] = useState<string>(current ?? channels[0]?.id ?? "");
  const [all, setAll] = useState(false);
  const [pick, setPick] = useState<string>("new");  // a topic's thread id, or "new"
  const [name, setName] = useState(topic ?? "");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const ordered = [...channels.filter((c) => c.id === current), ...orderChannels(channels.filter((c) => c.id !== current))];
  let shown = all ? ordered : ordered.slice(0, VISIBLE);
  const chosen = channels.find((c) => c.id === target);
  if (chosen && !shown.includes(chosen)) shown = [...shown, chosen];
  const topics = (chosen?.topics ?? []).filter((t) => t.thread_id !== threadId);
  const picked = topics.find((t) => t.thread_id === pick);
  const newTopic = picked ? picked.topic : name.trim();
  const unchanged = target === current && (newTopic || null) === (topic || null);

  async function move() {
    setBusy(true);
    setErr(null);
    try {
      const r = await api.post<{ channel: ChannelRef; topic: string | null }>(`/api/v2/orchestrator/threads/${encodeURIComponent(threadId)}/move`,
        { channel_id: target, ...(newTopic ? { topic: newTopic } : {}) });
      onMoved(r);
      onClose();
    } catch (ex) {
      setErr(errorText(ex, "Couldn't move the conversation."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Overlay label="Move this conversation" onClose={onClose} className="move">
      <div className="move-head">
        <h2>Move this conversation</h2>
        <p>Now in {channel ? `#${channel.slug}` : "#general"}{topic ? ` › ${topic}` : ""}</p>
      </div>
      <div className="move-step" role="radiogroup" aria-label="Pick a channel">
        <p className="move-label">1 · Pick a channel</p>
        {shown.map((c) => (
          <button key={c.id} role="radio" aria-checked={c.id === target} className={`opt${c.id === target ? " on" : ""}`}
            onClick={() => { setTarget(c.id); setPick("new"); }}>
            <Radio on={c.id === target} /><span className="opt-name">#{c.slug}</span>
            {c.id === current ? <span className="opt-current">current</span> : c.main_agent && <span className="opt-side">{c.main_agent}</span>}
          </button>
        ))}
        {!all && ordered.length > VISIBLE && <button className="link strong move-all" onClick={() => setAll(true)}>
          All {ordered.length} channels</button>}
      </div>
      <div className="move-step" role="radiogroup" aria-label="Topic">
        <p className="move-label">2 · Topic in #{chosen?.slug ?? "…"}</p>
        {topics.map((t) => (
          <button key={t.thread_id} role="radio" aria-checked={pick === t.thread_id}
            className={`opt${pick === t.thread_id ? " on" : ""}`} onClick={() => setPick(t.thread_id)}>
            <Radio on={pick === t.thread_id} /><span className="opt-name">{t.topic}</span>
            <span className="opt-side">{topicAge(t.updated_at)}</span>
          </button>
        ))}
        <button role="radio" aria-checked={pick === "new"} className={`opt${pick === "new" ? " on" : ""}`} onClick={() => setPick("new")}>
          <Radio on={pick === "new"} /><span className="opt-name">New topic</span>
        </button>
        {pick === "new" && <input className="move-input" aria-label="New topic name" value={name} maxLength={80}
          onChange={(e) => setName(e.target.value)} placeholder="Topic name" />}
      </div>
      {err && <p className="note note-error small" role="alert">{err}</p>}
      <div className="move-actions">
        <button className="primary big" disabled={busy || !target || unchanged} onClick={move}>{busy ? "Moving…" : "Move"}</button>
        <button className="link strong" onClick={onClose}>Cancel</button>
      </div>
    </Overlay>
  );
}
