// The board's building blocks (release 3.1, Figma "09 RELEASE 3.1 BOARD"): the three indicator chips and their reason
// sheets, the four-stage track, an item card, and an item's full stages with the owner's Confirm done / Not done. Shared by
// the Agents board and Decisions. Agent replies are untrusted: they render as plain text, never as markup or links.
import { useState } from "react";
import { createPortal } from "react-dom";
import { api, errorText, type BoardAgent, type BoardWebhook, type Stages } from "../api";
import type { ItemActions } from "../boardActions";
import {
  atWords, authorizedChip, canSendChip, plannedWords, reportedWords, canSendNote, canSendTitle, checksOf, checkText, dayTime, FREE_REQUEST_WORDS, instructionBody,
  metaLine, onlineChip, planItemBody, planTodayWords, reportsDone, runtimeName, stageStates, stuckLine, type BoardItemRef, type Chip,
} from "../board";
import { TrustChip } from "../components";
import { Icon, type IconName } from "../icons";
import { SnoozeChip } from "../Snooze";
import { Overlay } from "./Channels";
import { orchName } from "../orchestrator.ts";
import { refusalText, testView, type RoundDot } from "../webhookTest";

// --- actions -------------------------------------------------------------------------------------------------

// --- the three chips -----------------------------------------------------------------------------------------

export function IndicatorChip({ chip, onOpen }: { chip: Chip; onOpen: (e: React.MouseEvent<HTMLButtonElement>) => void }) {
  return (
    <button type="button" className={`ind-chip ind-${chip.tone}`} aria-haspopup="dialog" onClick={onOpen}
      aria-label={`${chip.title}: ${chip.value}. Show why`}>
      <span className="ind-title"><i aria-hidden />{chip.title}</span>
      <span className="ind-value">{chip.value}</span>
    </button>
  );
}

export function IndicatorRow({ agent, now, onCheckNow }: { agent: BoardAgent; now: number; onCheckNow?: () => Promise<void> }) {
  const [open, setOpen] = useState<Chip["key"] | null>(null);
  const chips = [onlineChip(agent, now), canSendChip(agent.can_send), authorizedChip(agent)];
  return (
    <div className="ind-row" role="group" aria-label={`${agent.name}: three separate checks`}>
      {chips.map((c) => <IndicatorChip key={c.key} chip={c} onOpen={() => setOpen(c.key)} />)}
      {open && createPortal(<ReasonSheet agent={agent} which={open} now={now} onCheckNow={onCheckNow}
        onClose={() => setOpen(null)} />, document.body)}
    </div>
  );
}

