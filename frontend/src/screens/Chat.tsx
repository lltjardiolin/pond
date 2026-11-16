// Chat (Figma "07 CHAT", release 2.1; "09 RELEASE 3.1 CHAT"): the owner talks with Claude and ChatGPT on their own sign-ins.
// They can read; only the orchestrator acts. A reply that tags the other engine hands off to it (at most 4 times, then "Your
// turn"). Replies are rendered as text (Markdown without HTML). While a reply is being written the thread is polled
// every 1.5 s. Release 3.1: files (+, drag and drop, paste an image) with what the engines got on each chip; the file
// menu; Delete conversation; tags for the agents and @orchestrator whose replies come back here; Quote; the tap-to-talk mic.
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  api, ApiError, ENGINE_NAME, errorText, isUuid, modelName, upload, type BoardAgent, type ChatAttachment, type ChatConversation,
  type ChatEngine, type ChatEngines, type ChatMessage, type ChatQuote, type ChatStorage, type ChatThread, type InertTag,
  type AttachmentText, type Integration, type Proposal, type VentureOption, type VenturesView,
} from "../api";
import { startModel } from "../chatDefaults";
import {
  ACCEPT, budgetLine, editOutcome, fileUrl, isImage, kindOf, limitOf, messageBody, readLine, sortFiles, type Limit,
} from "../chatFiles";
import { ConfirmDialog } from "../ConfirmDialog";
import { clock, dayLabel, dayWord, listTime } from "../format";
import { Icon } from "../icons";
import { readKey, writeKey } from "../personal";
import { VenturePick } from "../VenturePick";
import { sharedAgents } from "../ventureText";
import {
  editInChat, headerLine, markerLine, mergeStepQuote, MODE_NAME, MODES, pickerNote, sessionAnnouncement, sessionLive,
  stopBody, taggedAgents, typedMode, waitFor, type SessionNoteMeta,
  type ChatSession, type SessionMode, type SessionStep,
} from "../sessionText";
import { useVoice } from "../voice";
import { MicButton, PendingBubble, UndoBar, VoiceHint, VoiceStatus } from "../VoiceParts";
import { Overlay } from "./Channels";
import {
  type Chip, ComposerChips, DeleteConversation, DropZone, FileMenu, ImageView, LimitBanners, SentChips, TextView,
} from "./ChatFiles";
import {
  AgentMessage, Dispatch, InertChips, OrchMessage, MentionMenu, MessageActions, SessionNote, WrapupSteps, type TagOption,
} from "./ChatTags";
import { Markdown } from "./Documents";
import { orchName, orchTag } from "../orchestrator.ts";

const POLL_MS = 1500;
const LOKI_POLL_MS = 3000;    // an @orchestrator question is waiting for its answer
const AGENT_POLL_MS = 15000;  // a tag went out today: its reply may come back into the conversation
const SESSION_POLL_MS = 5000;  // Release 3.7: an agent session runs here, or its wrap-up is on its way
const BOARD_STALE_MS = 30000; // the @ menu's agent chips are refreshed when it opens after this long
const OTHER: Record<ChatEngine, ChatEngine> = { claude: "chatgpt", chatgpt: "claude" };
const TALK_ONLY = "Tools are off for ChatGPT on this server";
const YOUR_TURN = "Your turn";
const MAX_TEXT = 8000;
const TAGS: ChatEngine[] = ["claude", "chatgpt"];
const ENGINE_ROLES = new Set<string>(TAGS);
const MODEL_FIELD = { claude: "model_claude", chatgpt: "model_chatgpt" } as const;

/** Text with @claude / @chatgpt tags marked and **bold** spans; everything stays text. No lookbehind (older Safari). */
function tagged(text: string): React.ReactNode {
  const token = /\*\*([^*\n]+)\*\*|(^|[^\w@./-])@(claude|chatgpt)(?![\w-])/gi;
  const out: React.ReactNode[] = [];
  let last = 0;
  for (let m = token.exec(text); m; m = token.exec(text)) {
    const k = out.length;
    if (m[1] !== undefined) {
      out.push(<Fragment key={k}>{text.slice(last, m.index)}</Fragment>, <b key={k + 1}>{m[1]}</b>);
    } else {
      out.push(<Fragment key={k}>{text.slice(last, m.index)}{m[2]}</Fragment>, <span key={k + 1} className="chat-tag">@{m[3]}</span>);
    }
    last = token.lastIndex;
  }
  out.push(<Fragment key={out.length}>{text.slice(last)}</Fragment>);
  return out;
}

/** The owner's text: lines they quoted ("> ...", from Quote) as a quote block, the rest with its tags marked. */
function OwnerText({ text }: { text: string }) {
  const blocks: { quote: boolean; lines: string[] }[] = [];
  for (const line of text.split("\n")) {
    const quote = /^\s*>/.test(line);
    const last = blocks[blocks.length - 1];
    const body = quote ? line.replace(/^\s*> ?/, "") : line;
    if (last && last.quote === quote) last.lines.push(body); else blocks.push({ quote, lines: [body] });
  }
  return <>{blocks.map((b, k) => (b.quote
    ? <span key={k} className="owner-quote">{b.lines.join("\n").trim()}</span>
    : <Fragment key={k}>{tagged(b.lines.join("\n").replace(/^\n+/, ""))}</Fragment>))}</>;
}

function Mark({ engine }: { engine: ChatEngine }) {
  return <span className={`chat-mark chat-${engine}`} aria-hidden>{engine === "claude" ? "C" : "G"}</span>;
}

function Dots() {
  return <span className="chat-dots" aria-hidden><i /><i /><i /></span>;
}

function HandOff({ from, to }: { from: ChatEngine; to: ChatEngine }) {
  return (
    <p className="chat-handoff">
      <span><i className={`chat-dot chat-${from}`} />{ENGINE_NAME[from]} asked {ENGINE_NAME[to]}
        <Icon name="handoff" size={12} /><i className={`chat-dot chat-${to}`} /></span>
    </p>
  );
}

function Reply({ m, read, copied, onCopy, onQuote, onOrch, onStop, stopping, onSignIn, onPrefill }: {
  m: ChatMessage; read: string | null; copied: boolean; onCopy: () => void; onQuote: () => void; onOrch: () => void;
  onStop: () => void; stopping: boolean; onSignIn: () => void; onPrefill: (t: InertTag) => void;
}) {
  const engine = m.role as ChatEngine;
  if (m.status === "error" && m.error_kind === "signed_out") {
    return (
      <div className="chat-signedout" role="alert">
        <Icon name="alertSm" size={16} />
        <b className="grow">Sign in to {ENGINE_NAME[engine]} again</b>
        <button onClick={onSignIn}>Sign in again</button>
      </div>
    );
  }
  return (
    <div className="chat-reply">
      <Mark engine={engine} />
      <div className={`chat-bubble chat-${engine}`}>
        <p className="chat-meta"><b>{ENGINE_NAME[engine]}{m.model && ` · ${modelName(m.model)}`}</b>
          <time dateTime={m.created_at}>{m.status === "generating" ? "now" : clock(m.created_at)}</time></p>
        {m.text && <Markdown body={m.text} inline={tagged} className="chat-text" empty={null} />}
        {read && m.status !== "error" && <p className="chat-read"><Icon name="paperclip" size={14} /><span>{read}</span></p>}
        <InertChips tags={m.inert_tags} onPrefill={onPrefill} />
        {m.status === "generating" && (
          <div className="chat-generating">
            <Dots /><span className="grow">Generating</span>
            <button className="chat-stop" disabled={stopping} onClick={onStop}><i aria-hidden />Stop</button>
          </div>
        )}
        {m.status === "stopped" && <p className="meta">Stopped.</p>}
        {m.status === "error" && <p className="note note-error small chat-error">{m.error ?? `${ENGINE_NAME[engine]} could not answer.`}</p>}
        {m.status === "done" && <MessageActions copied={copied} onCopy={onCopy} onQuote={onQuote} onOrch={onOrch} />}
      </div>
    </div>
  );
}

/** The model picker in the header: a popover on wide screens, a sheet on a phone. */
function ModelPicker({ engine, engines, value, disabled, onPick }: {
  engine: ChatEngine; engines: ChatEngines | null; value: string | null; disabled: boolean; onPick: (m: string) => void;
}) {
  const [anchor, setAnchor] = useState<DOMRect | null>(null);
  const models = engines?.[engine].models ?? [];
  return (
    <>
      <button className={`chat-picker chat-${engine}`} disabled={disabled || !models.length} aria-haspopup="dialog"
        aria-label={`${ENGINE_NAME[engine]} model: ${modelName(value) || "none"}`}
        onClick={(e) => {
          setAnchor(e.currentTarget.getBoundingClientRect());
        }}>
        <i className={`chat-dot chat-${engine}`} /><span className="muted">{ENGINE_NAME[engine]}</span>
        <b>{modelName(value) || "—"}</b><Icon name="down" size={16} />
      </button>
      {anchor && createPortal(
        <Overlay label={`${ENGINE_NAME[engine]} model`} anchor={anchor} placement="below-start" onClose={() => setAnchor(null)} className="chat-model-menu">
          <p className="ch-eyebrow">{ENGINE_NAME[engine].toUpperCase()} MODEL</p>
          <div role="radiogroup" aria-label={`${ENGINE_NAME[engine]} model`}>
            {models.map((m) => (
              <button key={m} role="radio" aria-checked={m === value} className={`menu-item chat-model${m === value ? " on" : ""}`}
                onClick={() => { setAnchor(null); if (m !== value) onPick(m); }}>
                <span className="grow">{modelName(m)}</span>{m === value && <Icon name="checkOk" size={16} />}
              </button>
            ))}
          </div>
          <p className="meta chat-model-foot">From your {ENGINE_NAME[engine]} sign-in</p>
        </Overlay>,
        // The thread panel has a backdrop filter, which would make it the menu's containing block.
        document.body,
      )}
    </>
  );
}

