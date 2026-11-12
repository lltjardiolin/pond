// Settings -> Email (spec 14.5, Figma 47:5903): each person's mail accounts, Add account with a provider preset and a
// real Test connection before Save, Sync now, and the VIP senders. The password goes straight to the API: it is only
// in this form's memory until Save, never in browser storage, and it is cleared after every save attempt.
import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, errorText, type MailAccount, type MailPreset, type MailTest } from "../api";
import { ConfirmDialog } from "../ConfirmDialog";
import { Icon } from "../icons";
import { ago } from "../format";
import { localClock } from "../localtime";
import { accountLetter, passwordLabel, passwordNote, presetHosts } from "../mailText";
import { withStepUp } from "../passkey";

const MICROSOFT_WARNING = "Microsoft 365 / Outlook: many companies turn off app passwords. If the test is refused, your IT admin has to allow it. The app can't fix that.";
const SYNC_POLL_MS = 3000;
const SYNC_POLL_FOR_MS = 120_000;

interface Form { address: string; provider: string; imap_host: string; imap_port: string; smtp_host: string; smtp_port: string; smtp_security: string }
const EMPTY: Form = { address: "", provider: "gmail", imap_host: "", imap_port: "993", smtp_host: "", smtp_port: "465", smtp_security: "ssl" };

/** The API body for the form (hosts only for Other: presets fill their own on the server). */
function bodyOf(f: Form, password: string) {
  const b: Record<string, unknown> = { address: f.address.trim(), provider: f.provider, password };
  if (f.provider === "other") {
    Object.assign(b, { imap_host: f.imap_host.trim(), imap_port: Number(f.imap_port), smtp_host: f.smtp_host.trim(),
      smtp_port: Number(f.smtp_port), smtp_security: f.smtp_security });
  }
  return b;
}

function AccountRow({ a, onChanged, onRemoved }: { a: MailAccount; onChanged: () => void; onRemoved: () => void }) {
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<{ text: string; error?: boolean } | null>(null);
  const [confirm, setConfirm] = useState(false);
  const alive = useRef(true);
  useEffect(() => () => { alive.current = false; }, []);

  const status = a.last_error ? { text: "Problem", cls: "bad" } : a.last_sync_at ? { text: "Connected", cls: "ok" } : { text: "Not checked yet", cls: "idle" };
  const sub = `${a.provider_label} · ${a.last_sync_at ? `checked ${ago(a.last_sync_at)}` : "not checked yet"}`;

  async function sync() {
    setMsg(null); setBusy("sync");
    try {
      const before = { at: a.last_sync_at, err: a.last_error };
      await api.post(`/api/v2/mail/accounts/${encodeURIComponent(a.id)}/sync`);
      setMsg({ text: "Checking the mailbox…" });
      // 202: the sync runs on the server; its result shows up as last_sync_at / last_error.
      const until = Date.now() + SYNC_POLL_FOR_MS;
      while (alive.current && Date.now() < until) {
        await new Promise((r) => setTimeout(r, SYNC_POLL_MS));
        const r = await api.get<{ data: MailAccount[] }>("/api/v2/mail/accounts");
        const now = r.data.find((x) => x.id === a.id);
        if (!now) break;
        if (now.last_sync_at !== before.at || now.last_error !== before.err) {
          if (alive.current) setMsg(now.last_error ? { text: `Sync failed: ${now.last_error}`, error: true } : { text: "Mailbox checked." });
          break;
        }
      }
      onChanged();
    } catch (e) { setMsg({ text: errorText(e, "Couldn't start a sync."), error: true }); } finally { if (alive.current) setBusy(null); }
  }
  async function test() {
    setMsg(null); setBusy("test");
    try {
      const r = await api.post<MailTest>("/api/v2/mail/accounts/test", { account_id: a.id });
      setMsg(r.imap === "ok" && r.smtp === "ok" ? { text: `Reading (IMAP) OK · Sending (SMTP) OK · ${localClock(Date.now())}` }
        : { text: [r.imap === "ok" ? "Reading (IMAP) OK" : `Reading (IMAP): ${r.imap_detail ?? "failed"}`,
          r.smtp === "ok" ? "Sending (SMTP) OK" : `Sending (SMTP): ${r.smtp_detail ?? "failed"}`, r.note].filter(Boolean).join(" · "), error: true });
    } catch (e) { setMsg({ text: errorText(e, "Couldn't test the account."), error: true }); } finally { setBusy(null); }
  }
  async function remove() {
    setConfirm(false); setMsg(null); setBusy("remove");
    try { await withStepUp(() => api.del(`/api/v2/mail/accounts/${encodeURIComponent(a.id)}`)); onRemoved(); }
    catch (e) { setMsg({ text: errorText(e, "Couldn't remove the account."), error: true }); setBusy(null); }
  }

  return (
    <li className="mail-acct">
      <div className="mail-acct-top">
        <span className="acct-badge lg">{accountLetter(a.address)}</span>
        <div className="grow mail-acct-text"><b>{a.address}</b><span className="muted small block">{sub}</span></div>
        <span className={`pill pill-${status.cls}`}>{status.text}</span>
      </div>
      {a.last_error && <p className="small note-error mail-acct-err">{a.last_error}</p>}
      <div className="mail-acct-tools">
        <button className="link strong" disabled={busy !== null} onClick={sync}>{busy === "sync" ? "Syncing…" : "Sync now"}</button>
        <button className="link strong" disabled={busy !== null} onClick={test}>{busy === "test" ? "Testing…" : "Test connection"}</button>
        <button className="link danger" disabled={busy !== null} onClick={() => setConfirm(true)}>Remove</button>
      </div>
      {msg && <p className={`small${msg.error ? " note-error" : " ok-text"}`} role={msg.error ? "alert" : "status"}>{msg.text}</p>}
      {confirm && <ConfirmDialog title={`Remove ${a.address}?`} danger confirm="Remove account" cancel="Keep it"
        body="Its stored mail, threads and contacts are deleted from the app. The mailbox itself is not touched. Asks for your passkey."
        onClose={() => setConfirm(false)} onConfirm={remove} />}
    </li>
  );
}

