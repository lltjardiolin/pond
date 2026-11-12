// Settings -> Notifications (spec 14.1, Figma 47:5749): phone push for this device, Send a test, quiet hours, what to
// push, and the "Mute 1 hour" state the notification's action sets. Push text is counts and kinds only.
import { useCallback, useEffect, useState } from "react";
import { api, ApiError, errorText, type PushPrefs } from "../api";
import { Icon } from "../icons";
import { localClock, localDayWord } from "../localtime";
import { deviceLabel } from "../mailText";
import { currentSubscription, PushRefused, pushSupported, turnOff, turnOn } from "../push";

const OFF_ON_SERVER = "Phone push is turned off on this server. It needs UACC_PUSH_ENABLED=true (see .env.example).";

/** The kinds from the approved design first, then the app's other notices (each can be turned off). */
const KINDS: { kind: string; label: string; sub: string }[] = [
  { kind: "card", label: "Cards waiting for you", sub: "Approvals, drafts and Send cards" },
  { kind: "agent_reply", label: "Agent replies", sub: "When an agent answers you" },
  { kind: "reminder", label: "Reminders due", sub: "Your own reminders" },
  { kind: "morning_plan", label: "Morning plan", sub: "07:00, ready to approve" },
  { kind: "evening_report", label: "Evening report", sub: "18:00 summary of the day" },
  { kind: "mail_vip", label: "VIP mail that needs a reply", sub: "Only says who's waiting, not the text" },
];
const OTHER_KINDS: { kind: string; label: string; sub: string }[] = [
  { kind: "completion_reported", label: "Task results", sub: "An agent reports a task done" },
  { kind: "review_required", label: "Reviews", sub: "A result waits for your check" },
  { kind: "failure", label: "Failures", sub: "Something did not go through" },
  { kind: "send_uncertain", label: "Unsure sends", sub: "A send that may or may not have gone out" },
  { kind: "connectivity_lost", label: "Agent offline", sub: "An agent stops answering" },
  { kind: "security", label: "Security", sub: "New passkeys, invites used, blocked sends" },
];

function Toggle({ on, label, disabled, onChange }: { on: boolean; label: string; disabled?: boolean; onChange: (v: boolean) => void }) {
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={label} disabled={disabled}
      className={`toggle${on ? " on" : ""}`} onClick={() => onChange(!on)}><span className="knob" /></button>
  );
}

/** "other": this browser holds a subscription, but the server has it for someone else (or another sign-in) — e.g.
 * the previous person signed out here. Turn on stays available and rebinds it to whoever is signed in now. */
type DeviceState = "unsupported" | "off" | "on" | "other" | "blocked";