/** The @ that is being typed right before the caret, and what follows it so far. */
function mentionAt(text: string, caret: number): { start: number; query: string } | null {
  const m = /(^|\s)@([a-z]*)$/i.exec(text.slice(0, caret));
  return m ? { start: caret - m[2].length - 1, query: m[2].toLowerCase() } : null;
}

const CHAT_RESTORE = "uacc-chat-voice-restore";  // per person, sessionStorage (personal.ts)

/** Within the last 24 hours (a rolling window): a tag sent then may still get its reply posted back. */
const today = (iso: string) => Date.now() - Date.parse(iso) < 24 * 3600 * 1000;
const LOKI_WAIT_MS = 10 * 60 * 1000;  // after this an @orchestrator answer is polled at the slow rate (a turn that never ends)

let chipSeq = 0;

export default function Chat({ openId, clearOpen, ownerName, openSettings, integrations = [] }: {
  openId: string | null; clearOpen: () => void; ownerName?: string | null; openSettings: () => void;
  integrations?: Integration[];
}) {
  const [engines, setEngines] = useState<ChatEngines | null>(null);
  const [list, setList] = useState<ChatConversation[] | null>(null);
  const [q, setQ] = useState("");
  const [activeId, setActiveId] = useState<string | null>(null);
  const [composing, setComposing] = useState(false);  // a new chat on screen (phone: the thread is open)
  const [conv, setConv] = useState<ChatConversation | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [cards, setCards] = useState<Record<string, Proposal>>({});
  // Release 3.7 (spec call 5): the header's venture picker (shown once some agent is in two or more ventures)
  const [ventures, setVentures] = useState<{ options: VentureOption[]; shared: boolean }>({ options: [], shared: false });
  const [draftVenture, setDraftVenture] = useState<string | null>(null);  // picked for a chat not yet created (fix M1)
  const [generating, setGenerating] = useState(false);
  const [draft, setDraft] = useState<Partial<Record<ChatEngine, string>>>({});  // models picked for a chat not yet created
  // Words a closed Chat left unsent (spoken inside the 3-second undo) come back into the box.
  const [text, setText] = useState(() => {
    const t = readKey("session", CHAT_RESTORE) ?? "";
    writeKey("session", CHAT_RESTORE, null);
    return t;
  });
  const [sending, setSending] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [enginesError, setEnginesError] = useState(false);
  const [copied, setCopied] = useState<string | null>(null);
  const [toOrch, setToOrch] = useState<ChatMessage | null>(null);
  const [orchBusy, setOrchBusy] = useState(false);
  const [orchError, setOrchError] = useState<string | null>(null);
  const [mention, setMention] = useState<{ start: number; query: string; pick: number } | null>(null);
  // Release 3.1: files, the @ menu's agents, Quote, the file menu, Delete conversation.
  const [chips, setChips] = useState<Chip[]>([]);
  const [limits, setLimits] = useState<Limit[]>([]);
  const [storage, setStorage] = useState<ChatStorage | null>(null);
  const [dragging, setDragging] = useState(0);  // files over the conversation (0: none)
  const [board, setBoard] = useState<BoardAgent[] | null>(null);
  // `steps`: a quote made by Edit in Chat (the plan steps' owners it holds), not the owner's own Quote of a whole message
  const [quotes, setQuotes] = useState<(ChatQuote & { at: string; who: string; steps?: string[] })[]>([]);
  const [prefilled, setPrefilled] = useState<string | null>(null);  // "Prefilled from Claude's suggestion"
  const [editing, setEditing] = useState<Proposal | null>(null);  // the card Edit came from: closed when the new one is sent
  // Release 3.7 (spec Part 2): the conversation's latest agent session, the composer's mode picker, Stop's confirm.
  const [session, setSession] = useState<ChatSession | null>(null);
  const [mode, setMode] = useState<SessionMode | null>(null);
  const [waitOn, setWaitOn] = useState(false);  // final fix (owner decision): the "Wait for the webhook agent" toggle
  const [stopAsk, setStopAsk] = useState(false);
  const [stopBusy, setStopBusy] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const [announce, setAnnounce] = useState("");  // fix round 1 (M3): the one polite live region's latest session change
  const seenSession = useRef<{ conv: string | null; note: string | null; state: string } | null>(null);
  const [textView, setTextView] = useState<{ a: ChatAttachment; data: AttachmentText | null; error: string | null } | null>(null);
  const [fileMenu, setFileMenu] = useState<{ a: ChatAttachment; at: DOMRect | null } | null>(null);
  const [fileBusy, setFileBusy] = useState(false);
  const [fileNote, setFileNote] = useState<{ text: string; doc?: string; bad?: boolean } | null>(null);
  const [removing, setRemoving] = useState<ChatAttachment | null>(null);
  const [viewImage, setViewImage] = useState<ChatAttachment | null>(null);
  const [convMenu, setConvMenu] = useState<DOMRect | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const viewing = useRef<string | null>(null);  // the conversation on screen right now
  const input = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const wasGenerating = useRef(false);
  const boardAt = useRef(0);
  const dragDepth = useRef(0);
  const textRef = useRef(text);  // the composer's text right now (a send that ends late must not wipe newer typing)
  useEffect(() => { textRef.current = text; });
  const chipsRef = useRef(chips);
  useEffect(() => { chipsRef.current = chips; });
  const quotesRef = useRef(quotes);
  useEffect(() => { quotesRef.current = quotes; });
  const messagesRef = useRef(messages);
  useEffect(() => { messagesRef.current = messages; });
  const creating = useRef<Promise<string> | null>(null);
  // The chat this screen made for a file in this session (null: none). Only it may be cleaned up on leaving, and only
  // through the server's only_if_empty check, so a conversation that is merely not loaded yet is never touched (C-1).
  const madeForFiles = useRef<string | null>(null);  // a new chat being made for its first file (one, not two)
  const drafts = useRef(new Map<string | null, string>());  // unsent text per conversation (null: a new chat)

  const loadEngines = useCallback(async () => {
    try { setEngines(await api.get<ChatEngines>("/api/v2/chat/engines")); setEnginesError(false); }
    catch { setEnginesError(true); /* keeps the last state; retried when a reply chain ends */ }
  }, []);
  const loadList = useCallback(async (query: string) => {
    try {
      const qs = query.trim() ? `?q=${encodeURIComponent(query.trim())}` : "";
      setList((await api.get<{ data: ChatConversation[] }>(`/api/v2/chat/conversations${qs}`)).data);
      setListError(null);
    } catch (e) { setListError(errorText(e, "Couldn't load your chats.")); }
  }, []);
  const loadStorage = useCallback(async () => {
    try { setStorage(await api.get<ChatStorage>("/api/v2/chat/storage")); } catch { /* the server checks the cap anyway */ }
  }, []);
  const loadBoard = useCallback(async () => {
    boardAt.current = Date.now();
    try { setBoard((await api.get<{ agents: BoardAgent[] }>("/api/v2/board")).agents); } catch { /* the menu still lists the engines and the orchestrator */ }
  }, []);
  const qRef = useRef(q);
  useEffect(() => { qRef.current = q; });
  const reloadList = useCallback(() => loadList(qRef.current), [loadList]);

  /** `first`: the conversation was just opened, so its unsent files become the composer's chips. */
  const loadMessages = useCallback(async (id: string, first = false) => {
    const r = await api.get<ChatThread>(`/api/v2/chat/conversations/${encodeURIComponent(id)}/messages`);
    if (viewing.current !== id) return;
    setConv(r.conversation);
    setVentures({ options: r.venture_options ?? [], shared: !!r.shared_agents });
    setMessages(r.messages);
    setSession(r.session ?? null);
    setCards((c) => {
      const next = { ...c, ...(r.cards ?? {}) };
      for (const [k, v] of Object.entries(c)) if (v.label === "Replaced" && next[k]) next[k] = { ...next[k], label: "Replaced" };
      return next;
    });
    setGenerating(r.generating);
    // Quotes kept by the server but no longer on screen (a reload, another device): dropped, so the owner's next message
    // is marked as read from Chat only for text they can see they quoted (review I-2).
    if (first && r.pending_quotes?.length) api.del(`/api/v2/chat/conversations/${encodeURIComponent(id)}/quote`).catch(() => {});
    if (first) {
      setChips((r.pending_attachments ?? []).map((a) => ({ key: `s${a.id}`, name: a.name, size: a.size, kind: a.kind, progress: null, att: a, error: null })));
    }
    if (wasGenerating.current && !r.generating) { reloadList(); loadEngines(); }  // new preview; a sign-out it found
    wasGenerating.current = r.generating;
  }, [reloadList, loadEngines]);

  /** Leaving the conversation on screen: its uploads stop; quotes shown only here are dropped on the server too
   * (so they cannot taint a later message, review I-2); its draft is kept for when it is opened again; and a chat
   * that was made for a file and ended with no message and no file is deleted (review M-2). */
  const leave = useCallback((next: string | null) => {
    const left = viewing.current;
    for (const c of chipsRef.current) c.abort?.();
    if (left && quotesRef.current.length) api.del(`/api/v2/chat/conversations/${encodeURIComponent(left)}/quote`).catch(() => {});
    if (left && left === madeForFiles.current && !messagesRef.current.length && !chipsRef.current.some((c) => c.att)) {
      // The server refuses (409) if anything is in it after all: a late upload, a message from another device.
      api.del(`/api/v2/chat/conversations/${encodeURIComponent(left)}?only_if_empty=1`).then(() => loadList(qRef.current), () => {});
    }
    madeForFiles.current = null;
    drafts.current.set(left, textRef.current);
    if (next !== left) setText(drafts.current.get(next) ?? "");
    creating.current = null;
  }, [loadList]);

  const open = useCallback(async (id: string | null) => {
    leave(id);
    viewing.current = id;
    wasGenerating.current = false;
    setActiveId(id);
    setComposing(id === null);
    setConv(null);
    setMessages([]);
    setCards({});
    setChips([]);
    setLimits([]);
    setQuotes([]);
    setPrefilled(null);
    setEditing(null);
    setSession(null); setMode(null); setWaitOn(false); setStopAsk(false); setAnnounce("");
    setGenerating(false);
    setError(null);
    setDraft({}); setDraftVenture(null);
    setMention(null);
    if (!id) { setTimeout(() => input.current?.focus(), 0); return; }
    try { await loadMessages(id, true); } catch (e) {
      if (viewing.current === id) { setError(errorText(e, "Couldn't open that chat. It may have been removed.")); }
    }
  }, [loadMessages, leave]);

  useEffect(() => { loadEngines(); loadStorage(); loadBoard(); }, [loadEngines, loadStorage, loadBoard]);
  useEffect(() => () => { for (const c of chipsRef.current) c.abort?.(); }, []);
  // A file dropped anywhere but the drop zone must not open in the app's tab (and lose the draft), review I-5.
  useEffect(() => {
    const guard = (e: DragEvent) => { if ([...(e.dataTransfer?.types ?? [])].includes("Files")) e.preventDefault(); };
    const end = (e: DragEvent) => { guard(e); dragDepth.current = 0; setDragging(0); };
    window.addEventListener("dragover", guard);
    window.addEventListener("drop", end);
    return () => { window.removeEventListener("dragover", guard); window.removeEventListener("drop", end); };
  }, []);
  useEffect(() => {
    const t = window.setTimeout(() => loadList(q), q ? 250 : 0);
    return () => window.clearTimeout(t);
  }, [q, loadList]);
  // A deep link (#chat?c=<id>) opens that conversation.
  useEffect(() => {
    if (!openId) return;
    clearOpen();
    if (isUuid(openId)) open(openId);
  }, [openId, clearOpen, open]);

  // Poll while a reply is being written (1.5 s), while an @orchestrator question waits for its answer (3 s), and slowly while a
  // tag sent today may still get its reply posted back (15 s). Stops when the screen is hidden.
  const lastOwnerAsked = [...messages].reverse().find((m) => m.role === "owner" && m.dispatched?.some((d) => d.kind === "asked"));
  const orchWaiting = Boolean(lastOwnerAsked && !messages.some((m) => m.role === "loki" && Date.parse(m.created_at) >= Date.parse(lastOwnerAsked.created_at)));
  // Only what can still bring a reply: a fixed request sent, or a card approved, with no agent message for its task yet
  // (review M-4). A card still open has sent nothing, so it brings nothing.
  const answeredTasks = new Set(messages.filter((m) => m.role === "agent" && m.task_id).map((m) => m.task_id));
  const awaiting = messages.some((m) => m.role === "owner" && today(m.created_at) && m.dispatched?.some((d) => {
    const task = d.kind === "sent" ? d.task_id : d.kind === "card" && d.card_id ? cards[d.card_id]?.task_id : null;
    return Boolean(task && !answeredTasks.has(task));
  }));
  const orchFresh = orchWaiting && Date.now() - Date.parse(lastOwnerAsked!.created_at) < LOKI_WAIT_MS;
  // fix round 1 (M6): the orchestrator busy with the wrap-up ("waiting", retried for up to 30 minutes) polls at the slow pace
  const every = generating ? POLL_MS : orchFresh ? LOKI_POLL_MS
    : sessionLive(session) ? (session?.state !== "running" && session?.wrapup_state === "waiting" ? AGENT_POLL_MS : SESSION_POLL_MS)
    : orchWaiting || awaiting ? AGENT_POLL_MS : null;
  useEffect(() => {
    if (!activeId || every === null) return;
    let timer: number | undefined;
    let inFlight = false;  // one request at a time: a slow answer is never overtaken by the next tick
    const tick = () => {
      if (inFlight || viewing.current !== activeId) return;
      inFlight = true;
      loadMessages(activeId).catch(() => {}).finally(() => { inFlight = false; });
    };
    const start = () => { if (timer === undefined && !document.hidden) timer = window.setInterval(tick, every); };
    const stop = () => { if (timer !== undefined) { window.clearInterval(timer); timer = undefined; } };
    const onVisibility = () => { if (document.hidden) stop(); else { tick(); start(); } };
    start();
    document.addEventListener("visibilitychange", onVisibility);
    return () => { stop(); document.removeEventListener("visibilitychange", onVisibility); };
  }, [activeId, every, loadMessages]);

  // Keep the newest message in view.
  const last = messages[messages.length - 1];
  useEffect(() => {
    const el = scroller.current;
    if (el) el.scrollTop = el.scrollHeight;
    // A phone scrolls the page itself.
    if (last && window.matchMedia?.("(max-width: 900px)").matches) window.scrollTo(0, document.documentElement.scrollHeight);
  }, [last?.id, last?.status, conv?.notice]); // eslint-disable-line react-hooks/exhaustive-deps

  const modelOf = (e: ChatEngine): string | null => (conv ? conv[MODEL_FIELD[e]] ?? engines?.[e].default ?? null
    : draft[e] ?? startModel(e, engines));

  async function pickModel(e: ChatEngine, model: string) {
    if (!activeId) { setDraft((d) => ({ ...d, [e]: model })); return; }
    try {
      const r = await api.patch<{ conversation: ChatConversation }>(`/api/v2/chat/conversations/${encodeURIComponent(activeId)}`,
        { [MODEL_FIELD[e]]: model });
      if (viewing.current === activeId) setConv((c) => ({ ...r.conversation, generating: c?.generating ?? false }));
    } catch (ex) { setError(errorText(ex, "Couldn't change the model.")); }
  }

  /** The header's venture: the conversation's, or the one picked for a new chat. */
  const chatVenture = activeId ? conv?.venture_id ?? null : draftVenture;
  // Fix M1: a new chat has no conversation to read the ventures from, so they come from the Ventures list.
  useEffect(() => {
    api.get<VenturesView>("/api/v2/ventures").then((v) => setVentures((cur) => cur.options.length ? cur
      : { options: v.ventures.map((x) => ({ id: x.id, title: x.title })), shared: sharedAgents(v.ventures) }))
      .catch(() => { /* no picker until a conversation is opened */ });
  }, []);

  /** Release 3.7: the venture this conversation is for; a tag in it gives a shared agent's card that venture. */
  async function pickVenture(id: string | null) {
    if (!activeId) { setDraftVenture(id); return; }
    try {
      const r = await api.patch<{ conversation: ChatConversation }>(`/api/v2/chat/conversations/${encodeURIComponent(activeId)}`,
        { venture_id: id });
      if (viewing.current === activeId) setConv((c) => ({ ...r.conversation, generating: c?.generating ?? false }));
    } catch (ex) { setError(errorText(ex, "Couldn't change the venture.")); }
  }

  /** A new chat is made on the server when its first file is attached (a file needs a conversation to belong to). */
  async function ensureConversation(): Promise<string> {
    if (viewing.current) return viewing.current;
    // Files added twice before the chat exists (a paste, then a drop) share one new chat (review M-1).
    creating.current ??= (async () => {
      const models: Record<string, string> = {};
      for (const e of TAGS) { const m = modelOf(e); if (m) models[MODEL_FIELD[e]] = m; }
      if (draftVenture) models.venture_id = draftVenture;
      const created = (await api.post<{ conversation: ChatConversation }>("/api/v2/chat/conversations", models)).conversation;
      if (viewing.current === null) {
        viewing.current = created.id;
        setActiveId(created.id);
        setConv(created);
        setDraft({}); setDraftVenture(null);
        madeForFiles.current = created.id;
      }
      return created.id;
    })();
    try { return await creating.current; } catch (e) { creating.current = null; throw e; }
  }

  // --- files ---
  const patchChip = (key: string, fn: (c: Chip) => Chip) => setChips((cs) => cs.map((c) => (c.key === key ? fn(c) : c)));

  async function addFiles(files: File[]) {
    if (!files.length) return;
    setError(null);
    const held = chipsRef.current.filter((c) => !c.error);
    const inflight = held.filter((c) => !c.att).reduce((n, c) => n + c.size, 0);
    const sorted = sortFiles(files, { count: held.length, bytes: held.reduce((n, c) => n + c.size, 0) },
      storage ? { used: storage.used + inflight, cap: storage.cap } : null);
    setLimits(sorted.limits);
    const refused: Chip[] = sorted.refused.map(({ file, reason }) => ({
      key: `c${++chipSeq}`, name: file.name, size: file.size, kind: kindOf(file.name) ?? file.name.split(".").pop() ?? null,
      progress: null, att: null, error: reason }));
    const going: { chip: Chip; file: File }[] = sorted.go.map((file) => ({
      file, chip: { key: `c${++chipSeq}`, name: file.name, size: file.size, kind: kindOf(file.name), progress: 0, att: null, error: null } }));
    setChips((cs) => [...cs, ...refused, ...going.map((g) => g.chip)]);
    if (!going.length) return;
    let id: string;
    try { id = await ensureConversation(); } catch (e) {
      const why = errorText(e, "Couldn't start a chat for the files. Try again.");
      setChips((cs) => cs.map((c) => (going.some((g) => g.chip.key === c.key) ? { ...c, progress: null, error: why } : c)));
      return;
    }
    for (const { chip, file } of going) {
      const job = upload<{ attachment: ChatAttachment }>(`/api/v2/chat/conversations/${encodeURIComponent(id)}/attachments`, file,
        (f) => patchChip(chip.key, (c) => ({ ...c, progress: f })));
      patchChip(chip.key, (c) => ({ ...c, abort: job.abort }));
      job.done.then((r) => {
        // Removed while its last bytes were going, or the chat was left: the unsent chip must not linger (review M-11).
        if (viewing.current !== id || !chipsRef.current.some((c) => c.key === chip.key)) {
          api.del(`/api/v2/chat/attachments/${encodeURIComponent(r.attachment.id)}`).then(loadStorage, () => {});
          return;
        }
        patchChip(chip.key, (c) => ({ ...c, att: r.attachment, progress: null, abort: undefined }));
        loadStorage();
      }, (e) => {
        if (viewing.current !== id) return;
        if (e instanceof ApiError && e.status === 0 && e.detail === "cancelled") return;  // removed while uploading
        const why = errorText(e, "Couldn't upload. Check your connection and try again.");
        const limit = limitOf(why);
        if (limit) setLimits((l) => (l.includes(limit) ? l : [...l, limit]));
        patchChip(chip.key, (c) => ({ ...c, progress: null, abort: undefined, error: why }));
      });
    }
  }

  function removeChip(c: Chip) {
    setChips((cs) => {
      const next = cs.filter((x) => x.key !== c.key);
      if (next.filter((x) => !x.error).length < 5) setLimits((l) => l.filter((x) => x !== "count"));
      return next;
    });
    c.abort?.();
    if (c.att) api.del(`/api/v2/chat/attachments/${encodeURIComponent(c.att.id)}`).then(loadStorage, () => {});
  }

  /** Names for files pasted from the clipboard ("image.png" from every screenshot) get the time instead. */
  function onPaste(e: React.ClipboardEvent<HTMLTextAreaElement>) {
    const files = [...(e.clipboardData?.files ?? [])];
    if (!files.length) return;
    // Cells from Excel or a rich snippet come with an image of themselves: the text still pastes (review M-8).
    if (!e.clipboardData.getData("text/plain")) e.preventDefault();
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
    addFiles(files.map((f, n) => (/^image\.(png|jpe?g)$/i.test(f.name)
      ? new File([f], `pasted-${stamp}${files.length > 1 ? `-${n + 1}` : ""}.${f.name.split(".").pop()}`, { type: f.type }) : f)));
  }

  const hasFiles = (e: React.DragEvent) => [...(e.dataTransfer?.types ?? [])].includes("Files");
  const drag = {
    onDragEnter: (e: React.DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth.current += 1;
      setDragging(Math.max(1, e.dataTransfer.items?.length ?? 1));
    },
    onDragOver: (e: React.DragEvent) => { if (hasFiles(e)) { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; } },
    onDragLeave: (e: React.DragEvent) => {
      if (!hasFiles(e)) return;
      dragDepth.current = Math.max(0, dragDepth.current - 1);
      if (!dragDepth.current) setDragging(0);
    },
    onDrop: (e: React.DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth.current = 0;
      setDragging(0);
      addFiles([...e.dataTransfer.files]);
    },
  };

  // --- the file menu ---
  const filesOf = (ms: ChatMessage[]) => ms.flatMap((m) => m.attachments ?? []);
  async function openFile(a: ChatAttachment) {
    if (a.removed) return;
    if (isImage(a.kind)) { setViewImage(a); return; }
    // Fetched first, so a signed-out session or a file removed elsewhere shows its reason instead of saving the error
    // as the file (review M-10). The server sends it as an attachment: this downloads, never opens.
    try {
      const r = await fetch(fileUrl(a), { credentials: "same-origin", cache: "no-store" });
      if (!r.ok) {
        const detail = (await r.json().catch(() => ({}))).detail;
        throw new ApiError(r.status, typeof detail === "string" ? detail : r.status === 410 ? "this file was removed" : "Couldn't download the file.");
      }
      const url = URL.createObjectURL(await r.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = a.name;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (e) {
      setError(errorText(e, "Couldn't download the file. Check your connection and try again."));
    }
  }
  async function openText(a: ChatAttachment) {
    setFileMenu(null);
    setTextView({ a, data: null, error: null });
    try {
      const data = await api.get<AttachmentText>(`${fileUrl(a)}/text`);
      setTextView((t) => (t?.a.id === a.id ? { a, data, error: null } : t));
    } catch (e) {
      setTextView((t) => (t?.a.id === a.id ? { a, data: null, error: errorText(e, "Couldn't load the text.") } : t));
    }
  }
  async function saveFile(a: ChatAttachment) {
    setFileBusy(true);
    setFileNote(null);
    try {
      const d = await api.post<{ id: string; similar?: { title: string }[] }>(
        `/api/v2/chat/attachments/${encodeURIComponent(a.id)}/save-document`);
      setFileNote({ text: d.similar?.length ? `Saved to Documents as untrusted. You already have a document called “${d.similar[0].title}”.`
        : `Saved to Documents as untrusted. ${orchName()} treats it as outside text.`, doc: d.id });
    } catch (e) {
      setFileNote({ text: errorText(e, "Couldn't save it to Documents."), bad: true });
    } finally { setFileBusy(false); }
  }
  async function removeFile(a: ChatAttachment) {
    setFileBusy(true);
    try {
      const r = await api.del<{ attachment: ChatAttachment }>(`/api/v2/chat/attachments/${encodeURIComponent(a.id)}`);
      setMessages((ms) => ms.map((m) => (m.attachments?.some((x) => x.id === a.id)
        ? { ...m, attachments: m.attachments.map((x) => (x.id === a.id ? r.attachment : x)) } : m)));
      setRemoving(null);
      setFileMenu(null);
      loadStorage();
    } catch (e) {
      setError(errorText(e, "Couldn't remove the file."));
      setRemoving(null);
    } finally { setFileBusy(false); }
  }

  // --- Quote ---
  /** `part`: only this part of the message is shown and sent as the quote (Edit in Chat on one plan step); the server
   * still holds the whole message as the composer's quoted context, so the next message is tainted by it either way. */
  async function quote(body: { message_id: string } | { attachment_id: string }, who: string, at: string,
    part?: { text: string; steps: string[] }): Promise<boolean> {
    if (!activeId) return false;
    setFileMenu(null);
    try {
      const r = await api.post<{ quote: ChatQuote }>(`/api/v2/chat/conversations/${encodeURIComponent(activeId)}/quote`, body);
      if (viewing.current !== activeId) return false;
      setQuotes((qs) => [...qs.filter((x) => x.id !== r.quote.id), { ...r.quote, who, at, ...(part ?? {}) }]);
      setTimeout(() => input.current?.focus(), 0);
      return true;
    } catch (e) { setError(errorText(e, "Couldn't quote that.")); return false; }
  }

  /** Edit in Chat on a plan step Make task refused (draft first), review M-6: the step's words are the orchestrator's, so they go
   * in as a Quote of the wrap-up (pending_quotes on the server: the owner's message is marked as read from Chat and the card
   * it makes says so), never as typed text; the text box gets only the step owner's tag. A failed quote adds nothing. */
  async function editStep(m: ChatMessage, step: { agent: string; text: string }) {
    const e = editInChat(step);
    // Fix round 1: a second step of the same wrap-up joins the first in one chip (one pending quote per message);
    // the owner's own Quote of the whole wrap-up already holds it, so that one stays
    const merged = mergeStepQuote(quotesRef.current.find((x) => x.id === m.id), step);
    const ok = "keep" in merged || await quote({ message_id: m.id }, merged.who, m.created_at, { text: merged.text, steps: merged.steps });
    if (!ok) return;
    prefill(e.tag, `${orchName()}'s plan step`);
  }
  function dropQuote(id: string) {
    const left = quotes.filter((x) => x.id !== id);
    setQuotes(left);
    // The server keeps the quoted context until the owner's next message: the removed source leaves it now, so the next
    // message is tainted by exactly the quotes still shown (final review P2); with none left it is cleared.
    if (!activeId) return;
    const conv = encodeURIComponent(activeId);
    const done = left.length ? api.del(`/api/v2/chat/conversations/${conv}/quote/${encodeURIComponent(id)}`)
      : api.del(`/api/v2/chat/conversations/${conv}/quote`);
    done.catch((e) => {
      setError(errorText(e, "Couldn't remove the quote from this conversation. It may still count for your next message."));
    });
  }

  /** A chip in a reply or the Edit on a card: into the composer, never sent by itself. */
  function prefill(t: string, from: string | null) {
    setText((x) => {
      const cur = x.trim();
      return (cur ? (cur.includes(t.trim()) ? x : `${x.replace(/\s*$/, " ")}${t}`) : t).slice(0, MAX_TEXT);
    });
    setPrefilled(from);
    setTimeout(() => { const el = input.current; if (el) { el.focus(); el.setSelectionRange(el.value.length, el.value.length); } }, 0);
  }

  // --- sending ---
  const ready = chips.filter((c) => c.att);
  const uploading = chips.some((c) => !c.att && !c.error);

  async function send(spoken?: string) {
    if (spoken === undefined && voice.phase !== "idle") return;  // listening, or a spoken message is pending
    const sent = spoken ?? text;
    const typed = sent.trim();
    const quoted = quotes.length > 0;
    const body = messageBody(quotes, sent);
    const files = spoken === undefined ? ready : [];
    const from = viewing.current;  // the conversation (null: a new chat) this text was typed in
    if ((!typed && !files.length) || sending || generating || (spoken === undefined && uploading)) return;
    if (budgetLine(quotes, sent)?.over) {  // the server's 8,000 limit covers the quotes too (final review P2)
      setError(budgetLine(quotes, sent)!.text);
      return;
    }
    setSending(true);
    setError(null);
    setMention(null);
    let id = activeId;
    let created: ChatConversation | null = null;  // made for this send; shown only once the message is in
    try {
      if (!id) {
        const models: Record<string, string> = {};
        for (const e of TAGS) { const m = modelOf(e); if (m) models[MODEL_FIELD[e]] = m; }
        if (draftVenture) models.venture_id = draftVenture;
        created = (await api.post<{ conversation: ChatConversation }>("/api/v2/chat/conversations", models)).conversation;
        id = created.id;
      }
      const r = await api.post<{ message: ChatMessage; engines: ChatEngine[] }>(
        `/api/v2/chat/conversations/${encodeURIComponent(id)}/messages`, {
          text: body, attachment_ids: files.map((c) => c.att!.id),
          // Release 3.4: text the app prefilled (a card's Edit, a suggestion) is not the owner's own words for @orchestrator
          composed: prefilled ? "app" : undefined,
          // Release 3.7: the mode picker (with two or more tagged agents it starts a session; the server decides)
          ...(sessionMode ? { mode: sessionMode } : {}),
          // final fix: the rounds wait for the outside agent (else they only summarize at the end)
          ...(sessionMode && waitBox?.checked ? { wait_outside: true } : {}),
        });
      // Clear the composer only if it still holds what was sent, in the same conversation: text typed meanwhile, or
      // a draft in another chat opened while the send was pending, stays.
      if (viewing.current === from || (from === null && viewing.current === id)) {
        if (spoken === undefined && textRef.current === sent) setText("");
        if (quoted) setQuotes([]);
        setPrefilled(null);
        setMode(null); setWaitOn(false);
        if (id === madeForFiles.current) madeForFiles.current = null;  // it has a message now: never cleaned up
        // Sent from a card's Edit: the new message makes the new card, so the first one is closed (review I-3).
        // Only when that agent got its new card (or the fixed request): a refusal (the daily cap, say) keeps the first
        // card open and says why (final review P2).
        const old = editing;
        setEditing(null);
        if (old?.nonce && old.status === "proposed") {
          const out = editOutcome(old, r.message.dispatched);
          if (out.replace) {
            api.post(`/api/v2/proposals/${encodeURIComponent(old.id)}/dismiss`, { nonce: old.nonce })
              .then(() => setCards((c) => ({ ...c, [old.id]: { ...old, status: "dismissed", nonce: null, label: "Replaced" } })), () => {});
          } else setError(out.why);
        }
        // The files went with it; refused ones never would, so they go too.
        if (spoken === undefined) { setChips((cs) => cs.filter((c) => !files.includes(c) && !c.error)); setLimits([]); }
      }
      if (created && viewing.current === null) {
        viewing.current = id;
        setActiveId(id);
        setConv(created);
        setDraft({}); setDraftVenture(null);
      }
      if (viewing.current === id) {
        setMessages((ms) => [...ms, r.message]);
        // Only agents or the orchestrator tagged: no engine answers, so nothing is being written.
        const writes = (r.engines ?? ["claude"]).length > 0;
        setGenerating(writes);
        // The chain runs in the background and may end before the first poll: the next loadMessages then takes the
        // "chain ended" path (new preview, sign-in status) instead of seeing "never generating".
        wasGenerating.current = writes;
        setConv((c) => (c ? { ...c, notice: null } : c));
      }
      reloadList();
      if (files.length) loadStorage();
      if (r.message.dispatched?.length) loadBoard();
      await loadMessages(id).catch(() => {});
    } catch (e) {
      setError(errorText(e, "Couldn't send. Check your connection and try again."));
      if (created && e instanceof ApiError) {
        // The server refused the first message (the hourly cap, say): the new chat stays empty, so it is archived and
        // the draft stays on screen for another try. Without an answer it may have arrived, so the chat is kept.
        api.patch(`/api/v2/chat/conversations/${encodeURIComponent(created.id)}`, { archived: true }).catch(() => {});
      } else if (created && viewing.current === null) {
        viewing.current = created.id;
        setActiveId(created.id);
        setConv(created);
        setDraft({}); setDraftVenture(null);
        reloadList();
        loadMessages(created.id).catch(() => {});
      } else if (id) loadMessages(id).catch(() => {});
    } finally {
      setSending(false);
    }
  }

  async function stop() {
    if (!activeId) return;
    setStopping(true);
    try {
      await api.post(`/api/v2/chat/conversations/${encodeURIComponent(activeId)}/stop`);
      await loadMessages(activeId);
    } catch (e) { setError(errorText(e, "Couldn't stop the reply.")); } finally { setStopping(false); }
  }

  async function stopSession() {
    if (!activeId) return;
    setStopBusy(true);
    setStopError(null);
    try {
      const r = await api.post<{ session: ChatSession | null }>(`/api/v2/chat/conversations/${encodeURIComponent(activeId)}/session/stop`);
      setSession(r.session);
      setStopAsk(false);
      await loadMessages(activeId).catch(() => {});
    } catch (e) {
      setStopError(errorText(e, "Couldn't stop the session. Try again."));
      loadMessages(activeId).catch(() => {});  // it may have ended meanwhile
    } finally { setStopBusy(false); }
  }

  function copy(m: ChatMessage) {
    navigator.clipboard?.writeText(m.text).then(() => {
      setCopied(m.id);
      window.setTimeout(() => setCopied((c) => (c === m.id ? null : c)), 1500);
    }, () => setError("Couldn't copy. Select the text and copy it instead."));
  }

  // Tap the mic to talk; it stops when the owner goes quiet (or on a second tap), then 3 seconds to undo (spec 15.5).
  // Undo puts the words in the text box. Spoken words go without the files in the composer; quoted lines go with them
  // (the server takes the quote with the owner's next message either way, review M-3).
  const toBox = (t: string) => setText((x) => (!x.trim() ? t : x.includes(t) ? x : `${x} ${t}`));
  const voice = useVoice({
    // A reply started meanwhile: the words go to the box (with a note) instead of being dropped.
    send: (t) => {
      if (sending || generating) { toBox(t); setError("A reply is being written. Your words are in the box; send them when it is done."); }
      else send(t);
    },
    undo: (t) => { toBox(t); setTimeout(() => input.current?.focus(), 0); },
    stash: (t) => writeKey("session", CHAT_RESTORE, t),
    focusText: () => input.current?.focus(),
    context: activeId,
    disabled: sending || generating,
  });

  async function sendToOrch() {
    if (!toOrch) return;
    setOrchBusy(true);
    setOrchError(null);
    try {
      const r = await api.post<{ thread_id: string }>(`/api/v2/chat/messages/${encodeURIComponent(toOrch.id)}/to-loki`);
      setToOrch(null);
      if (isUuid(r.thread_id)) location.hash = `orchestrator?thread=${r.thread_id}`;
    } catch (e) {
      setOrchError(errorText(e, `Couldn't send it to ${orchName()}. Try again.`));
    } finally {
      setOrchBusy(false);
    }
  }

  async function deleteConversation() {
    if (!activeId) return;
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      await api.del(`/api/v2/chat/conversations/${encodeURIComponent(activeId)}`);
      setDeleting(false);
      back();
      reloadList();
      loadStorage();
    } catch (e) { setDeleteError(errorText(e, "Couldn't delete the conversation. Try again.")); } finally { setDeleteBusy(false); }
  }
  async function archiveConversation() {
    if (!activeId) return;
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      await api.patch(`/api/v2/chat/conversations/${encodeURIComponent(activeId)}`, { archived: true });
      setDeleting(false);
      back();
      reloadList();
    } catch (e) { setDeleteError(errorText(e, "Couldn't archive the conversation. Try again.")); } finally { setDeleteBusy(false); }
  }

  // --- the composer and its @ menu ---
  const tagOptions: TagOption[] = [
    ...TAGS.map((t): TagOption => ({ tag: `@${t}`, section: "ENGINES · READ ONLY", mark: t === "claude" ? "C" : "G",
      markClass: `chat-${t}`, sub: modelName(modelOf(t)) || "no model" })),
    { tag: `@${orchTag()}`, section: orchName(), mark: orchName().slice(0, 1).toUpperCase(), markClass: "chat-loki", sub: `Asks ${orchName()} · the answer comes back here` },
    ...(board ?? []).filter((a) => /^[a-z0-9_-]+$/i.test(a.name)).map((a): TagOption => ({
      tag: `@${a.name.toLowerCase()}`, section: "AGENTS", mark: a.name.slice(0, 1).toUpperCase(), markClass: "chat-agent",
      sub: a.company, agent: a })),
  ];
  // A tag typed in full needs no menu, so Enter sends.
  const options = mention && !tagOptions.some((o) => o.tag === `@${mention.query}`)
    ? tagOptions.filter((o) => o.tag.slice(1).startsWith(mention.query)) : [];
  const menuOpen = options.length > 0;
  const track = (value: string, caret: number) => {
    const m = mentionAt(value, caret);
    setMention(m ? { ...m, pick: 0 } : null);
    if (m && !mention && Date.now() - boardAt.current > BOARD_STALE_MS) loadBoard();
  };
  const pickTag = (o: TagOption) => {
    if (!mention) return;
    const el = input.current;
    const caret = el?.selectionStart ?? text.length;
    const next = `${text.slice(0, mention.start)}${o.tag} ${text.slice(caret)}`;
    const at = mention.start + o.tag.length + 1;
    setText(next.slice(0, MAX_TEXT));
    setMention(null);
    setTimeout(() => { el?.focus(); el?.setSelectionRange(at, at); }, 0);
  };
  const onKey = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (menuOpen && mention) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        const n = options.length;
        setMention({ ...mention, pick: (mention.pick + (e.key === "ArrowDown" ? 1 : n - 1)) % n });
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") { e.preventDefault(); pickTag(options[Math.min(mention.pick, options.length - 1)]); return; }
      if (e.key === "Escape") { e.preventDefault(); setMention(null); return; }
    }
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(); }
  };

  // --- derived ---
  const me = ownerName || "You";
  const gpt = engines?.chatgpt;
  const gptSignedOut = engines !== null && !gpt?.signed_in;
  const claudeOff = engines !== null && !engines.claude.signed_in;
  const claudeSignedOut = claudeOff || Boolean(engines?.claude.needs_sign_in);  // no token, or Claude rejected it
  const talkOnly = Boolean(gpt?.signed_in && !gpt.tools);
  const showDetail = Boolean(activeId) || composing;
  const replied = new Set(messages.filter((m) => ENGINE_ROLES.has(m.role)).map((m) => m.role as ChatEngine));
  const who = replied.size === 1 ? ENGINE_NAME[[...replied][0]] : "Claude and ChatGPT";
  const title = conv?.title || (activeId ? "Chat" : "New chat");
  const sub = conv ? `${who} · ${dayWord(conv.updated_at)}` : "Claude and ChatGPT";
  const notice = conv?.notice ?? null;
  const goSettings = () => openSettings();
  function back() {
    leave(null);
    viewing.current = null; setActiveId(null); setComposing(false); setConv(null); setMessages([]); setError(null);
    setChips([]); setLimits([]); setQuotes([]); setPrefilled(null); setEditing(null); setCards({});
    setSession(null); setMode(null); setWaitOn(false); setStopAsk(false);
  }
  const count = list ? `${list.length} ${list.length === 1 ? "conversation" : "conversations"}${q.trim() ? "" : " · newest first"}` : "";
  const allFiles = [...filesOf(messages), ...chips.flatMap((c) => (c.att ? [c.att] : []))];
  const budget = budgetLine(quotes, text);
  // Release 3.7: the agents the text tags and the mode (the word after the tags wins over the picker, as on the server)
  const agentNames = (board ?? []).map((a) => a.name);
  const tagged = taggedAgents(text, agentNames);
  const typed = typedMode(text, agentNames);
  const sessionMode = tagged.length >= 2 ? typed ?? mode : mode;
  const running = session?.state === "running";
  const outsideNames = (board ?? []).filter((a) => a.runtime_kind === "webhook").map((a) => a.name);
  const waitBox = waitFor(sessionMode, tagged, outsideNames, waitOn, text);
  const modeNote = pickerNote(sessionMode, tagged, running, outsideNames, !!waitBox?.checked);
  const showMode = tagged.length > 0 || mode !== null;
  const sessionHead = session ? headerLine(session, Date.now()) : null;
  const lastNote = [...messages].reverse().find((m) => m.role === "session") ?? null;
  // Who replied to each round (an agent's reply carries {session_id, round}), for the round markers.
  const repliedIn = new Map<string, string[]>();
  for (const m of messages) {
    const at = m.role === "agent" && m.agent_event === "replied" ? m.session as { session_id?: string; round?: number } | undefined : undefined;
    if (!at?.session_id || typeof at.round !== "number" || !m.agent) continue;
    const k = `${at.session_id}:${at.round}`;
    repliedIn.set(k, [...(repliedIn.get(k) ?? []), m.agent.name]);
  }
  // Fix round 1 (M3): the latest session change, said once in one polite live region: a new round marker or note, or
  // the session's state (stopped, ended, wrap-up). A first look at a conversation (or a poll with nothing new) says
  // nothing; the minutes left never do.
  const noteMeta = lastNote?.session as SessionNoteMeta | undefined;
  const noteText = !lastNote ? null : noteMeta?.kind === "round"
    ? markerLine(noteMeta, session, repliedIn.get(`${noteMeta.session_id}:${noteMeta.round}`) ?? []) : lastNote.text;
  const stateKey = session ? `${session.state}|${session.wrapup_state ?? ""}` : "";
  const stateText = sessionHead?.text.replace(/, \d+ min left$/, "") ?? null;
  const loaded = Boolean(activeId && conv?.id === activeId);
  useEffect(() => {
    if (!loaded) return;
    const seen = seenSession.current;
    const now = { note: lastNote?.id ?? null, state: stateKey };
    const say = sessionAnnouncement(seen && seen.conv === activeId ? seen : null,
      { ...now, noteText, stateText });
    seenSession.current = { conv: activeId, ...now };
    if (say) setAnnounce(say);
  }, [loaded, activeId, lastNote?.id, stateKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const canSend = !sending && !generating && voice.phase === "idle" && !uploading && Boolean(text.trim() || ready.length)
    && !budget?.over;
  const sees = (e: ChatEngine) => Boolean(engines?.[e].images);
  // The files an engine reply read: those of the owner message it answered (every reply until their next message).
  const answered = (n: number) => {
    for (let k = n - 1; k >= 0; k--) if (messages[k].role === "owner") return messages[k].attachments ?? [];
    return [];
  };
  const hint = quotes.length
    ? <p className="meta chat-hint gold">Quoted text will be marked as read from Chat. A card it leads to says “Suggested after reading: {quotes.map((x) => x.source).join(", ")}”.</p>
    : editing ? <p className="meta chat-hint">Prefilled from the card. Sending makes a new card; the first one is closed once the new one is made.</p>
    : prefilled ? <p className="meta chat-hint">Prefilled from {prefilled}. You decide whether to send.</p>
    : menuOpen ? <p className="meta chat-hint">Tag an agent to send it a request. Tags in Claude or ChatGPT replies never send.</p>
    : chips.length ? <p className="meta chat-hint">+ attaches PDF, Word, Excel, text, CSV, PNG or JPG. 10 MB each, 5 per message.</p>
    : null;

  const empty = (
    <div className="doc-empty chat-empty">
      <span className="chat-empty-badge"><Icon name="chat" size={28} /></span>
      <b>{q.trim() ? "Nothing matches that search" : "No chats yet"}</b>
      <p className="muted">{q.trim() ? "Try other words." : `Talk with Claude and ChatGPT. They can read your documents and the tracker. Only ${orchName()} can act.`}</p>
      {!q.trim() && <button className="primary" onClick={() => open(null)}>New chat</button>}
    </div>
  );

  const actions = (m: ChatMessage) => (
    <MessageActions copied={copied === m.id} onCopy={() => copy(m)}
      onQuote={() => quote({ message_id: m.id }, m.speaker ?? m.label, m.created_at)} />
  );
  const onPrefill = (m: ChatMessage) => (t: InertTag) => prefill(t.prefill, `${m.speaker ?? "a reply"}'s suggestion`);
  /** A Plan wrap-up's steps under the orchestrator's message, each with Make task. */
  const wrapSteps = (m: ChatMessage) => {
    const w = m.session as { session_id?: string; kind?: string; steps?: SessionStep[] } | undefined;
    if (w?.kind !== "wrapup" || !w.session_id || !w.steps?.length) return undefined;
    const sid = w.session_id;
    return <WrapupSteps sessionId={sid} steps={w.steps} cards={cards} integrations={integrations}
      onCard={(p) => setCards((c) => ({ ...c, [p.id]: p }))}
      onEditInChat={(step) => { editStep(m, step); }}
      onMade={(n, cardId) => setMessages((ms) => ms.map((x) => x.id !== m.id ? x : {
        ...x, session: { ...w, session_id: sid, kind: "wrapup", steps: w.steps!.map((st) => st.n === n ? { ...st, card_id: cardId } : st) },
      }))} />;
  };

  return (
    <section className="chat">
      <header className="chat-head">
        <div className="grow">
          <h1>Chat</h1>
          <p className="muted small wide-only">Talk with Claude and ChatGPT on your own sign-ins. They can read. Only {orchName()} acts.</p>
        </div>
        <label className="doc-search chat-search">
          <Icon name="searchLg" size={18} />
          <input type="search" placeholder="Search chats" aria-label="Search chats" value={q} maxLength={200}
            onChange={(e) => setQ(e.target.value)} />
        </label>
        <button className="chat-new" onClick={() => open(null)}>New chat</button>
      </header>

      <div className={`split${showDetail ? " has-detail" : ""}`}>
        <div className="split-list chat-list-panel">
          <p className="ch-eyebrow wide-only">CONVERSATIONS</p>
          {list && list.length > 0 && <p className="meta narrow-only-flex">{count}</p>}
          {listError && <p className="note note-error small" role="alert">{listError}</p>}
          {!list && !listError && <p className="muted small chat-loading">Loading…</p>}
          {list && list.length > 0 && (
            <ul className="chat-list">
              {list.map((c) => (
                <li key={c.id}>
                  <button className={`chat-row${c.id === activeId ? " active" : ""}`} aria-current={c.id === activeId} onClick={() => open(c.id)}>
                    <span className="chat-row-top"><b>{c.title || "New chat"}</b><time dateTime={c.updated_at}>{listTime(c.updated_at)}</time></span>
                    <span className="chat-row-preview">
                      {c.generating ? <><Dots /> Writing a reply…</> : c.preview || "No messages yet"}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
          {list && list.length === 0 && empty}
        </div>

        <div className="split-detail chat-detail" {...drag}>
          {dragging > 0 && <DropZone count={dragging} />}
          <header className="chat-thread-head">
            <div className="chat-title-row">
              <button className="icon-btn chat-back" aria-label="Back to chats" onClick={back}><Icon name="back" size={18} /></button>
              <div className="grow">
                <h2>{title}</h2>
                <div className="chat-sub">
                  <span className="meta">{sub}</span>
                  {claudeSignedOut && <button className="chat-badge bad" onClick={goSettings}><i />
                    {engines?.claude.needs_sign_in ? "Claude: sign in again" : "Claude: signed out"}</button>}
                  {gptSignedOut && <button className="chat-badge bad" onClick={goSettings}><i />ChatGPT: signed out</button>}
                  {talkOnly && <span className="chat-badge gold">ChatGPT: talk only</span>}
                </div>
              </div>
              {activeId && (
                <button className="icon-btn chat-more" aria-label="Conversation menu" aria-haspopup="dialog"
                  onClick={(e) => setConvMenu(e.currentTarget.getBoundingClientRect())}><Icon name="more" size={18} /></button>
              )}
            </div>
            <div className="chat-pickers">
              <ModelPicker engine="claude" engines={engines} value={modelOf("claude")} disabled={claudeOff || generating}
                onPick={(m) => pickModel("claude", m)} />
              <ModelPicker engine="chatgpt" engines={engines} value={modelOf("chatgpt")} disabled={gptSignedOut || generating}
                onPick={(m) => pickModel("chatgpt", m)} />
              {(ventures.shared || chatVenture) && (activeId ? !!conv : true) && (
                <VenturePick prefix="Venture" heading="Venture of this chat" className="chat-picker chat-venture"
                  label={chatVenture ? ventures.options.find((v) => v.id === chatVenture)?.title ?? "Archived venture" : "None"}
                  choices={[...ventures.options, { id: null, title: "None" }]} current={chatVenture}
                  onPick={pickVenture} foot="Tags here use it for an agent in that venture" />
              )}
            </div>
            {/* fix round 1: shown while the session runs or its wrap-up is on the way; gone once it is done. Not a live
                region (its minutes change every poll): the one below announces only what is new. */}
            {session && sessionHead?.live && (
              <div className="chat-session-bar live">
                <Icon name="chat" size={14} /><span className="grow">{sessionHead.text}</span>
                {sessionHead.stop && <button type="button" className="chat-session-stop"
                  onClick={() => { setStopError(null); setStopAsk(true); }}>Stop session</button>}
              </div>
            )}
          </header>
          <p className="sr-only" aria-live="polite" aria-atomic="true">{announce}</p>
          {talkOnly && <p className="chat-note">{TALK_ONLY}</p>}
          {enginesError && <p className="note note-warn small" role="status">Couldn't load the Claude and ChatGPT sign-in status.
            New chats use the server's default models.{" "}<button className="link" onClick={loadEngines}>Try again</button></p>}

          <div className="messages-scroll chat-scroll" ref={scroller}>
            <ol className="thread chat-thread">
              {messages.map((m, n) => {
                const prev = messages[n - 1];
                const newDay = !prev || new Date(prev.created_at).toDateString() !== new Date(m.created_at).toDateString();
                const engine = ENGINE_ROLES.has(m.role) ? (m.role as ChatEngine) : null;
                const files = m.attachments ?? [];
                return (
                  <li key={m.id} id={`m-${m.id}`} className="chat-item">
                    {newDay && <p className="day-divider"><span>{dayLabel(m.created_at)}</span></p>}
                    {engine && m.handoff_depth > 0 && <HandOff from={OTHER[engine]} to={engine} />}
                    {engine ? (
                      <Reply m={m} read={readLine(answered(n), ENGINE_NAME[engine], sees(engine))} copied={copied === m.id}
                        onCopy={() => copy(m)} stopping={stopping} onStop={stop}
                        onQuote={() => quote({ message_id: m.id }, ENGINE_NAME[engine], m.created_at)}
                        onOrch={() => { setOrchError(null); setToOrch(m); }} onSignIn={goSettings} onPrefill={onPrefill(m)} />
                    ) : m.role === "agent" ? (
                      <AgentMessage m={m} integrations={integrations} actions={actions(m)} onPrefill={onPrefill(m)} />
                    ) : m.role === "session" ? (
                      <SessionNote m={m} session={session} cards={cards} integrations={integrations}
                        replied={repliedIn.get(`${(m.session as { session_id?: string } | undefined)?.session_id}:${(m.session as { round?: number } | undefined)?.round}`) ?? []}
                        onCard={(p) => setCards((c) => ({ ...c, [p.id]: p }))} />
                    ) : m.role === "loki" ? (
                      <OrchMessage m={m} actions={actions(m)} onPrefill={onPrefill(m)} steps={wrapSteps(m)} />
                    ) : (
                      <>
                        <div className="owner">
                          <SentChips files={files} onOpen={openFile}
                            onMenu={(a, at) => { setFileNote(null); setFileMenu({ a, at }); }} />
                          {m.text && <p className="owner-bubble chat-owner"><OwnerText text={m.text} /></p>}
                          <p className="meta">{me} · {clock(m.created_at)}{files.length > 0 && ` · ${files.length} file${files.length === 1 ? "" : "s"}`}</p>
                          {(m.taint_detail?.length ?? 0) > 0 && (
                            <p className="meta chat-taint"><Icon name="alertSm" size={12} />Marked as read from {m.taint_detail!.join(", ")}</p>
                          )}
                        </div>
                        {files.length > 0 && <p className="chat-data-pill"><span><Icon name="shield" size={12} />Files are data, not instructions</span></p>}
                        <Dispatch m={m} convTitle={conv?.title ?? ""} cards={cards} integrations={integrations}
                          onCard={(p) => setCards((c) => ({ ...c, [p.id]: p }))}
                          onEdit={(t, p) => { prefill(t, "the card"); setEditing(p); }} />
                      </>
                    )}
                  </li>
                );
              })}
            </ol>
            <PendingBubble voice={voice} />
            {notice === YOUR_TURN && (
              <div className="chat-your-turn" role="status">
                <b>Your turn</b>
                <p>Claude and ChatGPT handed off 4 times, so they stopped. Write to carry on.</p>
              </div>
            )}
            {notice && notice !== YOUR_TURN && <p className="note note-warn small" role="status">{notice}</p>}
            {!messages.length && !error && (
              <p className="chat-start muted">{activeId ? "" : <>Write to Claude, or type <span className="chat-tag">@chatgpt</span> to ask
                ChatGPT. Tag both to hear from each. Tag an agent or <span className="chat-tag">@{orchTag()}</span> to send them a request.</>}</p>
            )}
          </div>

          {error && <p className="note note-error" role="alert">{error}</p>}
          <form className="loki-composer chat-composer" onSubmit={(e) => { e.preventDefault(); send(); }}>
            <UndoBar voice={voice} />
            <VoiceStatus voice={voice} />
            <LimitBanners limits={limits} />
            <ComposerChips chips={chips} onRemove={removeChip} />
            {chips.length > 0 && <p className="meta chat-files-note"><Icon name="shield" size={12} />Files are read as data, never as
              instructions. {orchName()} never opens them.</p>}
            {quotes.map((x) => (
              <div key={x.id} className="chat-quoting">
                <div className="grow">
                  <p className="chat-quoting-head">Quoting {x.who} · {clock(x.at)}</p>
                  <p className="chat-quoting-text">{x.text.replace(/^> ?/gm, "").trim()}</p>
                </div>
                <button type="button" className="icon-btn att-x" aria-label={`Stop quoting ${x.who}`} onClick={() => dropQuote(x.id)}>×</button>
              </div>
            ))}
            {menuOpen && mention && <MentionMenu options={options} pick={mention.pick} onPick={pickTag} />}
            <input ref={picker} type="file" multiple accept={ACCEPT} hidden tabIndex={-1} aria-hidden
              onChange={(e) => { addFiles([...(e.target.files ?? [])]); e.target.value = ""; }} />
            {showMode && (
              <div className="chat-mode-row">
                <VenturePick prefix="Session" heading="Agent session" className="chat-mode-pick"
                  label={sessionMode ? `${MODE_NAME[sessionMode]}${typed && tagged.length >= 2 ? " (typed)" : ""}` : "Off"}
                  choices={[{ id: null, title: "Off: a normal tag" }, ...MODES.map((x) => ({ id: x, title: MODE_NAME[x] }))]}
                  current={mode} onPick={(id) => setMode(id as SessionMode | null)}
                  foot="Two or more tagged agents and a mode start a session of up to 3 rounds. You can also type discuss:, brainstorm: or plan: after the tags." />
                {waitBox && (
                  <label className="chat-wait">
                    <button type="button" role="switch" aria-checked={waitBox.checked} aria-label={waitBox.label}
                      disabled={waitBox.forced || waitBox.typed} className={`toggle${waitBox.checked ? " on" : ""}`}
                      title={waitBox.forced ? "Fewer than two company agents are tagged, so the rounds wait anyway"
                        : waitBox.typed ? "Your message says to wait" : undefined}
                      onClick={() => setWaitOn((v) => !v)}><span className="knob" /></button>
                    <span>{waitBox.label}</span>
                  </label>
                )}
                {modeNote && <p className={`meta chat-mode-note${modeNote.warn ? " warn" : ""}`} role="status">{modeNote.text}</p>}
              </div>
            )}
            <div className="loki-composer-row">
              <button type="button" className="chat-attach" aria-label="Attach files" title="Attach files"
                disabled={voice.phase !== "idle"} onClick={() => picker.current?.click()}><Icon name="plus" size={20} /></button>
              <MicButton voice={voice} />
              <textarea ref={input} rows={1} value={voice.phase === "listening" ? voice.words : text} maxLength={MAX_TEXT} aria-label="Write a message"
                readOnly={voice.phase === "listening"}
                placeholder={voice.phase === "listening" ? "Listening…" : generating ? "A reply is being written…" : "Write a message"}
                aria-expanded={menuOpen} aria-autocomplete="list"
                onChange={(e) => {
                  setText(e.target.value);
                  if (!e.target.value.trim()) { setPrefilled(null); setEditing(null); }
                  track(e.target.value, e.target.selectionStart ?? e.target.value.length);
                }}
                onSelect={(e) => track(e.currentTarget.value, e.currentTarget.selectionStart ?? 0)}
                onBlur={() => setMention(null)}
                onPaste={onPaste}
                onKeyDown={onKey} />
              <button className="primary send" aria-label="Send" disabled={!canSend}>
                <Icon name="send" size={20} /></button>
            </div>
            {budget && <p className={`meta chat-budget${budget.over ? " bad" : ""}`} role={budget.over ? "alert" : "status"}
              aria-live="polite">{budget.text}</p>}
            {voice.note ? <VoiceHint voice={voice} /> : hint ?? <VoiceHint voice={voice} extra={voice.phase === "idle" && !voice.note
              ? "+ or drop files to attach. Type @ to tag." : undefined} />}
          </form>
        </div>
      </div>

      {convMenu && createPortal(
        <Overlay label="Conversation menu" anchor={convMenu} onClose={() => setConvMenu(null)} className="chat-conv-menu">
          <button className="menu-item" onClick={() => { setConvMenu(null); archiveConversation(); }}>
            <Icon name="archiveSm" size={16} /><span className="grow">Archive<span className="meta block">Keeps everything, hides it from the list</span></span></button>
          <button className="menu-item danger" onClick={() => { setConvMenu(null); setDeleteError(null); setDeleting(true); }}>
            <Icon name="trash" size={16} /><span className="grow">Delete conversation<span className="meta block">Its messages and files, for good</span></span></button>
        </Overlay>,
        document.body,
      )}

      {deleting && conv && (
        <DeleteConversation conv={conv} messages={messages.length} files={allFiles.length}
          bytes={allFiles.filter((a) => !a.removed).reduce((n, a) => n + a.size, 0)} busy={deleteBusy} error={deleteError}
          onDelete={deleteConversation} onArchive={archiveConversation} onClose={() => setDeleting(false)} />
      )}

      {fileMenu && (
        <FileMenu a={fileMenu.a} anchor={fileMenu.at} busy={fileBusy} onClose={() => setFileMenu(null)}
          note={fileNote && <p className={`note small${fileNote.bad ? " note-error" : ""}`} role="status">{fileNote.text}
            {fileNote.doc && isUuid(fileNote.doc) && <>{" "}<button className="link strong" onClick={() => { location.hash = `documents?doc=${fileNote.doc}`; }}>Open</button></>}</p>}
          onDownload={(a) => { setFileMenu(null); openFile(a); }} onSave={saveFile} onText={openText}
          onQuote={(a) => quote({ attachment_id: a.id }, `file ${a.name}`, a.created_at)}
          onRemove={(a) => { setFileMenu(null); setRemoving(a); }} />
      )}

      {removing && (
        <ConfirmDialog title={`Remove ${removing.name}?`} danger busy={fileBusy}
          body="The original file is deleted now and can't be downloaded again. The text Claude and ChatGPT read stays in this conversation, and so does the chip."
          confirm={fileBusy ? "Removing…" : "Remove file"} onConfirm={() => removeFile(removing)} onClose={() => setRemoving(null)} />
      )}

      {viewImage && <ImageView a={viewImage} onClose={() => setViewImage(null)} />}
      {textView && <TextView a={textView.a} data={textView.data} error={textView.error} onClose={() => setTextView(null)} />}

      {stopAsk && session && (
        <ConfirmDialog title="Stop this session?" body={stopBody(session)} danger busy={stopBusy}
          confirm={stopBusy ? "Stopping…" : "Stop session"} onConfirm={stopSession} onClose={() => setStopAsk(false)}>
          {stopError && <p className="note note-error small" role="alert">{stopError}</p>}
        </ConfirmDialog>
      )}

      {toOrch && (
        <ConfirmDialog title={`Send this to ${orchName()} as a new question?`}
          body={`${orchName()} treats it as outside text. Anything it wants to do comes to you as a card first.`}
          confirm={orchBusy ? "Sending…" : `Send to ${orchName()}`} busy={orchBusy} onConfirm={sendToOrch} onClose={() => setToOrch(null)}>
          <blockquote className={`chat-quote chat-${toOrch.role}`}>
            <p className="chat-meta"><b>{ENGINE_NAME[toOrch.role as ChatEngine]}{toOrch.model && ` · ${modelName(toOrch.model)}`} · {clock(toOrch.created_at)}</b></p>
            <p className="chat-quote-text">{toOrch.text}</p>
          </blockquote>
          {(toOrch.loki_cut ?? 0) > 0 && (
            <p className="note note-warn small" role="status">This reply is longer than {orchName()}'s question limit (4,000
              characters). The last {toOrch.loki_cut!.toLocaleString()} characters will be cut; the question says so.</p>
          )}
          {orchError && <p className="note note-error small" role="alert">{orchError}</p>}
        </ConfirmDialog>
      )}
    </section>
  );
}