function AddAccount({ presets, onAdded }: { presets: MailPreset[]; onAdded: (a: MailAccount) => void }) {
  const [form, setForm] = useState<Form>(EMPTY);
  const [password, setPassword] = useState("");
  // Each password edit gets a new number, so a test only counts for the exact settings and password it checked.
  const [pwVersion, setPwVersion] = useState(0);
  const [tested, setTested] = useState<{ fp: string; result: MailTest; at: number } | null>(null);
  const [busy, setBusy] = useState<"test" | "save" | null>(null);
  const [msg, setMsg] = useState<{ text: string; error?: boolean } | null>(null);

  const preset = presets.find((p) => p.provider === form.provider);
  const fp = JSON.stringify([form.address.trim().toLowerCase(), form.provider,
    ...(form.provider === "other" ? [form.imap_host, form.imap_port, form.smtp_host, form.smtp_port, form.smtp_security] : []), pwVersion]);
  const passed = tested !== null && tested.fp === fp && tested.result.imap === "ok" && tested.result.smtp === "ok";
  const complete = /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(form.address.trim()) && password.trim().length > 0
    && (form.provider !== "other" || (form.imap_host.trim() && form.smtp_host.trim() && Number(form.imap_port) > 0 && Number(form.smtp_port) > 0));
  const set = (k: keyof Form, v: string) => setForm((f) => ({ ...f, [k]: v }));

  async function test() {
    setMsg(null); setBusy("test");
    const at = fp;
    try {
      const result = await withStepUp(() => api.post<MailTest>("/api/v2/mail/accounts/test", bodyOf(form, password)));
      setTested({ fp: at, result, at: Date.now() });
    } catch (e) {
      setTested(null);
      if (e instanceof Error && e.name === "NotAllowedError") setMsg({ text: "Passkey check cancelled. Nothing was tested.", error: true });
      else setMsg({ text: errorText(e, "Couldn't run the test. Try again."), error: true });
    } finally { setBusy(null); }
  }
  async function save() {
    if (!passed) return;
    setMsg(null); setBusy("save");
    const body = bodyOf(form, password);
    setPassword(""); setPwVersion((v) => v + 1);  // cleared at once: the password lives only in this request
    try {
      const a = await withStepUp(() => api.post<MailAccount>("/api/v2/mail/accounts", body));
      setForm(EMPTY); setTested(null);
      setMsg({ text: `${a.address} added. Checking the mailbox now; the Mail tab fills in when it is done.` });
      onAdded(a);
    } catch (e) {
      setTested(null);
      // The password was cleared before the request, so any retry needs it typed (and tested) again.
      if (e instanceof Error && e.name === "NotAllowedError") {
        setMsg({ text: "Passkey check cancelled. Nothing was saved; type the password again and test it.", error: true });
      } else if (e instanceof ApiError && e.status === 409 && /already added/i.test(errorText(e, ""))) {
        setForm(EMPTY);
        setMsg({ text: `${body.address as string} is already added. Nothing changed.`, error: true });
      } else {
        setMsg({ text: `${errorText(e, "Couldn't save the account.")} Nothing was saved; type the password again to retry.`, error: true });
      }
    } finally { setBusy(null); }
  }

  const r = tested?.fp === fp ? tested.result : null;
  const hosts = preset ? presetHosts(preset, form.address) : null;
  return (
    <form className="r3-card add-acct" onSubmit={(e) => { e.preventDefault(); if (passed) save(); else if (complete) test(); }}>
      <h3>Add account</h3>
      <label>Email address
        <input type="email" value={form.address} maxLength={254} autoComplete="off" spellCheck={false} placeholder="name@company.example"
          onChange={(e) => set("address", e.target.value)} /></label>
      <div className="field">
        <span className="field-label">Provider</span>
        <div className="preset-chips" role="radiogroup" aria-label="Provider">
          {presets.map((p) => (
            <button type="button" key={p.provider} role="radio" aria-checked={form.provider === p.provider}
              className={`preset-chip${form.provider === p.provider ? " on" : ""}`} onClick={() => set("provider", p.provider)}>
              {form.provider === p.provider && <Icon name="checkGold" size={14} />}{p.label}</button>
          ))}
        </div>
        <p className="muted small field-hint">{form.provider === "other"
          ? "Other: type the IMAP and SMTP host and port your provider gives."
          : `${preset?.label ?? "This provider"}: ${hosts ?? "hosts"}, filled in for you. Other asks for IMAP and SMTP host and port.`}</p>
      </div>
      {form.provider === "other" && (
        <div className="host-grid">
          <label>IMAP host<input value={form.imap_host} maxLength={253} autoComplete="off" spellCheck={false} placeholder="imap.example.com"
            onChange={(e) => set("imap_host", e.target.value)} /></label>
          <label>Port<input inputMode="numeric" value={form.imap_port} maxLength={5} onChange={(e) => set("imap_port", e.target.value.replace(/\D/g, ""))} /></label>
          <label>SMTP host<input value={form.smtp_host} maxLength={253} autoComplete="off" spellCheck={false} placeholder="smtp.example.com"
            onChange={(e) => set("smtp_host", e.target.value)} /></label>
          <label>Port<input inputMode="numeric" value={form.smtp_port} maxLength={5}
            onChange={(e) => { const v = e.target.value.replace(/\D/g, ""); setForm((f) => ({ ...f, smtp_port: v, smtp_security: v === "587" || v === "25" || v === "2525" ? "starttls" : "ssl" })); }} /></label>
          <label className="span-2">SMTP security
            <select value={form.smtp_security} onChange={(e) => set("smtp_security", e.target.value)}>
              <option value="ssl">SSL/TLS (usually port 465)</option><option value="starttls">STARTTLS (usually port 587)</option>
            </select></label>
        </div>
      )}
      <label>{passwordLabel(form.provider)}
        <span className="pw-field"><Icon name="lockField" size={16} />
          <input type="password" value={password} autoComplete="new-password" spellCheck={false} maxLength={512}
            name="uacc-mail-secret" aria-describedby="pw-hint"
            onChange={(e) => { setPassword(e.target.value); setPwVersion((v) => v + 1); }} /></span></label>
      <p id="pw-hint" className="muted small field-hint">{passwordNote(form.provider)} Goes straight to the vault. It is never shown again.</p>
      {r && (r.imap === "ok" && r.smtp === "ok"
        ? <p className="test-ok" role="status"><Icon name="checkGreen" size={16} />Reading (IMAP) OK · Sending (SMTP) OK · {localClock(tested!.at)}</p>
        : <div className="test-bad" role="alert">
            <p><b>Reading (IMAP):</b> {r.imap === "ok" ? "OK" : r.imap_detail ?? "failed"}</p>
            <p><b>Sending (SMTP):</b> {r.smtp === "ok" ? "OK" : r.smtp_detail ?? "failed"}</p>
            {r.note && <p>{r.note}</p>}
          </div>)}
      {tested && tested.fp !== fp && <p className="small muted">The settings changed since the last test. Test again before saving.</p>}
      {msg && <p className={`note small${msg.error ? " note-error" : ""}`} role={msg.error ? "alert" : "status"}>{msg.text}</p>}
      <div className="r3-actions">
        <button type="button" className="big r3-secondary grow" disabled={busy !== null || !complete} onClick={test}>
          {busy === "test" ? "Testing…" : "Test connection"}</button>
        <button type="button" className="primary big r3-save" disabled={busy !== null || !passed} onClick={save}
          title={passed ? undefined : "Save is available after a passing Test connection"}>{busy === "save" ? "Saving…" : "Save"}</button>
      </div>
      <p className="muted small">Test connection and Save ask for your passkey. Save works only after a passing test of these exact settings.</p>
    </form>
  );
}

