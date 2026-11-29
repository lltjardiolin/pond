// Release 3.9 Task 10: "New agent" in one box. The owner says what the agent should do and taps Draft it: that is an
// orchestrator run with a question the app writes around their words. While the orchestrator works its
// steps show live; a question from the orchestrator shows with the same box to answer; the orchestrator's card shows
// its preview right in the sheet with Create (the card's own approve, with its nonce; the passkey when it turns on Read
// email or Calendar), Change something (the orchestrator redrafts in the same conversation; the old card is dismissed)
// and Edit myself (the agent editor, prefilled, unsaved until Save creates it; R13). Everything the orchestrator wrote
// is plain text.
import { useCallback, useEffect, useRef, useState } from "react";
import {
  api, ApiError, cardsApi, errorText, pondApi, type Integration, type PondAgent, type PondSkill, type Proposal,
  type SandboxStatus, type Turn,
} from "./api";
import { CITE } from "./citations";
import { ConfirmDialog } from "./ConfirmDialog";
import { Icon } from "./icons";
import { setLeaveGuard } from "./leaveGuard";
import { ended, newRun, reconnectDelay, reduce, type LiveRun } from "./orchStream";
import { withStepUp } from "./passkey";
import { AgentPreview, DraftedFrom } from "./PondCard";
import {
  agentsFullLine, agentWidening, DEFAULT_MODEL, draftQuestion, howProblem, orchStepText, NEW_WORDS, redraftQuestion, wideningLine, WORDS,
  type HowForm,
} from "./pondText";
import { Overlay } from "./screens/Channels";
import { GroupSwitches, HowFields } from "./screens/PondAgentTabs";
import { orchName } from "./orchestrator.ts";

const BOX_MAX = 3800;
const SKILLS_MAX = 20;  // skills attached to one agent (pond_agents.MAX_SKILLS_ATTACHED)  // the orchestrator's question is at most 4,000 characters, the app's words around the owner's included
const POLL_MS = 3000;
const pause = (ms: number, signal: AbortSignal) => new Promise<boolean>((resolve) => {
  const t = window.setTimeout(() => resolve(!signal.aborted), ms);
  signal.addEventListener("abort", () => { window.clearTimeout(t); resolve(false); }, { once: true });
});
const plain = (s: string) => s.split(CITE).filter((_, n) => n % 2 === 0).join("").replace(/ +([.,;:!?])/g, "$1").trim();
const isAgentCard = (c: Proposal) => c.kind === "pond_agent" && c.status === "proposed" && (c.payload as { op?: unknown } | undefined)?.op === "create";

type Outcome = { turn: Turn } | { error: string } | { left: true };

/** Follow an orchestrator run until it ends: its live events (reconnecting 1, 2, 4, 8, 16 s), else the saved turn read back
 * from the conversation (a run no longer live, or a stream that cannot be reached). */
async function followOrch(turnId: string, threadId: string, signal: AbortSignal, onRun: (r: LiveRun) => void): Promise<Outcome> {
  let run = newRun(turnId, threadId);
  onRun(run);
  const saved = async (): Promise<Outcome> => {
    for (;;) {
      try {
        const r = await api.get<{ turns: Turn[]; cards?: Proposal[] }>(`/api/v2/orchestrator/threads/${encodeURIComponent(threadId)}`);
        const t = r.turns.find((x) => x.id === turnId);
        if (t && (t.answer || t.error)) {
          if (t.error && !t.answer) return { error: t.error };
          return { turn: { ...t, cards: (r.cards ?? []).filter((c) => c.turn_id === turnId) } };
        }
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) return { left: true };
      }
      if (!(await pause(POLL_MS, signal))) return { left: true };
    }
  };
  let failures = 0;
  for (;;) {
    const opened = Date.now();
    let got = 0;
    try {
      for await (const ev of api.stream(`/api/v2/orchestrator/runs/${encodeURIComponent(turnId)}/events`, { after: run.lastSeq, signal })) {
        got += 1;
        failures = 0;
        const next = reduce(run, ev);
        if (next === run) continue;
        run = next;
        onRun(run);
        if (run.final) return { turn: run.final };
        if (ended(run)) return { error: run.error?.message ?? `${orchName()} could not answer.` };
      }
      if (got > 0 || Date.now() - opened >= 1000) continue;  // the server's 30 s end: reconnect at once
      throw new Error("the stream ended at once");
    } catch (e) {
      if (signal.aborted) return { left: true };
      if (e instanceof ApiError && e.status === 404) return saved();
      if (e instanceof ApiError && e.status === 401) return { left: true };
      const wait = reconnectDelay(failures);
      failures += 1;
      if (wait === null) return saved();
      if (!(await pause(wait, signal))) return { left: true };
    }
  }
}

