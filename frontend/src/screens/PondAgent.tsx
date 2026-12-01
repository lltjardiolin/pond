// An agent that lives in Pond (Release 3.9 Task 9): its page. Header (name, what it does, status, model), the Talk box
// first (the owner's message goes straight to the agent; its reply streams in with live steps, as the orchestrator's),
// then the tabs How it works · Skills · Tools · Files · Versions (PondAgentTabs). Pause/Resume and Archive/Restore
// agent. Every save of the owner's own is a new version: "Saved as version N" with Undo for 10 s. A member reads the
// header and the skill names only: no Talk, no tabs. The agent's words (answers, step summaries, file names) are plain
// text.
import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError, api, errorText, modelName, pondApi, type Integration, type PondAgent as Agent, type PondSaved,
  type PondTalkTurn, type SandboxStatus,
} from "../api";
import { ended, newRun, reconnectDelay, reduce, type LiveRun } from "../orchStream";
import { withStepUp } from "../passkey";
import { ConfirmDialog } from "../ConfirmDialog";
import { Icon } from "../icons";
import { savedText, skillNames, statusLabel, stepText, UNDO_SHOWN_MS, WORDS } from "../pondText";
import PondAgentTabs, { type DeliveriesState, type TabId } from "./PondAgentTabs";
import { TalkDeliveryLine } from "./Deliveries";
import { useDeliveries } from "../useDeliveries";

const POLL_MS = 3000;
const pause = (ms: number, signal: AbortSignal) => new Promise<boolean>((resolve) => {
  const t = window.setTimeout(() => resolve(!signal.aborted), ms);
  signal.addEventListener("abort", () => { window.clearTimeout(t); resolve(false); }, { once: true });
});

export function StatusChip({ status }: { status: Agent["status"] }) {
  const tone = status === "active" ? "pill-ok" : status === "paused" ? "pill-warn" : "pill-idle";
  return <span className={`pill ${tone}`}>{statusLabel(status)}</span>;
}

/** The Talk box: the newest conversation with the agent, a message box, the live run (steps and text), Stop. Release
 * 3.10: under an answer that handed a file over, one line with its state (TalkDeliveryLine). */
