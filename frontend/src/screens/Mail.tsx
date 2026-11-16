// Mail (spec 14.5, Figma 45:4882 / 45:5015 / 45:5218): threads that need a reply from the owner, per account, VIPs first,
// then the oldest wait; a thread reader; "Draft a reply" and "No reply needed".
// Everything from an email (subjects, names, addresses, bodies, attachment names) is untrusted: it is rendered as
// React text only (never HTML, never a link: a URL shows as text), attachments are a name and a size (never fetched),
// and "Draft a reply" names only the thread id to the orchestrator, so the email's words never become the owner's own prompt.
import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, errorText, type Lead, type LeadCandidate, type MailAccount, type MailMessage, type MailThread, type NeedsReply } from "../api";
import { Empty, TrustChip } from "../components";
import { contactText, refusalText } from "../leadText";
import { readKey, writeKey } from "../personal";
import { Icon } from "../icons";
import { localClock, localDayWord } from "../localtime";
import { accountLetter, draftAsk, fileSize, waitAge } from "../mailText";
import type { DecisionLink } from "./Decisions";
import { orchName } from "../orchestrator.ts";

const isWide = () => typeof window !== "undefined" && window.matchMedia("(min-width: 901px)").matches;
const POLL_MS = 60_000;
const UNTRUSTED = () => `From email: read only. Links are not opened, and ${orchName()} treats the text as untrusted.`;


const sender = (m: { from_name: string | null; from_addr: string }) => m.from_name?.trim() || m.from_addr;

// "Not a lead" is remembered per person on this device, by the thread's opaque key (never an address or a name).
const NO_LEAD = "uacc-lead-no";
const readNoLead = (): string[] => { try { const v = JSON.parse(readKey("local", NO_LEAD) ?? "[]"); return Array.isArray(v) ? v.filter((x) => typeof x === "string") : []; } catch { return []; } };
const openLead = (id: string) => { location.hash = `leads?lead=${encodeURIComponent(id)}`; };

/** "Save as lead?" (Figma 114:13272 desktop, 114:13489 phone). The address and the venture come from the thread on the
 * server; the owner confirms the name, the company and a next step. Everything prefilled is mail-derived: UNKNOWN. */