function ReasonSheet({ agent, which, now, onClose, onCheckNow }: {
  agent: BoardAgent; which: Chip["key"]; now: number; onClose: () => void; onCheckNow?: () => Promise<void>;
}) {
  const [checking, setChecking] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const c = agent.can_send;
  const rt = runtimeName(agent.runtime_kind);
  const check = async () => {
    setChecking(true);
    setErr(null);
    try { await onCheckNow?.(); } catch (e) { setErr(errorText(e, "Couldn't check. Try again.")); } finally { setChecking(false); }
  };
  const head = which === "online" ? "Online" : which === "can_send" ? "Can send" : "Authorized";
  const tone = which === "online" ? onlineChip(agent, now).tone : which === "can_send" ? canSendChip(c).tone : "neutral";
  const title = which === "online" ? onlineChip(agent, now).value : which === "can_send" ? canSendTitle(c) : authorizedChip(agent).value;
  return (
    <Overlay label={`${head} · ${agent.name}`} onClose={onClose} className="reason-sheet">
      <div className="reason-head">
        <p className="move-label">{head} · {agent.name}</p>
        <h2 className={`reason-title ind-text-${tone}`}>{title}</h2>
      </div>
      {which === "online" && <>
        <ul className="reason-checks">
          <li className={agent.online.state === "online" ? "ok" : "bad"}>
            <Icon name={agent.online.state === "online" ? "checkOk" : "alert"} size={16} />
            <span>{agent.online.state === "online" ? `${agent.company} answered the last check` : `${agent.company}: ${agent.online.label}`}
              {agent.online.checked && <> ({dayTime(agent.online.checked, now)})</>}</span>
          </li>
        </ul>
        <p className="small muted">Online means the app could reach {agent.name}{rt ? ` on ${rt}` : ""}. It does not mean a message
          goes now: that is Can send. Other values you may see: Degraded, Offline, No key, Unknown.</p>
      </>}
      {which === "can_send" && <>
        <ul className="reason-checks">
          {checksOf(c).map((ch) => (
            <li key={ch.key} className={ch.ok ? "ok" : ch.key === "busy" ? "warn" : "bad"}>
              <Icon name={ch.ok ? "checkOk" : "alert"} size={16} /><span>{checkText(ch, agent.runtime_kind)}</span>
            </li>
          ))}
        </ul>
        <p className="small muted">{canSendNote(agent.name, c)}</p>
      </>}
      {which === "authorized" && <>
        <p className="small">Without a card, {orchName()} may only send {agent.name} the fixed requests:</p>
        <ul className="reason-checks">
          {(agent.authorized.free_requests ?? Object.keys(FREE_REQUEST_WORDS)).map((k) => (
            <li key={k} className="ok"><Icon name="checkOk" size={16} /><span>{FREE_REQUEST_WORDS[k] ?? k}</span></li>
          ))}
          <li className="idle"><Icon name="lock" size={16} /><span>Everything else {orchName()} writes is a card you approve (acts by card)</span></li>
        </ul>
        <p className="small muted">{planTodayWords(agent)} The same rules hold for every agent.</p>
      </>}
      {err && <p className="note note-error small" role="alert">{err}</p>}
      <div className="move-actions">
        {which !== "authorized" && onCheckNow && <button type="button" className="big grow" disabled={checking} onClick={check}>
          {checking ? "Checking…" : "Check now"}</button>}
        <button type="button" className={which === "authorized" || !onCheckNow ? "big grow" : "link strong"} onClick={onClose}>Close</button>
      </div>
    </Overlay>
  );
}

// --- stages --------------------------------------------------------------------------------------------------

const STAGES: (keyof Stages)[] = ["planned", "delivered", "reported", "confirmed"];

export function StageTrack({ stages }: { stages: Stages }) {
  const st = stageStates(stages);
  return (
    <ol className="stage-track" aria-label="Stages">
      {STAGES.map((k, n) => {
        const failed = st[k] === "failed";
        return (
          <li key={k} className={`stage stage-${k} stage-${st[k]}`}>
            {n > 0 && <span className={`stage-line${st[k] === "done" ? " on" : ""}`} aria-hidden />}
            <i aria-hidden />{failed ? "not delivered" : k}
            <span className="sr-only">{st[k] === "done" ? " (yes)" : failed ? "" : " (not yet)"}</span>
          </li>
        );
      })}
    </ol>
  );
}

/** Release 3.4: the owner who asked, on a member's (read-only) board item. */
const askedBy = (r: BoardItemRef) => r.inst?.asked_by ?? r.stuck?.asked_by ?? r.plan?.asked_by ?? null;

/** One item: an instruction (Working on), a stuck one, or a plan item. Tapping the title opens its stages. `readOnly`
 * (a member, Release 3.4): "Asked by <owner>" and no Confirm done, Ask for status or Snooze. */