function Vips() {
  const [vips, setVips] = useState<string[]>([]);
  const [editing, setEditing] = useState(false);
  const [addr, setAddr] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const load = useCallback(() => api.get<{ data: { address: string }[] }>("/api/v2/mail/vips")
    .then((r) => setVips(r.data.map((v) => v.address))).catch(() => { /* empty list */ }), []);
  useEffect(() => { load(); }, [load]);
  const change = async (fn: () => Promise<{ data: { address: string }[] }>) => {
    setErr(null);
    try { setVips((await fn()).data.map((v) => v.address)); setAddr(""); } catch (e) { setErr(errorText(e, "Couldn't change the VIP list.")); }
  };
  return (
    <div className="r3-card" id="vip-senders">
      <h3>VIP senders</h3>
      <p className="muted small">They come first in Mail, and a VIP mail that needs a reply sends a push.</p>
      {!editing && (
        <p className="vip-line"><Icon name="star" size={14} /><span className="grow">{vips.length ? vips.join(", ") : "No VIPs yet. Mark one in a thread, or add an address here."}</span>
          <button className="link strong" onClick={() => setEditing(true)}>Edit</button></p>
      )}
      {editing && <>
        <ul className="vip-list">{vips.map((v) => (
          <li key={v}><Icon name="star" size={14} /><span className="grow">{v}</span>
            <button className="link danger" onClick={() => change(() => api.del("/api/v2/mail/vips", { address: v }))}>Remove</button></li>
        ))}</ul>
        <form className="row" onSubmit={(e) => { e.preventDefault(); if (addr.trim()) change(() => api.post("/api/v2/mail/vips", { address: addr.trim() })); }}>
          <input type="email" aria-label="VIP address" placeholder="name@company.example" value={addr} maxLength={254} onChange={(e) => setAddr(e.target.value)} />
          <button disabled={!addr.trim()}>Add</button>
          <button type="button" className="link strong vip-done" onClick={() => setEditing(false)}>Done</button>
        </form>
      </>}
      {err && <p className="small note-error" role="alert">{err}</p>}
    </div>
  );
}