function SaveAsLead({ thread, cand, onSaved, onNo }: {
  thread: MailThread; cand: LeadCandidate; onSaved: (l: Lead) => void; onNo: () => void;
}) {
  const other = [...thread.messages].reverse().find((m) => !m.from_me);
  const [name, setName] = useState(cand.name_hint ?? "");
  const [company, setCompany] = useState(cand.company_hint ?? "");
  const [step, setStep] = useState("");
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { setName(cand.name_hint ?? ""); setCompany(cand.company_hint ?? ""); setStep(""); setEditing(false); setError(null); },
    [thread.thread_key, cand.name_hint, cand.company_hint]);
  const venture = cand.venture.title;
  async function save() {
    setBusy(true); setError(null);
    try {
      const r = await api.post<{ lead: Lead }>("/api/v2/leads/from-mail", {
        account_id: thread.account_id, thread_key: thread.thread_key, name: name.trim(), company: company.trim(), next_step: step.trim() });
      onSaved(r.lead);
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) setError("This thread no longer offers a lead.");
      else if (e instanceof ApiError && (e.status === 409 || e.status === 422) && typeof e.detail === "string") setError(refusalText(e.detail));
      else setError(errorText(e, "Couldn't save the lead. Try again."));
      if (!isWide()) setEditing(true);
    } finally { setBusy(false); }
  }
  const who = name.trim() || other?.from_name?.trim() || "this person";
  const fields = (
    <div className="lead-strip-fields">
      <label className="lead-strip-f">Name<input value={name} maxLength={200} onChange={(e) => setName(e.target.value)} autoComplete="off" /></label>
      <label className="lead-strip-f">Company<input value={company} maxLength={400} onChange={(e) => setCompany(e.target.value)} autoComplete="off" /></label>
      <label className="lead-strip-f">Venture<span className="lead-strip-fixed" title="The venture comes from the account this thread is in">{venture}</span></label>
      <label className="lead-strip-f lead-strip-step">Next step<input value={step} maxLength={1000} onChange={(e) => setStep(e.target.value)}
        placeholder="One short line, no amounts" autoComplete="off" /></label>
      <span className="lead-strip-actions">
        <button type="button" className="primary" disabled={busy || !name.trim()} onClick={save}>Save as lead</button>
        <button type="button" className="link strong" disabled={busy} onClick={onNo}>Not a lead</button>
      </span>
    </div>
  );
  return (
    <section className="lead-strip" aria-label="Save as lead?">
      <div className="lead-strip-head">
        <Icon name="leads" size={20} />
        <div className="grow">
          <b>Save {who} as a lead?</b>
          <p className="small muted lead-wide-b">You wrote to them from {thread.account_address}, so this may be a {venture} lead. The name and
            company come from mail: UNKNOWN until you save.</p>
          <p className="small muted lead-narrow-b">{[company.trim(), venture, "from mail"].filter(Boolean).join(" · ")}</p>
        </div>
        <TrustChip label="UNKNOWN" />
      </div>
      <div className="lead-wide-b">{fields}</div>
      <div className="lead-narrow-b">
        {editing ? fields : (
          <span className="lead-strip-actions">
            <button type="button" className="primary" disabled={busy || !name.trim()} onClick={save}>Save as lead</button>
            <button type="button" className="lead-strip-edit" onClick={() => setEditing(true)}>Edit first</button>
            <button type="button" className="link strong" disabled={busy} onClick={onNo}>Not a lead</button>
          </span>
        )}
      </div>
      {error && <p className="vs-error" role="alert"><Icon name="alertSm" size={14} />{error}</p>}
    </section>
  );
}

/** After "Save as lead". */
const LeadSaved = ({ lead }: { lead: Lead }) => (
  <div className="lead-strip-done" role="status">
    <span className="grow">Saved as a{lead.venture ? ` ${lead.venture.title}` : ""} lead. Last contact comes from this thread now.</span>
    <button type="button" className="link strong" onClick={() => openLead(lead.id)}>Open</button>
  </div>
);

/** A thread whose person is already a lead (matched by address in the owner's own lead list). */
function IsLead({ lead }: { lead: Lead }) {
  return (
    <div className="lead-strip-known">
      <Icon name="leads" size={20} />
      <span className="grow"><b className="block">{lead.name} is a{lead.venture ? ` ${lead.venture.title}` : ""} lead</b>
        <span className="small muted lead-strip-known-line">{lead.last_contact ? `Last contact ${contactText(lead).toLowerCase()}` : "No contact yet"}
          {lead.last_contact && <TrustChip label={lead.last_contact.label} />}</span></span>
      <button type="button" className="link strong" onClick={() => openLead(lead.id)}>Open</button>
    </div>
  );
}
const when = (iso: string | null) => {
  if (!iso) return "";
  const d = localDayWord(iso, Date.now());
  return `${d === "today" ? "Today" : d === "yesterday" ? "Yesterday" : d}, ${localClock(iso)}`;
};

function Row({ t, active, lead, offered, onOpen, onDraft, onNoReply }: {
  t: NeedsReply; active: boolean; lead?: Lead; offered?: boolean; onOpen: () => void; onDraft: () => void; onNoReply: () => void;
}) {
  return (
    <li className={`mail-row${active ? " active" : ""}`}>
      <button className="mail-row-open" onClick={onOpen} aria-current={active}>
        <span className="mail-row-top">
          {t.vip && <Icon name="star" size={14} />}
          <span className="mail-from">{sender(t)}</span>
          {t.vip && <span className="vip-mark">VIP</span>}
          {lead ? <span className="pill pill-ok vault-pill"><i aria-hidden />Lead{lead.venture ? ` · ${lead.venture.title}` : ""}</span>
            : offered && <span className="pill lead-count-pill vault-pill"><i aria-hidden />Lead?</span>}
          <span className={`mail-age${t.vip ? " warn" : ""}`}>{waitAge(t.age_s)}</span>
        </span>
        <span className="mail-subject">{t.subject || "(no subject)"}</span>
        {t.snippet && <span className="mail-snippet">{t.snippet}</span>}
      </button>
      <span className="mail-row-actions">
        <button className="link strong" onClick={onDraft}>Draft a reply</button>
        <button className="link muted-link" onClick={onNoReply}>No reply needed</button>
      </span>
    </li>
  );
}

