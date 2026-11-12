// Voice input for the orchestrator and Chat (spec 14.4, changed in release 3.1 spec 15.5): tap the mic to start; it stops by itself
// after about 2.5 seconds of silence (a tap stops it at once), then 3 seconds to undo with the words shown.
// The browser's own speech recognition does the listening (Chrome on Android: Google's; no audio reaches our server).
// Where it is missing or fails (another browser, the iPhone Home Screen app, no network, mic blocked) the mic says
// "Use the keyboard's mic" and focuses the text box, whose keyboard has a dictation key that always works.
import { useCallback, useEffect, useRef, useState } from "react";

/** The speech-recognition language: the instance's voice_lang (sent with the auth status), else en-US. */
export let VOICE_LANG = "en-US";
export function setVoiceLang(lang: string | null | undefined): void {
  if (lang && /^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}$/.test(lang)) VOICE_LANG = lang;
}
export const UNDO_MS = 3000;
export const KEYBOARD_MIC = "Use the keyboard's mic";
const START_TIMEOUT_MS = 3000;  // no "start" by then (the iPhone Home Screen app): fall back to the keyboard
export const SILENCE_MS = 2500;  // this long with no new words after the owner spoke: stop by itself
export const FIRST_WORDS_MS = 8000;  // tapped but nothing said for this long: stop ("Didn't catch that")
const STOP_GRACE_MS = 1500;     // after stopping, wait this long for the last words before going on with what we have
const MAX_RESTARTS = 5;         // Chrome on Android may end a session while the owner is still talking: restart it

// The Web Speech API is not in TypeScript's DOM types everywhere: the part we use.
interface Alternative { transcript: string }
interface Result { 0: Alternative; length: number; isFinal: boolean }
interface ResultEvent { results: ArrayLike<Result> }
interface Recognition {
  lang: string; continuous: boolean; interimResults: boolean; maxAlternatives: number;
  onstart: (() => void) | null; onresult: ((e: ResultEvent) => void) | null;
  onerror: ((e: { error: string }) => void) | null; onend: (() => void) | null;
  start(): void; stop(): void; abort(): void;
}
type RecognitionCtor = new () => Recognition;

export function recognitionCtor(): RecognitionCtor | null {
  const w = window as unknown as { SpeechRecognition?: RecognitionCtor; webkitSpeechRecognition?: RecognitionCtor };
  return w.SpeechRecognition ?? w.webkitSpeechRecognition ?? null;
}

/** Errors after which this browser will not listen this session (blocked, or no recogniser behind the API). */
const HARD = new Set(["not-allowed", "service-not-allowed", "language-not-supported", "audio-capture"]);

export type VoicePhase = "idle" | "listening" | "pending";

export interface Voice {
  phase: VoicePhase;
  /** The words heard so far (listening) or about to be sent (pending). */
  words: string;
  /** Seconds since the tap, while listening. */
  seconds: number;
  /** 1 -> 0 over the 3-second undo. */
  left: number;
  /** A one-line note under the composer ("Use the keyboard's mic", "Didn't catch that"), or null. */
  note: string | null;
  undo: () => void;
  /** Props for the mic button: a tap starts, a tap while listening stops (Enter and Space click a button too). */
  mic: {
    onClick: () => void; onContextMenu: (e: React.MouseEvent) => void;
    "aria-pressed": boolean; "aria-label": string; disabled: boolean;
  };
}

/** Tap to talk. `send` gets the words after the undo window, with the `context` (the conversation) open when the mic
 * was tapped; `undo` gets them back (put them in the text box); `focusText` focuses the text box (the keyboard
 * fallback). If `context` changes during the undo window the send is cancelled and the words go back to the box;
 * if the screen goes away, `stash` gets them (to put back in the box when it comes back). */