function Talk({ agent, deliveries }: { agent: Agent; deliveries: DeliveriesState }) {
  const reloadDeliveries = deliveries.reload;
  const id = agent.id;
  const [threadId, setThreadId] = useState<string | null>(null);
  const [turns, setTurns] = useState<PondTalkTurn[]>([]);
  const [asked, setAsked] = useState<string | null>(null);  // the question of the run on screen, until it is saved
  const [live, setLive] = useState<LiveRun | null>(null);
  const [box, setBox] = useState("");
  const [sending, setSending] = useState(false);
  const [note, setNote] = useState<{ text: string; error?: boolean } | null>(null);
  const follower = useRef<AbortController | null>(null);
  const viewing = useRef<string | null>(null);
  const usable = agent.status === "active";

  const loadThread = useCallback(async (tid: string) => {
    const t = await pondApi.thread(id, tid);
    if (viewing.current === tid) setTurns(t.turns);
    return t.turns;
  }, [id]);

  /** Follow a run's events until it ends, then show the saved turn. A dropped stream reconnects (1, 2, 4, 8, 16 s),
   * then the conversation is polled; 404 means the run is no longer live and its turn is saved. */
  const follow = useCallback(async (turnId: string, tid: string) => {
    follower.current?.abort();
    const ctrl = new AbortController();
    follower.current = ctrl;
    let run = newRun(turnId, tid);
    setLive(run);
    let failures = 0;
    const settle = async () => {
      for (;;) {
        try {
          const saved = (await loadThread(tid)).find((t) => t.id === turnId);
          if (!saved || saved.answer || saved.error) return;
        } catch { /* try again */ }
        if (!(await pause(POLL_MS, ctrl.signal))) return;
      }
    };
    try {
      for (;;) {
        let got = 0;
        const opened = Date.now();
        try {
          for await (const ev of api.stream(pondApi.eventsPath(id, turnId), { after: run.lastSeq, signal: ctrl.signal })) {
            got += 1;
            failures = 0;
            // The terminal event carries the saved turn in Pond's own shape: the conversation is read again instead.
            if (ev.type === "RUN_FINISHED" || ev.type === "RUN_ERROR") { await settle(); return; }
            const next = reduce(run, ev);
            if (next !== run) { run = next; setLive(run); }
            if (ended(run)) { await settle(); return; }
          }
          if (got > 0 || Date.now() - opened >= 1000) continue;  // the server's 30 s end: reconnect at once
          throw new Error("the stream ended at once");
        } catch (e) {
          if (ctrl.signal.aborted) return;
          if (e instanceof ApiError && e.status === 404) { await settle(); return; }
          if (e instanceof ApiError && e.status === 401) return;
          const wait = reconnectDelay(failures);
          failures += 1;
          if (wait === null) { await settle(); return; }
          if (!(await pause(wait, ctrl.signal))) return;
        }
      }
    } finally {
      if (follower.current === ctrl) {
        follower.current = null;
        setLive(null);
        setAsked(null);
        reloadDeliveries();  // a file it handed over in this answer shows under it
      }
    }
  }, [id, loadThread, reloadDeliveries]);

  /** The newest conversation, and its run if one is still going (it is then followed live). */
  const resume = useCallback(async (alive: () => boolean) => {
    const newest = (await pondApi.threads(id)).data[0];
    if (!alive() || !newest) return;
    viewing.current = newest.id;
    setThreadId(newest.id);
    const ts = await loadThread(newest.id);
    const last = ts[ts.length - 1];
    if (alive() && last && !last.answer && !last.error && !follower.current) void follow(last.id, newest.id);
  }, [id, loadThread, follow]);

  // Opening the page.
  useEffect(() => {
    let gone = false;
    resume(() => !gone).catch((e) => { if (!gone) setNote({ text: errorText(e, "Couldn't load the conversation."), error: true }); });
    return () => { gone = true; follower.current?.abort(); };
  }, [resume]);

  const send = async () => {
    const message = box.trim();
    if (!message || sending || live) return;
    setSending(true);
    setNote(null);
    try {
      const r = await pondApi.talk(id, message, threadId);
      viewing.current = r.thread_id;
      setThreadId(r.thread_id);
      setBox("");
      setAsked(message);
      void follow(r.turn_id, r.thread_id);
    } catch (e) {
      // 429: it is still answering; 409: paused or archived. Both are the server's plain words, not a failure.
      const calm = e instanceof ApiError && (e.status === 429 || e.status === 409);
      setNote({ text: errorText(e, "Couldn't send. Try again."), error: !calm });
      // Still answering (maybe started on another device): show that answer live, so the note is not a dead end.
      if (e instanceof ApiError && e.status === 429) resume(() => true).catch(() => { /* the note stays */ });
    } finally {
      setSending(false);
    }
  };
  const stop = async () => {
    if (!live) return;
    try { await pondApi.stop(id, live.turnId); } catch (e) { setNote({ text: errorText(e, "Couldn't stop it."), error: true }); }
  };
  const fresh = () => {
    if (live) return;
    viewing.current = null;
    setThreadId(null);
    setTurns([]);
    setNote(null);
  };

  const shownLive = live && !turns.some((t) => t.id === live.turnId && (t.answer || t.error));
  const liveQuestion = shownLive ? (asked ?? turns.find((t) => t.id === live.turnId)?.question ?? null) : null;
  const pastTurns = shownLive ? turns.filter((t) => t.id !== live.turnId) : turns;
  return (
    <section className="pond-talk" aria-label={WORDS.talkHead}>
      <div className="pond-talk-head">
        <h2>{WORDS.talkHead}</h2>
        {threadId && !live && agent.status !== "archived" && <button type="button" className="link" onClick={fresh}>{WORDS.newTalk}</button>}
      </div>
      <div className="pond-talk-turns">
        {pastTurns.length === 0 && !shownLive && <p className="small muted">{WORDS.emptyTalk}</p>}
        {pastTurns.map((t) => (
          <div key={t.id} className="pond-turn">
            <p className="msg msg-user msg-body">{t.question}</p>
            {t.steps.length > 0 && <div className="activity">
              {t.steps.map((s, n) => <p key={n} className="activity-line"><Icon name={s.ok ? "checkOk" : "alert"} size={14} />
                <span className="grow">{stepText(s)}</span></p>)}
            </div>}
            {t.answer ? <p className="msg msg-body">{t.answer}</p>
              : t.error ? <p className="small muted pond-turn-error">{t.error}</p>
              : <p className="small muted">{WORDS.working}</p>}
            {(deliveries.items ?? []).filter((d) => d.turn_id === t.id).map((d) =>
              <TalkDeliveryLine key={d.id} d={d} drive={deliveries.drive} onChanged={deliveries.reload} />)}
            {t.marked && <p className="small muted">{WORDS.talkMarked}</p>}
          </div>
        ))}
        {shownLive && live && (
          <div className="pond-turn">
            {liveQuestion && <p className="msg msg-user msg-body">{liveQuestion}</p>}
            <p className="muted loki-working"><span role="status" aria-live="polite">{agent.name} is working…</span></p>
            {(live.steps.length > 0 || live.running !== null) && <div className="activity live-steps">
              {live.steps.map((s, n) => <p key={n} className="activity-line"><Icon name={s.ok ? "checkOk" : "alert"} size={14} />
                <span className="grow">{stepText(s)}</span></p>)}
              {live.running !== null && <p className="activity-line live-running"><Icon name="search" size={14} />
                <span className="grow">{stepText({ tool: live.running, ok: true, summary: "" }, true)}</span></p>}
            </div>}
            {live.text && <div className="live-text"><p className="live-label">Writing…</p>
              <p className="answer-body msg-body" aria-live="off">{live.text}</p></div>}
          </div>
        )}
      </div>
      {note && <p className={`note small${note.error ? " note-error" : ""}`} role={note.error ? "alert" : "status"}>{note.text}</p>}
      {usable ? (
        <form className="pond-talk-box" onSubmit={(e) => { e.preventDefault(); void send(); }}>
          <textarea rows={2} value={box} maxLength={4000} placeholder={WORDS.talkPlaceholder} aria-label={`Message to ${agent.name}`}
            onChange={(e) => setBox(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); void send(); } }} />
          {live ? <button type="button" onClick={stop}>{WORDS.stop}</button>
            : <button type="submit" className="primary" disabled={!box.trim() || sending}>{sending ? "Sending…" : "Send"}</button>}
        </form>
      ) : <p className="note small" role="status">{agent.status === "archived" ? WORDS.archivedTalk : `${agent.name} is paused. Resume it to talk.`}</p>}
    </section>
  );
}