export function ItemCard({ r, now, actions, onOpen, company, readOnly }: {
  r: BoardItemRef; now: number; actions: ItemActions; onOpen: (r: BoardItemRef) => void; company?: boolean; readOnly?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ text: string; error?: boolean } | null>(null);
  const run = async (f: () => Promise<string>) => {
    setBusy(true);
    setMsg(null);
    try { setMsg({ text: await f() }); } catch (e) { setMsg({ text: errorText(e, "Couldn't do that. Try again."), error: true }); }
    finally { setBusy(false); }
  };
  const a = r.agent.name;
  const title = r.item ? `${r.item.n}. ${r.item.text}` : r.title;
  const meta = r.item && r.plan
    ? metaLine({ from: "plan", sent_at: r.plan.sent_at, replied_at: r.item.stages.reported.at, delivered: r.plan.delivered,
      snoozed_until: r.plan.snoozed_until }, now)
    : r.inst ? metaLine(r.inst, now)
    : r.stuck ? metaLine({ from: r.stuck.from, card: r.stuck.card, sent_at: r.stuck.sent_at, delivered: r.stuck.delivered,
      snoozed_until: r.stuck.snoozed_until }, now) : "";
  // A plan item the owner marked not done is blocked (not a tracker row): Ask for status sits on the card (review M-1).
  const blockedByYou = Boolean(r.item && r.item.by === "owner" && r.item.status !== "done");
  const body = r.item && r.plan ? planItemBody(r.item, r.plan, now) : r.inst ? instructionBody(r.inst, a, now) : null;
  const canConfirm = !readOnly && (r.item ? reportsDone(r.item) : r.inst ? reportsDone(r.inst) : false);
  const asker = readOnly ? askedBy(r) : null;
  return (
    <article className={`b-item${r.stuck ? " b-item-stuck" : ""}`}>
      <div className="b-item-head">
        <button type="button" className="b-item-title" onClick={() => onOpen(r)}>{title}</button>
        <TrustChip label={r.label} />
      </div>
      <p className="b-meta">{asker ? `Asked by ${asker} · ` : ""}{company ? `${a} · ${r.agent.company} · ` : ""}{company ? meta.replace(/^From/, "from") : meta}</p>
      <StageTrack stages={r.stages} />
      {r.stuck && <p className="b-body warn">{stuckLine(r.stuck, now)}</p>}
      {body && <p className={`b-body${body.tone ? ` ${body.tone}` : ""}`}>{body.text}</p>}
      {canConfirm && (
        <div className="b-actions">
          <button type="button" className="primary" disabled={busy} onClick={() => run(() => actions.confirm(r, true))}>Confirm done</button>
          <button type="button" disabled={busy} onClick={() => run(() => actions.confirm(r, false))}>Not done</button>
        </div>
      )}
      {blockedByYou && !readOnly && (
        <div className="b-actions">
          <button type="button" disabled={busy} onClick={() => run(() => actions.ask(r))}>Ask for status</button>
        </div>
      )}
      {r.stuck && !readOnly && (
        <div className="b-actions">
          {company && <button type="button" className="primary" disabled={busy} onClick={() => run(() => actions.confirm(r, true))}>Confirm done</button>}
          <button type="button" disabled={busy} onClick={() => run(() => actions.ask(r))}>Ask for status</button>
          {!company && <SnoozeChip big label="Snooze" note="It leaves Catch me up until then. The board still shows it."
            onPick={(until) => actions.snooze(r, until)} />}
        </div>
      )}
      {msg && <p className={`small ${msg.error ? "note note-error" : "b-done"}`} role={msg.error ? "alert" : "status"}>{msg.text}</p>}
    </article>
  );
}

// --- an item's four stages -----------------------------------------------------------------------------------

