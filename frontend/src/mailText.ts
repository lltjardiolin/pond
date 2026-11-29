// Pure helpers for the Mail tab and Settings (Notifications, Email, Automations), kept apart from components so
// `npm run check` can test them. Mail text is untrusted: nothing here turns it into markup or links.
import { localDay, localDaysAhead, localNoon, localOffsetMs, localTime } from "./localtime.ts";

/** "412 KB", "1.2 MB", "38 bytes". */
export function fileSize(bytes: number): string {
  const b = Math.max(0, Math.round(bytes || 0));
  if (b < 1024) return `${b} bytes`;
  if (b < 1024 * 1024) return `${Math.round(b / 1024)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
}

/** "1 day", "3 days", "5h", "20m": how long a thread has waited (the Mail list's wording). */
export function waitAge(seconds: number): string {
  const s = Math.max(0, seconds);
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m`;
  if (s < 86400) return `${Math.round(s / 3600)}h`;
  const d = Math.floor(s / 86400);
  return d === 1 ? "1 day" : `${d} days`;
}

/** The domain's first letter, upper case, for the account badge ("owner@globex.example.com" -> "G"). */
export function accountLetter(address: string): string {
  const domain = address.split("@")[1] ?? address;
  return (domain.match(/[a-z0-9]/i)?.[0] ?? "?").toUpperCase();
}

/** The VAPID key from GET /push/key (base64url) as the bytes pushManager.subscribe wants. */
export function keyBytes(b64url: string): Uint8Array<ArrayBuffer> {
  const pad = "=".repeat((4 - (b64url.length % 4)) % 4);
  const raw = atob((b64url + pad).replace(/-/g, "+").replace(/_/g, "/"));
  const out = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

/** Same bytes? (an existing subscription made with another server key must be replaced). */
export function sameKey(a: ArrayBuffer | null | undefined, b: Uint8Array): boolean {
  if (!a) return false;
  const x = new Uint8Array(a);
  return x.length === b.length && x.every((v, i) => v === b[i]);
}

/** "Android · Chrome app", "iPhone · Home Screen app", "Mac · Safari" from the user agent (a label only). */
export function deviceLabel(ua: string, standalone: boolean): string {
  const os = /Android/i.test(ua) ? "Android" : /iPhone|iPod/i.test(ua) ? "iPhone" : /iPad/i.test(ua) ? "iPad"
    : /Macintosh/i.test(ua) ? "Mac" : /Windows/i.test(ua) ? "Windows" : /Linux/i.test(ua) ? "Linux" : "This device";
  const browser = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome"
    : /Safari\//.test(ua) ? "Safari" : "browser";
  if (standalone) return `${os} · ${os === "iPhone" || os === "iPad" ? "Home Screen" : browser} app`;
  return `${os} · ${browser}`;
}

/** How each provider signs in (spec 14.5). */
export function passwordNote(provider: string): string {
  switch (provider) {
    case "gmail": return "Gmail needs 2-step verification and an app password (Google Account › Security › App passwords).";
    case "google_workspace": return "Google Workspace needs 2-step verification and an app password, and your Workspace admin must allow app passwords.";
    case "hostinger": return "Hostinger uses the mailbox password (the one you sign in to webmail with).";
    case "bluehost": return "Bluehost uses the mailbox password (the one you sign in to webmail with).";
    case "microsoft": return "Microsoft 365 / Outlook needs an app password, if your company allows them.";
    default: return "Use the password (or app password) your provider gives for IMAP and SMTP.";
  }
}
export const passwordLabel = (provider: string) =>
  provider === "hostinger" || provider === "bluehost" ? "Mailbox password" : provider === "other" ? "Password" : "App password";

/** "imap.hostinger.com 993 and smtp.hostinger.com 465" with Bluehost's {domain} filled from the address. */
export function presetHosts(p: { imap_host: string | null; imap_port: number | null; smtp_host: string | null; smtp_port: number | null },
  address: string): string | null {
  if (!p.imap_host || !p.smtp_host) return null;
  const domain = address.split("@")[1] || "yourdomain";
  const fill = (h: string) => h.replace("{domain}", domain);
  return `${fill(p.imap_host)} ${p.imap_port} and ${fill(p.smtp_host)} ${p.smtp_port}`;
}

/** "Every day 07:00 · next Wed 07:00" / "· next today 18:00", from the last run and local now. */
export function nextRun(at: string, cutoff: string, lastRunDate: string | null, paused: boolean, now: number): string {
  if (paused) return `Every day ${at} · paused`;
  const today = new Date(now + localOffsetMs()).toISOString().slice(0, 10);
  const nowHm = localTime(now);
  const ranToday = lastRunDate === today;
  if (!ranToday && nowHm < at) return `Every day ${at} · next today ${at}`;
  if (!ranToday && nowHm < cutoff) return `Every day ${at} · runs within a minute`;
  const tomorrow = now + 86400_000;
  return `Every day ${at} · next ${localDay(tomorrow).split(" ")[0]} ${at}`;
}

const RUN_WORD: Record<string, string> = {
  ok: "done", skipped: "skipped", failed: "failed", missed: "missed (not run before the cutoff)",
  interrupted: "interrupted", running: "running now",
};
/** "Last run today: done" / "Last run Mon 9 Nov: missed (not run before the cutoff)". */
export function lastRunLine(run: { run_date: string; status: string } | null, now: number): string {
  if (!run) return "Not run yet";
  const day = localNoon(run.run_date);
  const d = localDaysAhead(day, now);
  const when = d === 0 ? "today" : d === -1 ? "yesterday" : localDay(day);
  return `Last run ${when}: ${RUN_WORD[run.status] ?? run.status}`;
}

/** The question the orchestrator gets for "Draft a reply": the thread id only, never the email's words (the orchestrator reads the thread
 * itself with read_email, which marks the turn untrusted). */
export const draftAsk = (key: string) =>
  `Draft a reply to email thread E:${key}. Read the thread first, then save a draft for me to check. Don't send anything.`;