export function useVoice({ send, undo, focusText, stash, context = null, disabled = false }: {
  send: (text: string, context: string | null) => void; undo: (text: string) => void; focusText: () => void;
  stash?: (text: string) => void; context?: string | null; disabled?: boolean;
}): Voice {
  const [phase, setPhase] = useState<VoicePhase>("idle");
  const [words, setWords] = useState("");
  const [seconds, setSeconds] = useState(0);
  const [left, setLeft] = useState(1);
  const [note, setNote] = useState<string | null>(null);
  const cb = useRef({ send, undo, focusText, stash });
  useEffect(() => { cb.current = { send, undo, focusText, stash }; });
  const ctxNow = useRef(context);
  useEffect(() => { ctxNow.current = context; });
  const ctxAt = useRef<string | null>(null);  // the conversation open when the mic was tapped: the words' destination
  const capturing = useRef(false);  // from the tap until finish: listening, or the stop grace after it stopped

  const rec = useRef<Recognition | null>(null);
  const listening = useRef(false);  // still listening: not stopped by a tap, by silence or by an error
  const heard = useRef("");        // the whole transcript so far, across restarts
  const before = useRef("");       // what earlier sessions of this listen heard
  const restarts = useRef(0);
  const broken = useRef(false);    // this browser cannot listen: go straight to the keyboard
  const timers = useRef<{ tick?: number; start?: number; stop?: number; undo?: number; quiet?: number }>({});
  const pending = useRef<string | null>(null);

  const clear = (k: keyof typeof timers.current) => {
    const t = timers.current[k];
    if (t !== undefined) { window.clearTimeout(t); window.clearInterval(t); timers.current[k] = undefined; }
  };
  const drop = useCallback(() => {
    const r = rec.current;
    rec.current = null;
    if (r) { r.onstart = r.onresult = r.onerror = r.onend = null; try { r.abort(); } catch { /* already ended */ } }
    clear("tick"); clear("start"); clear("stop"); clear("quiet");
  }, []);

  useEffect(() => () => {
    drop();
    clear("undo");
    const t = pending.current;  // leaving the screen inside the undo window: keep the words, never send them
    pending.current = null;
    if (t) cb.current.stash?.(t);
  }, [drop]);

  const toKeyboard = useCallback((hard: boolean) => {
    if (hard) broken.current = true;
    listening.current = false;
    capturing.current = false;
    drop();
    setPhase("idle");
    setWords("");
    setNote(KEYBOARD_MIC);
    cb.current.focusText();
  }, [drop]);

  const finish = useCallback(() => {
    const text = heard.current.trim();
    drop();
    listening.current = false;
    capturing.current = false;
    if (!text) { setPhase("idle"); setWords(""); setNote("Didn't catch that. Tap the mic and speak."); return; }
    if (ctxNow.current !== ctxAt.current) {  // another conversation opened while listening: never send, words to the box
      setPhase("idle"); setWords(""); cb.current.undo(text); return;
    }
    pending.current = text;
    setWords(text);
    setPhase("pending");
    setLeft(1);
    const end = Date.now() + UNDO_MS;
    timers.current.undo = window.setInterval(() => {
      const ms = end - Date.now();
      if (ms > 0) { setLeft(ms / UNDO_MS); return; }
      clear("undo");
      const t = pending.current;
      pending.current = null;
      setPhase("idle");
      setWords("");
      if (!t) return;
      if (ctxNow.current !== ctxAt.current) cb.current.undo(t);  // moved to another conversation: back to the box
      else cb.current.send(t, ctxAt.current);
    }, 100);
  }, [drop]);

  /** Stop listening now (a tap, the silence timer, the mic becoming unusable): keep what was heard, then the undo. */
  const release = useCallback(() => {
    if (!listening.current) return;
    listening.current = false;
    clear("quiet");
    const r = rec.current;
    if (!r) { finish(); return; }
    clear("start");
    try { r.stop(); } catch { finish(); return; }
    timers.current.stop = window.setTimeout(finish, STOP_GRACE_MS);  // onend normally comes first
  }, [finish]);

  /** (Re)arm the silence timer: 2.5 s after the last new words, or a longer wait for the first ones. */
  const quiet = useCallback(() => {
    clear("quiet");
    timers.current.quiet = window.setTimeout(release, heard.current.trim() ? SILENCE_MS : FIRST_WORDS_MS);
  }, [release]);

  const listen = useCallback((Ctor: RecognitionCtor) => {
    const r = new Ctor();
    r.lang = VOICE_LANG;
    r.continuous = true;
    r.interimResults = true;
    r.maxAlternatives = 1;
    r.onstart = () => { clear("start"); if (!timers.current.quiet) quiet(); };
    r.onresult = (e) => {
      let now = "";
      for (let i = 0; i < e.results.length; i++) now += e.results[i][0].transcript;
      const next = `${before.current}${before.current && now ? " " : ""}${now.trim()}`;
      if (next !== heard.current) { heard.current = next; setWords(next); if (listening.current) quiet(); }
    };
    r.onerror = (e) => {
      if (e.error === "aborted") return;
      if (e.error === "no-speech") return;  // onend follows; finish() words it
      toKeyboard(HARD.has(e.error));
    };
    r.onend = () => {
      if (rec.current !== r) return;
      if (listening.current && restarts.current < MAX_RESTARTS) {  // ended while still listening: carry on
        restarts.current += 1;
        before.current = heard.current;
        rec.current = null;
        listen(Ctor);
        return;
      }
      finish();
    };
    rec.current = r;
    try { r.start(); } catch { toKeyboard(false); }
  }, [finish, toKeyboard, quiet]);

  const press = useCallback(() => {
    if (disabled || phase === "pending" || listening.current || capturing.current) return;
    setNote(null);
    const Ctor = broken.current ? null : recognitionCtor();
    if (!Ctor) { toKeyboard(false); return; }  // focus happens inside the tap, so the phone keyboard opens
    listening.current = true;
    capturing.current = true;
    ctxAt.current = ctxNow.current;  // the words go to the conversation open now, or nowhere
    heard.current = "";
    before.current = "";
    restarts.current = 0;
    setWords("");
    setSeconds(0);
    setPhase("listening");
    const t0 = Date.now();
    timers.current.tick = window.setInterval(() => setSeconds(Math.floor((Date.now() - t0) / 1000)), 250);
    timers.current.start = window.setTimeout(() => toKeyboard(false), START_TIMEOUT_MS);
    listen(Ctor);
  }, [disabled, phase, listen, toKeyboard]);

  const doUndo = useCallback(() => {
    clear("undo");
    const t = pending.current;
    pending.current = null;
    setPhase("idle");
    setWords("");
    if (t) cb.current.undo(t);
  }, []);

  // Another conversation opened while listening, in the stop grace or in the undo window: cancel, words back to the box.
  useEffect(() => {
    if (context === ctxAt.current) return;
    if (pending.current !== null) { doUndo(); return; }
    if (!capturing.current) return;
    const text = heard.current.trim();
    drop();
    listening.current = false;
    capturing.current = false;
    setPhase("idle");
    setWords("");
    if (text) cb.current.undo(text);
  }, [context, doUndo, drop]);
  // The mic became unusable while listening (a send started, a reply began): stop as if tapped.
  useEffect(() => { if (disabled && listening.current) release(); }, [disabled, release]);

  return {
    phase, words, seconds, left, note, undo: doUndo,
    mic: {
      // One tap starts; a tap while listening stops at once. Where listening is not possible the tap still opens the
      // keyboard (the iPhone needs the focus inside a click).
      onClick: () => { if (listening.current) release(); else press(); },
      onContextMenu: (e) => e.preventDefault(),
      "aria-pressed": phase === "listening",
      "aria-label": phase === "listening" ? "Listening: tap to stop" : "Tap to talk",
      disabled: disabled || phase === "pending",
    },
  };
}

/** The line under the composer for each state. */
export function voiceHint(v: Voice): string {
  if (v.phase === "listening") return "Stops when you go quiet, or tap the mic. You get 3 seconds to undo.";
  return "Tap the mic to talk. It stops when you go quiet.";
}