function stageText(r: BoardItemRef, k: keyof Stages, now: number, readOnly?: boolean): string {
  const s = r.stages[k];
  const a = r.agent.name;
  if (k === "planned") return plannedWords({ plan: r.plan, from: r.inst?.from ?? r.stuck?.from, card: r.inst?.card ?? r.stuck?.card, at: s.at }, now);
  if (k === "delivered") {
    const d = r.stages.delivered;
    if (d.done) return `Reached ${a}${d.at ? ` ${atWords(d.at, now)}` : ""}. App record.`;
    if (d.done === false || d.reason) return `Not delivered: ${d.reason ?? "no record of it reaching the agent"}. App record.`;
    return "Not yet: waiting to send.";
  }
  if (k === "reported") {
    const rep = r.stages.reported;
    if (!rep.done) return "Nothing reported yet.";
    return reportedWords(a, rep.status, rep.at, r.inst?.reply_excerpt_untrusted, now);
  }
  const conf = r.stages.confirmed;
  if (readOnly) return conf.done ? `An owner confirmed it${conf.at ? ` ${atWords(conf.at, now)}` : ""}.` : "Not yet. Only an owner can confirm.";
  if (conf.done) return `You confirmed it${conf.at ? ` ${atWords(conf.at, now)}` : ""}.`;
  return "Not yet. Only you can confirm, by tapping below.";
}

/** An older server without per-stage labels: the safe reading (Planned is not claimed as the owner's word). */
const FALLBACK_LABEL: Record<keyof Stages, string> = { planned: "VERIFIED", delivered: "VERIFIED", reported: "AGENT-REPORTED",
  confirmed: "OWNER-CONFIRMED" };

export function ItemStages({ r, now, actions, onDone, readOnly }: {
  r: BoardItemRef; now: number; actions: ItemActions; onDone?: () => void; readOnly?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ text: string; error?: boolean } | null>(null);
  const st = stageStates(r.stages);
  const run = async (f: () => Promise<string>, close = false) => {
    setBusy(true);
    setMsg(null);
    try { setMsg({ text: await f() }); if (close) onDone?.(); }
    catch (e) { setMsg({ text: errorText(e, "Couldn't do that. Try again."), error: true }); }
    finally { setBusy(false); }
  };
  const confirmed = r.stages.confirmed.done;
  const owner = r.item ? r.item.by === "owner" : r.inst ? r.inst.by === "owner" : r.stuck?.by === "owner";
  const head = r.item ? `${r.agent.name} · Today's plan · Item ${r.item.n}` : r.stuck ? `${r.agent.name} · Stuck` : `${r.agent.name} · Working on`;
  return (
    <div className="item-stages">
      <div className="reason-head">
        <p className="move-label">{head}</p>
        <h2 className="item-stages-title">{r.title}</h2>
      </div>
      <ol className="stage-list">
        {STAGES.map((k) => {
          const failed = st[k] === "failed";
          // A stage that has not happened carries no label: there is nothing to label yet.
          // The label is the server's, per stage and per item (M-13); a stage that has not happened carries none.
          const label = st[k] === "done" || failed ? (r.stages[k].label ?? FALLBACK_LABEL[k]) : null;
          return (
            <li key={k} className={`stage-step stage-${k} stage-${st[k]}`}>
              <i aria-hidden />
              <p className="stage-name"><span>{failed ? "not delivered" : k}</span>{label && <TrustChip label={label} />}</p>
              <p className={`stage-text${failed ? " bad" : ""}`}>{stageText(r, k, now, readOnly)}</p>
            </li>
          );
        })}
      </ol>
      {readOnly ? <p className="small muted">{askedBy(r) ? `Asked by ${askedBy(r)}. ` : ""}Read only: only an owner confirms, asks for
        status or snoozes an item.</p> : <>
      {!confirmed && (
        <div className="b-actions big-actions">
          <button type="button" className="primary big" disabled={busy} onClick={() => run(() => actions.confirm(r, true), true)}>Confirm done</button>
          {!owner && <button type="button" className="big" disabled={busy} onClick={() => run(() => actions.confirm(r, false), true)}>Not done</button>}
        </div>
      )}
      <div className="stage-links">
        {!confirmed && <button type="button" className="link strong" disabled={busy}
          onClick={() => run(() => actions.ask(r))}>Ask for status</button>}
        {actions.open && <button type="button" className="link strong" onClick={() => actions.open!(r)}>Open conversation</button>}
        <SnoozeChip label="Snooze" note="It leaves Catch me up until then. The board still shows it."
          onPick={(until) => actions.snooze(r, until)} />
      </div>
      {msg && <p className={`small ${msg.error ? "note note-error" : "b-done"}`} role={msg.error ? "alert" : "status"}>{msg.text}</p>}
      <p className="small muted">Confirm done is your tap only. {orchName()} and the agents cannot mark anything confirmed.</p>
      </>}
    </div>
  );
}