function Message({ m, open, onToggle }: { m: MailMessage; open: boolean; onToggle: () => void }) {
  const name = m.from_me ? "You" : sender(m);
  if (!open) {
    return (
      <button className="mail-msg collapsed" onClick={onToggle} aria-expanded={false}>
        <span className="mail-msg-head"><b className="grow">{name}</b><span className="muted small">{when(m.sent_at)}</span></span>
        <span className="mail-snippet">{(m.body_text ?? "").replace(/\s+/g, " ").trim() || "(no text)"}</span>
      </button>
    );
  }
  return (
    <article className="mail-msg">
      <button className="mail-msg-head plain" onClick={onToggle} aria-expanded={true}>
        <b className="grow">{name}</b><span className="muted small">{when(m.sent_at)}</span></button>
      <p className="mail-addrs small muted">
        {!m.from_me && <span className="block">{m.from_addr}</span>}
        <span>To: {m.to_addrs.join(", ") || "(none)"}{m.cc_addrs.length > 0 && ` · Cc: ${m.cc_addrs.join(", ")}`}</span>
      </p>
      {m.from_me_unconfirmed && <p className="small warn">Says it is from you, but your Sent folder has no copy of it.</p>}
      <div className="mail-body">{m.body_text || "(no text)"}</div>
      {m.attachments.length > 0 && (
        <div className="mail-atts">
          {m.attachments.map((a, i) => (
            <p key={i} className="mail-att"><Icon name="paperclip" size={16} /><span className="grow">{a.name || "(no name)"}</span>
              <span className="muted small">{fileSize(a.size)}</span></p>
          ))}
          <p className="muted small">Names and sizes only. Attachments are never downloaded or opened.</p>
        </div>
      )}
    </article>
  );
}

function Reader({ thread, accountLabel, vipAddr, isVip, busy, onBack, onDraft, onNoReply, onVip, leadStrip }: {
  thread: MailThread; accountLabel: string; vipAddr: string | null; isVip: boolean; busy: boolean;
  onBack: () => void; onDraft: () => void; onNoReply: (v: boolean) => void; onVip: () => void;
  /** Release 3.4: "Save as lead?", "already a lead" or "saved", above the messages. */
  leadStrip?: React.ReactNode;
}) {
  const last = thread.messages.length - 1;
  const [open, setOpen] = useState<Set<number>>(() => new Set([last]));
  useEffect(() => { setOpen(new Set([thread.messages.length - 1])); }, [thread.thread_key, thread.messages.length]);
  const n = thread.messages.length;
  return (
    <div className="mail-reader">
      <button className="link back mail-back" onClick={onBack}>← Mail</button>
      <p className="mail-reader-acct narrow-only-block muted small">{accountLabel}</p>
      <div className="mail-reader-head">
        <div className="grow">
          <h2 className="mail-reader-subject">{thread.subject || "(no subject)"}</h2>
          <p className="muted small mail-reader-meta">{isVip && <Icon name="star" size={14} />}
            {isVip ? "VIP · " : ""}in {thread.account_address} · {n} message{n === 1 ? "" : "s"}</p>
        </div>
        {vipAddr && <button className={`vip-toggle${isVip ? " on" : ""}`} aria-pressed={isVip} disabled={busy} onClick={onVip}
          title={isVip ? `Remove ${vipAddr} from VIPs` : `Mark ${vipAddr} as a VIP`}>
          <Icon name="star" size={14} />VIP</button>}
      </div>
      <p className="mail-untrusted"><Icon name="shield" size={16} /><span>{UNTRUSTED()}</span></p>
      {leadStrip}
      {thread.messages.map((m, i) => (
        <Message key={m.id} m={m} open={open.has(i)}
          onToggle={() => setOpen((s) => { const x = new Set(s); if (x.has(i)) x.delete(i); else x.add(i); return x; })} />
      ))}
      <div className="mail-reader-actions">
        <button className="primary big" onClick={onDraft}>Draft a reply</button>
        {thread.no_reply_needed
          ? <button className="big r3-secondary" disabled={busy} onClick={() => onNoReply(false)}>Needs a reply after all</button>
          : <button className="big r3-secondary" disabled={busy} onClick={() => onNoReply(true)}>No reply needed</button>}
      </div>
      <p className="muted small">Draft a reply asks {orchName()} to read this thread and save a draft. Nothing is sent until you tap Send on its card.</p>
      {leadStrip !== undefined && <p className="muted small">“Save as lead?” shows only for a thread with an outside person you wrote to from a venture
        account, and only until you save it or tap Not a lead. Nothing is saved without your tap.</p>}
    </div>
  );
}