type Phase = { kind: "ask" } | { kind: "working" } | { kind: "asked"; text: string } | { kind: "card"; card: Proposal };

/** The sheet. `onCreated`: Create went through (the agent's id and name); `onEditMyself`: open the editor on the
 * card's draft. Closing keeps the orchestrator's run and its card (in Decisions). */
export default function NewAgentSheet({ onClose, onCreated, onEditMyself }: {
  onClose: () => void; onCreated: (id: string, name: string) => void; onEditMyself: (card: Proposal) => void;
}) {
  const [phase, setPhase] = useState<Phase>({ kind: "ask" });
  const [box, setBox] = useState("");
  const [threadId, setThreadId] = useState<string | null>(null);
  const [said, setSaid] = useState<string | null>(null);  // the owner's last words to the orchestrator, shown while it works
  const [live, setLive] = useState<LiveRun | null>(null);
  const [changing, setChanging] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [askDiscard, setAskDiscard] = useState(false);
  // the orchestrator's words when a redraft came back without a new card (a question, or a refusal): shown above the
  // draft
  const [orchSaid, setOrchSaid] = useState<string | null>(null);
  // Pond's agent limit: at the limit no orchestrator run is started (the server would refuse the draft anyway)
  const [limit, setLimit] = useState<{ used: number; max: number } | null>(null);
  const follower = useRef<AbortController | null>(null);
  const boxRef = useRef("");
  boxRef.current = box;
  const field = useRef<HTMLTextAreaElement>(null);

  // Words typed and not yet sent to the orchestrator: Back, the nav, a link or a reload ask first (App's leaving
  // dialog).
  useEffect(() => {
    setLeaveGuard(() => boxRef.current.trim() !== "", { title: NEW_WORDS.discardTyped, body: NEW_WORDS.discardTypedBody });
    return () => { setLeaveGuard(null); follower.current?.abort(); };
  }, []);
  useEffect(() => { if (phase.kind !== "working") field.current?.focus(); }, [phase.kind, changing]);
  useEffect(() => {
    let gone = false;
    pondApi.list().then((r) => { if (!gone) setLimit(r.limit); }).catch(() => { /* the orchestrator and the server check it too */ });
    return () => { gone = true; };
  }, []);
  const full = limit !== null && limit.used >= limit.max;

  /** Ask the orchestrator in this sheet's conversation. `composed`: the app wrote the words around the owner's (Draft it, Change
   * something); their own answer to the orchestrator's question is their words. On a refusal their words go back into
   * the box and the sheet shows what it showed before. `replaces`: the card a redraft replaces, dismissed only once a
   * new draft card came back; a redraft that fails, or that the orchestrator answers with words only (a question, a
   * refusal), keeps it on screen with the orchestrator's words above it, to reply or to Create after all. */
  const ask = useCallback(async (question: string, typed: string, composed: boolean, back: Phase, replaces: Proposal | null = null) => {
    const undo = (why: string) => { setBox(typed); setPhase(back); setChanging(replaces !== null); setError(why); };
    setError(null);
    setOrchSaid(null);
    setBusy(true);
    setSaid(typed);
    setBox("");
    setChanging(false);
    let start: { turn_id: string; thread_id: string };
    try {
      start = await api.post<{ turn_id: string; thread_id: string }>("/api/v2/orchestrator/runs", {
        question, thread_id: threadId ?? undefined, composed: composed ? "app" : undefined });
    } catch (e) {
      undo(errorText(e, `Couldn't reach ${orchName()}. Try again.`));
      setBusy(false);
      return;
    }
    setThreadId(start.thread_id);
    setPhase({ kind: "working" });
    setBusy(false);
    follower.current?.abort();
    const ctrl = new AbortController();
    follower.current = ctrl;
    const out = await followOrch(start.turn_id, start.thread_id, ctrl.signal, setLive);
    if ("left" in out) return;  // the sheet closed: the orchestrator goes on, its card lands in Decisions
    follower.current = null;
    setLive(null);
    if ("error" in out) { undo(out.error); return; }
    const card = [...(out.turn.cards ?? [])].reverse().find(isAgentCard);
    if (card) {
      // The old draft is replaced: its card is closed (a card already gone is no reason to stop).
      if (replaces?.nonce) cardsApi.dismiss(replaces.id, replaces.nonce).catch(() => { /* it expires on its own */ });
      setPhase({ kind: "card", card });
    } else if (replaces) {
      setPhase(back);
      setChanging(true);
      setOrchSaid(plain(out.turn.answer ?? "") || NEW_WORDS.redraftNoCard);
    } else if (plain(out.turn.answer ?? "")) setPhase({ kind: "asked", text: plain(out.turn.answer) });
    else { setPhase({ kind: "ask" }); setError(NEW_WORDS.noCard); }
  }, [threadId]);

  const submit = () => {
    const words = box.trim();
    if (!words || busy) return;
    if (phase.kind === "card" && changing) {
      // the orchestrator answered the redraft with words: the owner's reply is their own; else the app asks for the
      // change
      if (orchSaid) void ask(words, words, false, phase, phase.card);
      else void ask(redraftQuestion(words), words, true, phase, phase.card);
    } else if (phase.kind === "ask" && !threadId && full && limit) {
      setError(agentsFullLine(limit.max));
    } else if (phase.kind === "asked") {
      void ask(words, words, false, phase);
    } else {
      void ask(draftQuestion(words), words, true, { kind: "ask" });
    }
  };

  const create = async (card: Proposal) => {
    if (!card.nonce) return;
    setBusy(true);
    setError(null);
    try {
      const r = await withStepUp(() => cardsApi.approve(card.id, card.nonce!));
      const id = typeof r.agent_id === "string" ? r.agent_id : null;
      const name = String((card.payload as { name?: unknown } | undefined)?.name ?? "");
      setLeaveGuard(null);
      if (id) onCreated(id, name); else onClose();
    } catch (e) {
      setError(e instanceof ApiError ? errorText(e, "Couldn't create it. Nothing was made.") : NEW_WORDS.passkeyNotDone);
    } finally {
      setBusy(false);
    }
  };

  const close = () => {
    if (box.trim()) { setAskDiscard(true); return; }
    onClose();
  };

  const card = phase.kind === "card" ? phase.card : null;
  const boxOpen = phase.kind === "ask" || phase.kind === "asked" || (card !== null && changing);
  const replying = phase.kind === "asked" || (changing && orchSaid !== null);
  const label = replying ? NEW_WORDS.replyLabel : changing ? NEW_WORDS.changeHead : NEW_WORDS.ask;
  const send = replying ? "Send" : changing ? "Draft it again" : NEW_WORDS.draftIt;
  return (
    <Overlay label={NEW_WORDS.sheetTitle} onClose={close} className="pond-new" initialFocus="textarea">
      <div className="pond-new-head">
        <h2 className="grow">{NEW_WORDS.sheetTitle}</h2>
        <button type="button" className="icon-btn" aria-label="Close" onClick={close}><Icon name="x" size={16} /></button>
      </div>

      {phase.kind === "working" && <div className="pond-new-live">
        {said && <p className="msg msg-user msg-body">{said}</p>}
        <p className="muted loki-working"><span role="status" aria-live="polite">{NEW_WORDS.drafting}</span></p>
        {live && (live.steps.length > 0 || live.running !== null) && <div className="activity live-steps">
          {live.steps.map((s, n) => <p key={n} className="activity-line"><Icon name={s.ok ? "checkOk" : "alert"} size={14} />
            <span className="grow">{orchStepText(s)}</span></p>)}
          {live.running !== null && <p className="activity-line live-running"><Icon name="search" size={14} />
            <span className="grow">{orchStepText({ tool: live.running, ok: true, summary: "" }, true)}</span></p>}
        </div>}
        {live?.text && <div className="live-text"><p className="live-label">Writing…</p>
          <p className="answer-body msg-body" aria-live="off">{plain(live.text)}</p></div>}
        <p className="small muted">{NEW_WORDS.closeRunning}</p>
      </div>}

      {phase.kind === "asked" && <div className="pond-new-asked">
        {said && <p className="msg msg-user msg-body">{said}</p>}
        <p className="eyebrow">{NEW_WORDS.answerHead}</p>
        <p className="msg msg-body">{phase.text}</p>
      </div>}

      {card && orchSaid && <div className="pond-new-said">
        {said && <p className="msg msg-user msg-body">{said}</p>}
        <p className="eyebrow">{NEW_WORDS.answerHead}</p>
        <p className="msg msg-body">{orchSaid}</p>
      </div>}

      {card && <div className="pond-new-card">
        <p className="eyebrow card-eyebrow">Draft · {String((card.payload as { name?: unknown } | undefined)?.name ?? "")}</p>
        <AgentPreview p={card} approveWord="Create" />
        {!changing && <div className="card-actions pond-new-actions">
          <button type="button" className="primary big" disabled={busy || !card.nonce} onClick={() => void create(card)}>{busy ? "Creating…" : "Create"}</button>
          <button type="button" className="big no" disabled={busy} onClick={() => { setChanging(true); setError(null); }}>Change something</button>
          <button type="button" className="big no" disabled={busy} onClick={() => { setLeaveGuard(null); onEditMyself(card); }}>Edit myself</button>
        </div>}
        {!changing && error && <p className="note note-error small" role="alert">{error}</p>}
        {!changing && <p className="small muted">{NEW_WORDS.closeKeeps}</p>}
      </div>}

      {boxOpen && <form className="pond-new-box" onSubmit={(e) => { e.preventDefault(); submit(); }}>
        <label htmlFor="pond-new-text"><b>{label}</b></label>
        {phase.kind === "ask" && !threadId && <p className="small muted">{NEW_WORDS.askHint}</p>}
        {phase.kind === "ask" && !threadId && full && limit && <p className="note note-warn small" role={error ? "alert" : "status"}>{agentsFullLine(limit.max)}</p>}
        <textarea id="pond-new-text" ref={field} rows={4} value={box} maxLength={BOX_MAX}
          placeholder={replying ? NEW_WORDS.answerPlaceholder : changing ? NEW_WORDS.changePlaceholder : NEW_WORDS.askPlaceholder}
          onChange={(e) => setBox(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); submit(); } }} />
        <div className="row">
          <button type="submit" className="primary" disabled={!box.trim() || busy}>{busy ? "Sending…" : send}</button>
          {changing && <button type="button" disabled={busy} onClick={() => { setChanging(false); setBox(""); setOrchSaid(null); }}>Cancel</button>}
        </div>
      </form>}

      {error && !(card && !changing) && !(full && limit && error === agentsFullLine(limit.max) && phase.kind === "ask" && !threadId)
        && <p className="note note-error small" role="alert">{error}</p>}
      {askDiscard && <div className="note note-warn small pond-new-discard" role="alertdialog" aria-label={NEW_WORDS.discardTyped}>
        <p><b>{NEW_WORDS.discardTyped}</b> {NEW_WORDS.discardTypedBody}</p>
        <div className="row">
          <button type="button" className="danger" onClick={() => { setLeaveGuard(null); onClose(); }}>Discard</button>
          <button type="button" onClick={() => { setAskDiscard(false); field.current?.focus(); }}>Keep it</button>
        </div>
      </div>}
    </Overlay>
  );
}