export function ItemSheet({ r, now, actions, onClose, readOnly }: {
  r: BoardItemRef; now: number; actions: ItemActions; onClose: () => void; readOnly?: boolean;
}) {
  return createPortal(
    <Overlay label={r.title} onClose={onClose} className="item-sheet">
      <ItemStages r={r} now={now} actions={actions} readOnly={readOnly} />
      <button type="button" className="link strong sheet-close" onClick={onClose}>Close</button>
    </Overlay>, document.body);
}

// --- a webhook agent's Test connection (Release 3.3 Task 11, Figma 99:11377) ----------------------------------

const DOT_ICON: Record<RoundDot, IconName | null> = { pass: "chipCheck", fail: "xBad", waiting: "clockGold", empty: null };
const DOT_WORD: Record<RoundDot, string> = { pass: "passed", fail: "failed", waiting: "waiting for the reply", empty: "not run" };

/** The address check was refused: the server's reason, in a red box above the test (the button is off). */
export function RefusedBox({ refused }: { refused: NonNullable<BoardWebhook["refused"]> }) {
  return (
    <div className="wh-refused" role="note">
      <Icon name="ban" size={16} />
      <div className="grow"><p className="wh-refused-title">{refused.title}</p><p className="small muted">{refused.text}</p></div>
    </div>
  );
}

/** Five fixed rounds to a webhook agent (spec 17.0a): owner only; the board's poll shows each round as it passes.
 * Only round numbers, the state and the server's own reason show here: never the bot's reply text. */
export function ConnectionTest({ agent, webhook, now, isOwner, onStarted }: {
  agent: BoardAgent; webhook: BoardWebhook; now: number; isOwner: boolean; onStarted: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const v = testView(webhook, agent.name, now, agent.can_send.ok || agent.can_send.code !== "not_enabled");
  const start = async () => {
    setBusy(true);
    setErr(null);
    try {
      await api.post(`/api/v2/agents/${encodeURIComponent(agent.integration_id)}/webhook-test`);
      await onStarted();
    } catch (e) { setErr(refusalText(errorText(e, "Couldn't start the test. Try again."))); } finally { setBusy(false); }
  };
  return (
    <section className={`wh-test wh-test-${v.frame}`} aria-label={`Connection test · ${agent.name}`}>
      <div className="wh-test-head">
        <Icon name="link" size={16} />
        <h3 className="grow">Connection test</h3>
        <span className={`wh-count wh-tone-${v.countTone}`}>{v.count}</span>
      </div>
      <ol className="wh-rounds" aria-label="Rounds">
        {v.dots.map((d, k) => {
          const icon = DOT_ICON[d];
          return <li key={k} className={`wh-dot wh-dot-${d}`}>
            {icon ? <Icon name={icon} size={14} /> : <span aria-hidden>{k + 1}</span>}
            <span className="sr-only">Round {k + 1}: {DOT_WORD[d]}</span>
          </li>;
        })}
      </ol>
      <p className={`wh-status wh-status-${v.statusTone}`} role="status">{v.status}</p>
      <p className="small muted wh-help">Sends “Connection test from Pond n of 5. Reply here with the word OK and this number.” five
        times. Each reply must come within 10 minutes; five passes in a row are needed.</p>
      {err && <p className="note note-error small" role="alert">{err}</p>}
      {isOwner
        ? <button type="button" className={`big${v.buttonKind === "primary" ? " primary" : ""}`} disabled={v.disabled || busy}
            onClick={start}>{busy ? "Starting…" : v.button}</button>
        : <p className="small muted">Only the owner can run Test connection.</p>}
    </section>
  );
}