export default function Mail({ openOrch, openVips, openMore, focusThread, clearFocus }: {
  openOrch: (link: DecisionLink) => void; openVips: () => void; openMore?: () => void;
  focusThread?: string | null; clearFocus?: () => void;
}) {
  const [enabled, setEnabled] = useState(true);
  const [accounts, setAccounts] = useState<MailAccount[] | null>(null);
  const [items, setItems] = useState<NeedsReply[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [sel, setSel] = useState<string | null>(null);
  const [thread, setThread] = useState<MailThread | null>(null);
  const [vips, setVips] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ text: string; undo?: () => void } | null>(null);
  const selRef = useRef<string | null>(null);
  // Release 3.4: the owner's leads (to mark threads whose person is a lead), threads seen offering one, saved ones.
  const [leads, setLeads] = useState<Lead[]>([]);
  const [offered, setOffered] = useState<Set<string>>(new Set());
  const [savedLead, setSavedLead] = useState<Record<string, Lead>>({});
  const [noLead, setNoLead] = useState<string[]>(readNoLead);
  const loadLeads = useCallback(() => api.get<{ leads: Lead[] }>("/api/v2/leads").then((r) => setLeads(r.leads)).catch(() => { /* no marks */ }), []);
  useEffect(() => { selRef.current = sel; });

  const load = useCallback(async () => {
    try {
      const [a, n] = await Promise.all([
        api.get<{ enabled: boolean; data: MailAccount[] }>("/api/v2/mail/accounts"),
        api.get<{ enabled: boolean; data: NeedsReply[] }>("/api/v2/mail/needs-reply"),
      ]);
      setEnabled(a.enabled); setAccounts(a.data); setItems(n.data); setError(null);
      return n.data;
    } catch (e) { setError(errorText(e, "Couldn't load your mail.")); return null; }
  }, []);
  const loadVips = useCallback(() => api.get<{ data: { address: string }[] }>("/api/v2/mail/vips")
    .then((r) => setVips(new Set(r.data.map((v) => v.address)))).catch(() => { /* VIP marks come from the list too */ }), []);

  const openThread = useCallback(async (key: string) => {
    setSel(key);
    setThread((t) => (t?.thread_key === key ? t : null));
    try {
      const t = await api.get<MailThread>(`/api/v2/mail/threads/${encodeURIComponent(key)}`);
      if (t.lead_candidate) setOffered((s) => (s.has(key) ? s : new Set(s).add(key)));
      if (selRef.current === key) setThread(t);
    }
    catch (e) { setError(errorText(e, "Couldn't open that thread. It may have been removed.")); setSel(null); }
  }, []);

  useEffect(() => {
    load().then((d) => { if (d && isWide() && !selRef.current && d[0]) openThread(d[0].thread_key); });
    loadVips();
    loadLeads();
    const t = window.setInterval(() => { if (!document.hidden) load(); }, POLL_MS);
    return () => window.clearInterval(t);
  }, [load, loadVips, loadLeads, openThread]);
  useEffect(() => {
    if (!focusThread) return;
    clearFocus?.();
    openThread(focusThread);
  }, [focusThread, clearFocus, openThread]);

  async function noReply(key: string, value: boolean) {
    setBusy(true); setNotice(null);
    try {
      await api.post(`/api/v2/mail/threads/${encodeURIComponent(key)}/no-reply`, { no_reply_needed: value });
      if (value) {
        setItems((xs) => xs.filter((x) => x.thread_key !== key));
        setNotice({ text: "Marked: no reply needed. It comes back if they write again.", undo: () => noReply(key, false) });
        if (sel === key && !isWide()) { setSel(null); setThread(null); }
      } else setNotice({ text: "Back on the list." });
      setThread((t) => (t?.thread_key === key ? { ...t, no_reply_needed: value } : t));
      await load();
    } catch (e) { setError(errorText(e, "Couldn't change that. Try again.")); } finally { setBusy(false); }
  }
  const draft = (key: string) => openOrch({ ask: draftAsk(key) });
  // Addresses compared trimmed and lower-cased on both sides (the server stores them lower-cased).
  const norm = (a: string | null | undefined) => (a ?? "").trim().toLowerCase();
  const leadOf = (addr: string | null | undefined) => (norm(addr) ? leads.find((l) => !l.pending && norm(l.email) === norm(addr)) : undefined);
  const notLead = (key: string) => {
    const next = [...noLead.filter((k) => k !== key), key].slice(-500);
    setNoLead(next); writeKey("local", NO_LEAD, JSON.stringify(next));
    setNotice({ text: "Not a lead. The strip won't come back for this thread." });
  };

  // The VIP toggle marks the person waiting for the reply: the newest message not from the owner.
  const other = thread ? [...thread.messages].reverse().find((m) => !m.from_me) : undefined;
  const vipAddr = other?.from_addr ?? null;
  const isVip = vipAddr ? vips.has(vipAddr.toLowerCase()) || Boolean(other?.vip) : false;
  async function toggleVip() {
    if (!vipAddr) return;
    setBusy(true);
    try {
      const r = isVip ? await api.del<{ data: { address: string }[] }>("/api/v2/mail/vips", { address: vipAddr })
        : await api.post<{ data: { address: string }[] }>("/api/v2/mail/vips", { address: vipAddr });
      setVips(new Set(r.data.map((v) => v.address)));
      if (thread) setThread({ ...thread, messages: thread.messages.map((m) => (m.from_addr === vipAddr ? { ...m, vip: !isVip } : m)) });
      await load();
    } catch (e) { setError(errorText(e, "Couldn't change the VIP list.")); } finally { setBusy(false); }
  }

  // Groups in account order (accounts with nothing waiting still show, with 0).
  const groups = (accounts ?? []).map((a) => ({ a, rows: items.filter((x) => x.account_id === a.id) }));
  const total = items.length;
  const acct = (id: string) => accounts?.find((a) => a.id === id);
  const accountLabel = (a?: MailAccount) => (a ? `${a.address}` : "");

  const list = (
    <div className="split-list mail-list">
      <p className="move-label mail-list-head wide-only">Needs reply · {total}</p>
      {groups.map(({ a, rows }) => (
        <section key={a.id} className="mail-group" aria-label={a.address}>
          <div className="mail-acct-head">
            <span className="acct-badge">{accountLetter(a.address)}</span>
            <span className="grow"><b className="block">{a.address}</b><span className="muted tiny">{a.provider_label}
              {a.last_error ? " · sync problem" : ""}</span></span>
            <span className="count-pill">{rows.length}</span>
          </div>
          {a.last_error && <p className="small note-error mail-acct-err">Couldn't check this mailbox: {a.last_error}</p>}
          <ul className="mail-rows">
            {rows.map((t) => <Row key={t.thread_key} t={t} active={sel === t.thread_key} lead={leadOf(t.from_addr)}
              offered={offered.has(t.thread_key) && !noLead.includes(t.thread_key) && !savedLead[t.thread_key]} onOpen={() => openThread(t.thread_key)}
              onDraft={() => draft(t.thread_key)} onNoReply={() => noReply(t.thread_key, true)} />)}
          </ul>
          {!rows.length && <p className="small muted mail-none">Nothing waiting{a.last_sync_at ? "" : ": not checked yet"}.</p>}
        </section>
      ))}
      {accounts && !accounts.length && enabled && (
        <Empty>No mail accounts yet. Add one in Settings › Email. <button className="link strong" onClick={openVips}>Open Settings</button></Empty>
      )}
      <p className="small muted mail-foot">Shown when the last message is to you, from a person, and you have not replied. Checked every 10 minutes.</p>
    </div>
  );

  const selItem = items.find((x) => x.thread_key === sel);
  const known = thread ? leadOf(vipAddr) : undefined;
  const leadStrip = !thread ? undefined
    : savedLead[thread.thread_key] ? <LeadSaved lead={savedLead[thread.thread_key]} />
    : thread.lead_candidate && !noLead.includes(thread.thread_key)
      ? <SaveAsLead thread={thread} cand={thread.lead_candidate} onNo={() => notLead(thread.thread_key)}
        onSaved={(l) => { setSavedLead((m) => ({ ...m, [thread.thread_key]: l })); loadLeads(); }} />
      : known ? <IsLead lead={known} /> : undefined;
  return (
    <section className="mail">
      <header className="dec-head mail-head">
        {/* Phone: Mail is reached from More, so the frame's back button returns there. */}
        {openMore && <button className="mail-more-back narrow-only-flex" aria-label="Back to More" onClick={openMore}>
          <Icon name="back" size={18} /></button>}
        <div className="grow">
          <h1>Mail</h1>
          <p className="muted small"><span className="narrow-only-inline">Needs reply · {total} thread{total === 1 ? "" : "s"} in {accounts?.length ?? 0} account{accounts?.length === 1 ? "" : "s"}</span>
            <span className="wide-only">Threads that need a reply from you, per account. VIPs first. Checked every 10 minutes.</span></p>
        </div>
        <button className="wide-only-flex" onClick={openVips}>VIP senders</button>
      </header>
      {!enabled && <p className="note note-warn" role="status">Email is turned off on this server. It needs UACC_EMAIL_ENABLED=true.</p>}
      {error && <p className="note note-error" role="alert">{error}</p>}
      {notice && <p className="note small" role="status">{notice.text}
        {notice.undo && <> <button className="link strong" onClick={() => { const u = notice.undo!; setNotice(null); u(); }}>Undo</button></>}</p>}
      <div className={`split mail-split${sel ? " has-detail" : ""}`}>
        {list}
        <div className="split-detail mail-detail-pane">
          {sel && thread && <Reader thread={thread} accountLabel={accountLabel(acct(thread.account_id) ?? (selItem ? acct(selItem.account_id) : undefined))}
            vipAddr={vipAddr} isVip={isVip} busy={busy}
            onBack={() => { setSel(null); setThread(null); }} onDraft={() => draft(thread.thread_key)}
            onNoReply={(v) => noReply(thread.thread_key, v)} onVip={toggleVip} leadStrip={leadStrip} />}
          {sel && !thread && <p className="muted small">Opening…</p>}
          {!sel && <Empty>Pick a thread to read it.</Empty>}
        </div>
      </div>
    </section>
  );
}
