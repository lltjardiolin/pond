import { useEffect, useRef, useState } from "react";
import { api, ApiError, type Command } from "./api";
import { withStepUp } from "./passkey";

// A pending send survives refresh/reconnect in sessionStorage with its client_command_id, so a retry is the
// same command (the server returns the existing one; Hermes replays the run). Never a second send (FR-013/014).
const key = (sessionId: string) => `uacc-pending-${sessionId}`;
interface Pending { client_command_id: string; text: string; track: boolean; acceptance: string }

const LABEL: Record<Command["state"], string> = {
  prepared: "Queued", sent: "Sent, agent working…", acknowledged: "Agent replied",
  uncertain: "Delivery uncertain, re-checking with the agent…", failed: "Not sent",
};

function load(sessionId: string): Pending | null {
  try { return JSON.parse(sessionStorage.getItem(key(sessionId)) ?? "null"); } catch { return null; }
}

export default function Composer({ sessionId, enabled, disabledReason, heavyTokens, onReplied }: {
  sessionId: string; enabled: boolean; disabledReason: string; heavyTokens: number | null; onReplied: () => void;
}) {
  const [text, setText] = useState("");
  const [track, setTrack] = useState(false);
  const [acceptance, setAcceptance] = useState("");
  const [confirmHeavy, setConfirmHeavy] = useState(false);
  const [command, setCommand] = useState<Command | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<Pending | null>(() => load(sessionId));
  const timer = useRef<number | null>(null);
  const heavy = (heavyTokens ?? 0) > 150000;

  useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);

  function watch(id: string) {
    const tick = async () => {
      try {
        const c = (await api.get<{ command: Command }>(`/api/v2/commands/${encodeURIComponent(id)}`)).command;
        setCommand(c);
        if (c.state === "acknowledged" || c.state === "failed") {
          sessionStorage.removeItem(key(sessionId));
          setPending(null);
          if (c.state === "acknowledged") onReplied();
          return;
        }
      } catch { /* transient; keep watching */ }
      timer.current = window.setTimeout(tick, 2500);
    };
    tick();
  }

  async function submit(p: Pending) {
    setError(null);
    sessionStorage.setItem(key(sessionId), JSON.stringify(p));
    setPending(p);
    try {
      const r = await withStepUp(() => api.post<{ command: Command }>(`/api/v2/sessions/${encodeURIComponent(sessionId)}/messages`, {
        client_command_id: p.client_command_id, text: p.text, track_as_task: p.track,
        acceptance: p.acceptance.split("\n").map((s) => s.trim()).filter(Boolean),
      }));
      setCommand(r.command);
      setText("");
      setAcceptance("");
      setConfirmHeavy(false);
      watch(r.command.id);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        sessionStorage.removeItem(key(sessionId));
        setPending(null);
      }
      const d = e instanceof ApiError ? e.detail : null;
      if (e instanceof Error && e.name === "NotAllowedError") setError("Passkey check cancelled. Your message is saved; tap Retry to send it.");
      else setError(typeof d === "object" && d && "message" in d ? String((d as { message: unknown }).message)
        : d ? String(d) : "Network problem. Your message is saved; tap Retry to resend it safely.");
    }
  }

  if (!enabled) {
    return (
      <form className="composer" onSubmit={(e) => e.preventDefault()}>
        <textarea disabled rows={2} placeholder={disabledReason} />
        <button className="primary" disabled>Send</button>
      </form>
    );
  }

  const busy = command != null && command.state !== "acknowledged" && command.state !== "failed";
  return (
    <div className="composer-wrap">
      {command && <p className={`cmd cmd-${command.state}`}>{LABEL[command.state]}
        {command.native_run_id && <span className="muted small"> · {command.native_run_id}</span>}</p>}
      {pending && !busy && !command && (
        <p className="note note-warn">An earlier message didn't confirm: “{pending.text.slice(0, 80)}”.{" "}
          <button className="link" onClick={() => submit(pending)}>Retry safely</button>{" · "}
          <button className="link" onClick={() => { sessionStorage.removeItem(key(sessionId)); setPending(null); }}>Discard</button>
        </p>
      )}
      {error && <p className="note note-error" role="alert">{error}</p>}
      <form className="composer" onSubmit={(e) => {
        e.preventDefault();
        if (!text.trim() || (heavy && !confirmHeavy)) return;
        submit({ client_command_id: crypto.randomUUID(), text: text.trim(), track, acceptance });
      }}>
        <textarea rows={3} value={text} disabled={busy} maxLength={20000} placeholder="Message this agent…"
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) e.currentTarget.form?.requestSubmit(); }} />
        <button className="primary" disabled={busy || !text.trim() || (heavy && !confirmHeavy)}>Send</button>
      </form>
      <p className="muted small">Sending asks for your passkey once every 10 minutes.</p>
      <div className="composer-opts">
        <label className="check"><input type="checkbox" checked={track} onChange={(e) => setTrack(e.target.checked)} />
          Track as a task (I'll review the result)</label>
        {heavy && (
          <label className="check warn"><input type="checkbox" checked={confirmHeavy} onChange={(e) => setConfirmHeavy(e.target.checked)} />
            This conversation is large (~{Math.round((heavyTokens ?? 0) / 1000)}k tokens so far). Each reply re-reads it. Send anyway</label>
        )}
      </div>
      {track && (
        <textarea className="acceptance" rows={2} value={acceptance} onChange={(e) => setAcceptance(e.target.value)}
          placeholder="Acceptance checks, one per line (optional)" />
      )}
    </div>
  );
}