export default function MailSettings() {
  const [data, setData] = useState<{ enabled: boolean; data: MailAccount[]; presets: MailPreset[] } | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const load = useCallback(() => api.get<{ enabled: boolean; data: MailAccount[]; presets: MailPreset[] }>("/api/v2/mail/accounts")
    .then((r) => { setData(r); setErr(null); }).catch((e) => setErr(errorText(e, "Couldn't load your mail accounts."))), []);
  useEffect(() => { load(); }, [load]);

  const added = (a: MailAccount) => {
    setNotice(null);
    load();
    // Fill the Mail tab straight away (the scheduled sync runs every 10 minutes).
    api.post(`/api/v2/mail/accounts/${encodeURIComponent(a.id)}/sync`).catch((e) => {
      setNotice(e instanceof ApiError && e.status === 429
        ? `${a.address} added. Its first check starts within a few minutes (or tap Sync now in a moment).`
        : errorText(e, "Added, but the first sync did not start. Use Sync now."));
    }).finally(() => setTimeout(load, 8000));
  };

  return (
    <div className="r3-settings">
      {err && <p className="note note-error" role="alert">{err}</p>}
      {notice && <p className="note note-warn" role="status">{notice}</p>}
      {data && !data.enabled && <p className="note note-warn" role="status">Email is turned off on this server. It needs
        UACC_EMAIL_ENABLED=true (see .env.example). Saved accounts can still be removed.</p>}
      {data && <ul className="mail-accts">{data.data.map((a) => <AccountRow key={a.id} a={a} onChanged={load} onRemoved={load} />)}</ul>}
      {data && data.enabled && <AddAccount presets={data.presets} onAdded={added} />}
      <p className="r3-warn"><Icon name="alertWarn" size={16} /><span>{MICROSOFT_WARNING}</span></p>
      <Vips />
    </div>
  );
}