export default function PondAgent({ id, isOwner, integrations, onBack, onChanged, created = null, tab = null, focus = null, tabKey = 0 }: {
  id: string; isOwner: boolean; integrations: Integration[]; onBack: () => void;
  /** Release 3.10 Task 12: a notice's link opens the Files tab at the delivery it names. */
  tab?: TabId | null; focus?: string | null; tabKey?: number;
  /** Release 3.9 Task 10: the agent was just made ("Created Chaser as version 1."): said where the owner lands. */
  created?: string | null;
  /** After a status change (the board and the Archived list read it again). */
  onChanged: () => void;
}) {
  const [agent, setAgent] = useState<Agent | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [missing, setMissing] = useState(false);
  const [saved, setSaved] = useState<{ version: number; undoable: boolean } | null>(null);
  const [undone, setUndone] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [askArchive, setAskArchive] = useState(false);
  const [taken, setTaken] = useState<string[]>([]);
  const [sandbox, setSandbox] = useState<SandboxStatus | null>(null);
  const timer = useRef<number | null>(null);
  // Release 3.10 Task 12: what the agent handed over (owners only: a member's page never asks)
  const deliveries = useDeliveries(id, isOwner);

  useEffect(() => {
    let gone = false;
    setAgent(null); setMissing(false); setError(null);
    pondApi.get(id).then((r) => { if (!gone) setAgent(r.agent); }).catch((e) => {
      if (gone) return;
      if (e instanceof ApiError && e.status === 404) setMissing(true);
      else setError(errorText(e, "Couldn't load the agent."));
    });
    // Whether the sandbox is set up (the Tools and Files tabs say so).
    if (isOwner) pondApi.sandbox().then((s) => { if (!gone) setSandbox(s); }).catch(() => { if (!gone) setSandbox({ ready: false, words: "" }); });
    return () => { gone = true; };
  }, [id, isOwner]);
  // Names another agent already has, for the name field's hint (the server checks again on Save). Kept apart from the
  // load above: the integrations list is read again every 30 s, which must never reload the page or its Talk box.
  const outsideNames = integrations.filter((i) => i.runtime_kind !== "pond")
    .flatMap((i) => [i.display_name, ...i.profiles.map((p) => p.display_name)]).map((n) => n.toLowerCase()).sort().join("\n");
  useEffect(() => {
    if (!isOwner) return;
    let gone = false;
    pondApi.list().then((r) => {
      if (gone) return;
      const others = r.agents.filter((a) => a.id !== id && a.status !== "archived").map((a) => a.name.toLowerCase());
      setTaken([...new Set([...others, ...outsideNames.split("\n").filter(Boolean)])]);
    }).catch(() => { /* the server checks the name on Save */ });
    return () => { gone = true; };
  }, [id, isOwner, outsideNames]);
  useEffect(() => () => { if (timer.current) window.clearTimeout(timer.current); }, []);
  useEffect(() => {
    if (!created) return;
    setUndone(created);
    const t = window.setTimeout(() => setUndone((u) => (u === created ? null : u)), UNDO_SHOWN_MS);
    return () => window.clearTimeout(t);
  }, [created]);

  /** A save of the owner's own: the new agent, "Saved as version N", and Undo for 10 s when the server allows it. */
  const onSaved = useCallback((r: { agent: Agent; saved: PondSaved }) => {
    setAgent(r.agent);
    setUndone(null);
    if (timer.current) window.clearTimeout(timer.current);
    if (!r.saved.undo_until) { setSaved(null); return; }
    setSaved({ version: r.saved.version, undoable: true });
    timer.current = window.setTimeout(() => setSaved((s) => (s ? { ...s, undoable: false } : s)), UNDO_SHOWN_MS);
  }, []);

  /** The newest version after a save was refused as stale: shown as it is, with no "Saved" line or Undo. */
  const onLatest = useCallback((a: Agent) => {
    setAgent(a);
    setSaved(null);
    if (timer.current) window.clearTimeout(timer.current);
  }, []);

  const undo = async () => {
    if (!saved || !agent) return;
    setBusy(true);
    try {
      const r = await withStepUp(() => pondApi.undo(agent.id, saved.version));
      if (timer.current) window.clearTimeout(timer.current);
      setAgent(r.agent);
      setSaved(null);
      setUndone(`Undone. ${savedText(r.saved.version)}.`);
      timer.current = window.setTimeout(() => setUndone(null), UNDO_SHOWN_MS);
    } catch (e) {
      setError(errorText(e, "Couldn't undo."));
    } finally {
      setBusy(false);
    }
  };
  const setStatus = async (status: Agent["status"]) => {
    if (!agent) return;
    setBusy(true);
    setError(null);
    try {
      setAgent((await pondApi.setStatus(agent.id, status)).agent);
      setSaved(null);
      onChanged();
    } catch (e) {
      setError(errorText(e, "Couldn't change that. Try again."));
    } finally {
      setBusy(false);
      setAskArchive(false);
    }
  };

  const back = <button type="button" className="link pond-back" onClick={onBack}><Icon name="back" size={16} />Agents</button>;
  if (missing) return <section className="pond-page">{back}<p className="note">No such agent. It may have been archived.</p></section>;
  if (!agent) return <section className="pond-page">{back}{error ? <p className="note note-error" role="alert">{error}</p>
    : <p className="small muted">Loading…</p>}</section>;

  const archived = agent.status === "archived";
  const names = skillNames(agent);
  return (
    <section className="pond-page">
      {back}
      <header className="pond-head">
        <span className="avatar" aria-hidden>{agent.name.slice(0, 1)}</span>
        <div className="grow pond-head-text">
          <div className="pond-title">
            <h1 className="pond-name">{agent.name}</h1>
            <span className="pill pill-accent">Pond</span>
            <StatusChip status={agent.status} />
          </div>
          <p className="pond-desc">{agent.description}</p>
          <p className="small muted">{modelName(agent.model)}{isOwner ? ` · version ${agent.version}` : ""}</p>
        </div>
        {isOwner && <div className="pond-actions">
          {agent.status === "active" && <button type="button" disabled={busy} onClick={() => setStatus("paused")}>Pause</button>}
          {agent.status === "paused" && <button type="button" disabled={busy} onClick={() => setStatus("active")}>Resume</button>}
          {archived ? <button type="button" className="primary" disabled={busy} onClick={() => setStatus("active")}>Restore agent</button>
            : <button type="button" className="danger" disabled={busy} onClick={() => setAskArchive(true)}>Archive</button>}
        </div>}
      </header>
      {archived && <p className="note small">{WORDS.archivedBanner}</p>}
      {agent.status === "paused" && <p className="note small note-warn">{WORDS.pausedBanner}</p>}
      {error && <p className="note note-error small" role="alert">{error}</p>}
      {/* A toast above the bottom nav: whichever tab saved and wherever the page is scrolled, Undo stays in reach. */}
      <div role="status" aria-live="polite" className="pond-saved-slot">
        {saved && <p className="note pond-saved"><Icon name="checkOk" size={16} /><span className="grow">{savedText(saved.version)}</span>
          {saved.undoable && <button type="button" className="link strong" disabled={busy} onClick={undo}>Undo</button>}
          <button type="button" className="link" aria-label="Dismiss" onClick={() => setSaved(null)}><Icon name="x" size={14} /></button></p>}
        {undone && <p className="note pond-saved"><Icon name="checkOk" size={16} /><span className="grow">{undone}</span></p>}
      </div>

      {!isOwner ? (
        <div className="pond-member">
          <h2>Skills</h2>
          {names.length ? <ul className="pond-skill-names">{names.map((n, i) => <li key={`${n}${i}`}>{n}</li>)}</ul>
            : <p className="small muted">No skills attached.</p>}
          <p className="small muted">{WORDS.memberNote}</p>
        </div>
      ) : (
        <div className="pond-body">
          <Talk key={agent.id} agent={agent} deliveries={deliveries} />
          <PondAgentTabs agent={agent} taken={taken} sandbox={sandbox} onSaved={onSaved} onLatest={onLatest} deliveries={deliveries}
            initialTab={tab ?? "how"} focus={focus} tabKey={tabKey} />
        </div>
      )}
      {askArchive && <ConfirmDialog title={WORDS.archiveTitle} body={WORDS.archiveBody} confirm="Archive" danger busy={busy}
        onConfirm={() => setStatus("archived")} onClose={() => setAskArchive(false)} />}
    </section>
  );
}
