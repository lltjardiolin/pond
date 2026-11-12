// The mic's on-screen parts, shared by the orchestrator and Chat: the button, the "Listening…" line and the 3-second undo bar.
import { Icon } from "./icons";
import { KEYBOARD_MIC, voiceHint, type Voice } from "./voice";

const mmss = (s: number) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;

export function MicButton({ voice }: { voice: Voice }) {
  return (
    <button type="button" className={`mic${voice.phase === "listening" ? " mic-on" : ""}`} {...voice.mic}>
      <Icon name={voice.phase === "listening" ? "micDark" : "mic"} size={24} />
    </button>
  );
}

/** Above the composer row: the live state while listening (a tap on the mic stops it; so does going quiet). */
export function VoiceStatus({ voice }: { voice: Voice }) {
  if (voice.phase !== "listening") return null;
  return (
    <p className="voice-status" role="status">
      <i className="voice-dot" aria-hidden /><span className="grow">Listening… tap the mic to stop</span>
      <span className="voice-time">{mmss(voice.seconds)}</span>
    </p>
  );
}

/** The pending send with its Undo (shown above the composer). */
export function UndoBar({ voice }: { voice: Voice }) {
  if (voice.phase !== "pending") return null;
  const secs = Math.max(1, Math.ceil(voice.left * 3));
  return (
    <div className="undo-bar" role="status">
      <span className="undo-icon" aria-hidden>↶</span>
      <div className="grow">
        <p className="undo-title">Sending in {secs} second{secs === 1 ? "" : "s"}</p>
        <span className="undo-track" aria-hidden><span style={{ width: `${Math.round(voice.left * 100)}%` }} /></span>
      </div>
      <button type="button" className="undo-btn" onClick={voice.undo}>Undo</button>
    </div>
  );
}

/** The faded bubble of what is about to be sent, at the end of the conversation. */
export function PendingBubble({ voice }: { voice: Voice }) {
  if (voice.phase !== "pending") return null;
  return (
    <div className="owner voice-pending" aria-hidden>
      <p className="owner-bubble">{voice.words}</p>
      <p className="meta">Sending in {Math.max(1, Math.ceil(voice.left * 3))} s</p>
    </div>
  );
}

/** The line under the composer: the hint, or the fallback note. */
export function VoiceHint({ voice, extra }: { voice: Voice; extra?: string }) {
  if (voice.note) {
    return <p className={`meta voice-note${voice.note === KEYBOARD_MIC ? " voice-kbd" : ""}`} role="status">
      {voice.note}{voice.note === KEYBOARD_MIC && ": tap the mic key on your keyboard and speak."}</p>;
  }
  return <p className="meta grow">{voiceHint(voice)}{extra ? ` ${extra}` : ""}</p>;
}