export default function NotificationSettings() {
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [key, setKey] = useState<string | null>(null);
  const [prefs, setPrefs] = useState<PushPrefs | null>(null);
  const [device, setDevice] = useState<DeviceState>("off");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ text: string; error?: boolean } | null>(null);
  const [showOther, setShowOther] = useState(false);
  const standalone = typeof window !== "undefined" && window.matchMedia?.("(display-mode: standalone)").matches;
  const phone = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent);

  const readDevice = useCallback(async () => {
    if (!pushSupported()) { setDevice("unsupported"); return; }
    if (Notification.permission === "denied") { setDevice("blocked"); return; }
    try {
      const sub = await currentSubscription();
      if (!sub || Notification.permission !== "granted") { setDevice("off"); return; }
      // "On" only when the server holds this endpoint for the signed-in person on this device.
      const r = await api.get<{ mine: boolean }>(`/api/v2/push/subscription?endpoint=${encodeURIComponent(sub.endpoint)}`);
      setDevice(r.mine ? "on" : "other");
    } catch { setDevice("off"); }
  }, []);

  useEffect(() => {
    api.get<{ enabled: boolean; key: string | null }>("/api/v2/push/key")
      .then((k) => { setEnabled(k.enabled); setKey(k.key); })
      .catch((e) => setMsg({ text: errorText(e, "Couldn't read the push settings. Check the connection and open this screen again."), error: true }));
    api.get<PushPrefs>("/api/v2/push/prefs").then(setPrefs).catch(() => { /* shown as loading */ });
    readDevice();
  }, [readDevice]);

  async function run(fn: () => Promise<void>) {
    setMsg(null);
    setBusy(true);
    try { await fn(); } catch (e) {
      if (e instanceof ApiError && e.status === 409) setEnabled(false);  // the banner above says so
      else if (e instanceof PushRefused) setMsg({ text: e.message, error: true });
      else if (e instanceof ApiError) setMsg({ text: errorText(e, "Couldn't do that. Try again."), error: true });
      else setMsg({ text: "This browser could not set up push. On an iPhone, open the Home Screen app (iOS 16.4 or later).", error: true });
    } finally { setBusy(false); await readDevice(); }
  }

  const on = () => run(async () => {
    if (enabled === null) { setMsg({ text: "Couldn't read the push settings. Check the connection and open this screen again.", error: true }); return; }
    if (!enabled || !key) { setMsg({ text: OFF_ON_SERVER, error: true }); return; }
    await turnOn(key);
    setMsg({ text: "Push is on for this device. Send a test to check it arrives." });
  });
  const off = () => run(async () => {
    await turnOff();
    setMsg({ text: "Push is off for this device." });
  });
  const test = () => run(async () => {
    const r = await api.post<{ sent: number; failed: number }>("/api/v2/push/test");
    if (r.sent === 0 && r.failed === 0) setMsg({ text: "No device has push turned on for you yet. Tap Turn on first.", error: true });
    else if (r.failed > 0) setMsg({ text: `Sent to ${r.sent}, failed for ${r.failed}. If nothing arrives, check the notes below.`, error: r.sent === 0 });
    else setMsg({ text: `Test sent to ${r.sent} device${r.sent === 1 ? "" : "s"}. It should arrive in a few seconds.` });
  });

  async function savePrefs(change: Partial<Pick<PushPrefs, "quiet_start" | "quiet_end" | "kinds">>) {
    if (!prefs) return;
    const before = prefs;
    setPrefs({ ...prefs, ...change, kinds: { ...prefs.kinds, ...(change.kinds ?? {}) } });
    try { setPrefs(await api.put<PushPrefs>("/api/v2/push/prefs", change)); }
    catch (e) { setPrefs(before); setMsg({ text: errorText(e, "Couldn't save that. Try again."), error: true }); }
  }
  const mute = (minutes: number) => api.post<PushPrefs>("/api/v2/push/mute", { minutes }).then(setPrefs)
    .catch((e) => setMsg({ text: errorText(e, "Couldn't change the mute."), error: true }));

  const muted = prefs?.muted_until && Date.parse(prefs.muted_until) > Date.now() ? prefs.muted_until : null;
  const status = device === "on" ? (muted ? "Muted" : "On") : device === "blocked" ? "Blocked" : device === "unsupported" ? "Not here" : "Off";
  const kindRow = (k: { kind: string; label: string; sub: string }) => (
    <li key={k.kind} className="set-row">
      <div className="grow"><b>{k.label}</b><span className="muted small block">{k.sub}</span></div>
      <Toggle on={prefs?.kinds[k.kind] ?? true} label={k.label} disabled={!prefs}
        onChange={(v) => savePrefs({ kinds: { [k.kind]: v } })} />
    </li>
  );

  return (
    <div className="r3-settings">
      {enabled === false && <p className="note note-warn" role="status">{OFF_ON_SERVER}</p>}
      <div className="r3-card">
        <div className="r3-device">
          <span className="r3-icon-tile"><Icon name="bellPush" size={18} /></span>
          <div className="grow"><b>This {phone ? "phone" : "device"}</b>
            <span className="muted small block">{deviceLabel(navigator.userAgent, Boolean(standalone))}</span></div>
          <span className={`pill pill-${status === "On" ? "ok" : status === "Muted" || status === "Blocked" ? "warn" : "idle"}`}>{status}</span>
        </div>
        <div className="r3-actions">
          {device === "on"
            ? <button className="big" disabled={busy} onClick={off}>Turn off</button>
            : <button className="primary big" disabled={busy || enabled === false || device === "unsupported"} onClick={on}>Turn on</button>}
          <button className="big r3-secondary" disabled={busy || enabled === false} onClick={test}>Send a test</button>
        </div>
        {device === "other" && <p className="note small" role="status">This browser was set up for push by another sign-in. Tap
          Turn on to get your own pushes here instead.</p>}
        {msg && <p className={`note small${msg.error ? " note-error" : ""}`} role={msg.error ? "alert" : "status"}>{msg.text}</p>}
        {muted && (
          <p className="r3-note"><Icon name="alertNote" size={16} /><span className="grow">Muted until {localClock(muted)}
            {localDayWord(muted, Date.now()) === "today" ? "" : ` ${localDayWord(muted, Date.now())}`}. One summary push comes when it ends.</span>
            <button className="link strong" onClick={() => mute(0)}>Unmute</button></p>
        )}
        {device === "on" && !muted && (
          <p className="r3-mute small muted">Busy? <button className="link strong" onClick={() => mute(60)}>Mute 1 hour</button>
            {" "}(the same as the notification's own button).</p>
        )}
        <p className="r3-note"><Icon name="alertNote" size={16} /><span>Android: if nothing arrives, allow notifications for Chrome in
          Android Settings › Apps › Chrome › Notifications (or for the installed app, if you added it to the Home screen).</span></p>
        <p className="r3-note"><Icon name="alertNote" size={16} /><span>iPhone: push works only in the Home Screen app (Share › Add to
          Home Screen), iOS 16.4 or later.</span></p>
      </div>

      <div className="r3-card">
        <h3>Quiet hours</h3>
        <p className="muted small">Nothing is pushed then. One summary push when they end. local time.</p>
        <div className="r3-hours">
          <label className="r3-time"><Icon name="clockSm" size={16} />
            <input type="time" aria-label="Quiet hours start" value={prefs?.quiet_start ?? "21:00"} disabled={!prefs} step={60}
              onChange={(e) => { if (/^\d{2}:\d{2}$/.test(e.target.value)) savePrefs({ quiet_start: e.target.value }); }} /></label>
          <span className="muted small">to</span>
          <label className="r3-time"><Icon name="clockSm" size={16} />
            <input type="time" aria-label="Quiet hours end" value={prefs?.quiet_end ?? "06:30"} disabled={!prefs} step={60}
              onChange={(e) => { if (/^\d{2}:\d{2}$/.test(e.target.value)) savePrefs({ quiet_end: e.target.value }); }} /></label>
        </div>
        {prefs && prefs.quiet_start === prefs.quiet_end && <p className="small warn">Same start and end: no quiet hours.</p>}
      </div>

      <div className="r3-card">
        <h3>What to push</h3>
        <ul className="set-rows">{KINDS.map(kindRow)}</ul>
        <button className="link strong r3-more" aria-expanded={showOther} onClick={() => setShowOther((v) => !v)}>
          {showOther ? "Hide other notices" : "Other notices (task results, failures, security)"}</button>
        {showOther && <ul className="set-rows">{OTHER_KINDS.map(kindRow)}</ul>}
      </div>
      <p className="muted small r3-foot">Events in the same 2 minutes become one push, like "3 new: 2 agent replies, 1 card". Removing a
        device in Devices stops its pushes.</p>
    </div>
  );
}