// --- Edit myself --------------------------------------------------------------------------------------------------

interface DraftSkill { skill_id: string; name: string | null; pin: number | null }
const draftOf = (card: Proposal) => {
  const f = ((card.payload as { fields?: Record<string, unknown> } | undefined)?.fields ?? {});
  const s = (v: unknown) => (typeof v === "string" ? v : "");
  const form: HowForm = { name: s(f.name), description: s(f.description), model: s(f.model) || DEFAULT_MODEL, instructions: s(f.instructions) };
  const tools = new Set(Array.isArray(f.tools) ? f.tools.filter((t): t is string => typeof t === "string") : []);
  const skills: DraftSkill[] = Array.isArray(f.skills) ? f.skills.filter((x): x is DraftSkill =>
    !!x && typeof x === "object" && typeof (x as DraftSkill).skill_id === "string") : [];
  return { form, tools, skills };
};

/** The agent editor in an unsaved new-agent mode (R13): the orchestrator's draft, prefilled, all of it the owner's to change. Save
 * creates the agent (as on the page, turning on Read email or Calendar asks for the passkey) and closes the
 * orchestrator's card. Until then nothing exists: leaving asks first. */
export function NewAgentEditor({ card, integrations, onBack, onCreated }: {
  card: Proposal; integrations: Integration[]; onBack: () => void; onCreated: (agent: PondAgent) => void;
}) {
  const [start] = useState(() => draftOf(card));
  const [form, setForm] = useState<HowForm>(start.form);
  const [tools, setTools] = useState<Set<string>>(start.tools);
  const [skills, setSkills] = useState<DraftSkill[]>(start.skills);
  const [library, setLibrary] = useState<PondSkill[] | null>(null);
  const [taken, setTaken] = useState<string[]>([]);
  const [sandbox, setSandbox] = useState<SandboxStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [askLeave, setAskLeave] = useState(false);
  const done = useRef(false);

  useEffect(() => {
    let gone = false;
    pondApi.skills().then((r) => { if (!gone) setLibrary(r.skills); }).catch(() => { if (!gone) setLibrary([]); });
    pondApi.sandbox().then((s) => { if (!gone) setSandbox(s); }).catch(() => { if (!gone) setSandbox({ ready: false, words: "" }); });
    pondApi.list().then((r) => { if (!gone) setTaken(r.agents.filter((a) => a.status !== "archived").map((a) => a.name.toLowerCase())); })
      .catch(() => { /* the server checks the name on Save */ });
    return () => { gone = true; };
  }, []);
  const outside = integrations.filter((i) => i.runtime_kind !== "pond")
    .flatMap((i) => [i.display_name, ...i.profiles.map((p) => p.display_name)]).map((n) => n.toLowerCase());
  const allTaken = [...new Set([...taken, ...outside])];

  // An agent that does not exist yet: every way out asks first (App's leaving dialog; ‹ Agents asks here).
  useEffect(() => {
    setLeaveGuard(() => !done.current, { title: NEW_WORDS.discardNewTitle, body: NEW_WORDS.discardNewBody });
    const onUnload = (e: BeforeUnloadEvent) => { if (!done.current) e.preventDefault(); };
    addEventListener("beforeunload", onUnload);
    return () => { setLeaveGuard(null); removeEventListener("beforeunload", onUnload); };
  }, []);

  const problem = howProblem(form, allTaken);
  const widen = wideningLine(agentWidening({ op: "create", fields: { tools: [...tools] } }), "Save");
  const attachable = (library ?? []).filter((s) => !s.builtin && !s.archived_at && !skills.some((r) => r.skill_id === s.id));
  const flip = (id: string) => setTools((t) => { const n = new Set(t); if (n.has(id)) n.delete(id); else n.add(id); return n; });

  const save = async () => {
    if (problem) { setError(problem); return; }
    setBusy(true);
    setError(null);
    try {
      // from_card: the agent keeps the card's outside marks, and the server closes the orchestrator's card in the same
      // step
      const r = await withStepUp(() => pondApi.create({ ...form, tools: [...tools].sort(),
        skills: skills.map((s) => ({ skill_id: s.skill_id, pin: s.pin })) }, card.id));
      done.current = true;
      setLeaveGuard(null);
      onCreated(r.agent);
    } catch (e) {
      setError(e instanceof ApiError ? errorText(e, "Couldn't create it. Nothing was made.") : NEW_WORDS.passkeyNotDone);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="pond-page pond-editor">
      <button type="button" className="link pond-back" onClick={() => setAskLeave(true)}><Icon name="back" size={16} />Agents</button>
      <header className="pond-head">
        <span className="avatar" aria-hidden>{(form.name || "?").slice(0, 1)}</span>
        <div className="grow pond-head-text">
          <div className="pond-title">
            <h1 className="pond-name">{form.name.trim() || NEW_WORDS.editorTitle}</h1>
            <span className="pill pill-accent">Pond</span>
            <span className="pill pill-warn">{NEW_WORDS.editorPill}</span>
          </div>
          <p className="small muted">{NEW_WORDS.editorNote}</p>
          <DraftedFrom p={card} />
        </div>
      </header>
      <form className="pond-editor-body" onSubmit={(e) => { e.preventDefault(); void save(); }}>
        <section className="pond-tab-body pond-editor-sec" aria-label="How it works">
          <h2>How it works</h2>
          <HowFields form={form} setForm={setForm} taken={allTaken} models={[form.model]} />
        </section>
        <section className="pond-editor-sec" aria-label="Tools">
          <h2>Tools</h2>
          <GroupSwitches on={tools} sandbox={sandbox} disabled={busy} onFlip={flip} />
        </section>
        <section className="pond-tab-body pond-editor-sec" aria-label="Skills">
          <h2>Skills</h2>
          {skills.length === 0 ? <p className="small muted">{WORDS.noSkills}</p> : <ul className="pond-list">
            {skills.map((s) => <li key={s.skill_id} className="pond-row">
              <div className="grow pond-row-text"><b>{s.name ?? WORDS.skillMissing}</b>
                <span className="small muted">{s.pin ? `Version ${s.pin}` : "Latest"}</span></div>
              <button type="button" disabled={busy} onClick={() => setSkills((x) => x.filter((r) => r.skill_id !== s.skill_id))}>Remove</button>
            </li>)}
          </ul>}
          {skills.length >= SKILLS_MAX && <p className="small muted">{NEW_WORDS.skillsFull}</p>}
          {attachable.length > 0 && skills.length < SKILLS_MAX && <>
            <h3>Attach from the library</h3>
            <ul className="pond-list">{attachable.map((s) => <li key={s.id} className="pond-row">
              <div className="grow pond-row-text"><b>{s.name}</b><span className="small muted">{s.description}</span></div>
              <button type="button" disabled={busy} onClick={() => setSkills((x) => [...x, { skill_id: s.id, name: s.name, pin: null }])}>Attach</button>
            </li>)}</ul>
          </>}
        </section>
        <div className="pond-editor-save">
          {widen && <p className="card-reason pond-widen"><Icon name="lock" size={14} /><span>{widen}</span></p>}
          {(error ?? problem) && <p className={`note small ${error ? "note-error" : "note-warn"}`} role={error ? "alert" : "status"}>{error ?? problem}</p>}
          <div className="row">
            <button type="submit" className="primary big" disabled={busy}>{busy ? "Creating…" : "Save and create"}</button>
            <button type="button" className="big" disabled={busy} onClick={() => setAskLeave(true)}>Cancel</button>
          </div>
        </div>
      </form>
      {askLeave && <ConfirmDialog title={NEW_WORDS.discardNewTitle} body={NEW_WORDS.discardNewBody} confirm="Discard" cancel="Keep editing" danger
        onConfirm={() => { done.current = true; setLeaveGuard(null); setAskLeave(false); onBack(); }} onClose={() => setAskLeave(false)} />}
    </section>
  );
}
