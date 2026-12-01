// Focused check for release 3's pure helpers: `node scripts/check-release3.ts` (Node 24 strips the types).
import assert from "node:assert/strict";
import {
  ageWords, automationOf, lineDiff, localDayWord, localClock, localInputToIso, localLabel, snoozePresets, untilLabel,
  setLocalZone,
} from "../src/localtime.ts";
import { orchName } from "../src/orchestrator.ts";

setLocalZone(8 * 60);  // the checks below use a UTC+8 instance

const M = (mo: number, d: number, h: number, mi = 0) => Date.UTC(2026, mo - 1, d, h - 8, mi);  // local wall -> instant

// Tuesday 10 Nov 2026, 14:00 local: the server's presets (test_snooze_presets_in_local_time).
let p = snoozePresets(M(11, 10, 14));
assert.deepEqual(p.map((x) => x.at), [M(11, 10, 15), M(11, 10, 18), M(11, 11, 9), M(11, 16, 9)]);
assert.equal(p[0].when, "3:00 PM");
assert.equal(p[1].label, "This evening");
assert.equal(p[2].when, "09:00 (Wed 11 Nov)");
assert.equal(p[3].when, "Mon 16 Nov, 09:00");
// 18:00 exactly: evening is tomorrow's.
p = snoozePresets(M(11, 10, 18));
assert.equal(p[1].at, M(11, 11, 18));
assert.equal(p[1].label, "Tomorrow evening");
// Monday 00:30 local (still Sunday in UTC): next Monday is a week later; tomorrow is Tuesday.
p = snoozePresets(M(11, 16, 0, 30));
assert.equal(p[3].at, M(11, 23, 9));
assert.equal(p[2].at, M(11, 17, 9));
// Sunday night: next Monday is tomorrow.
p = snoozePresets(M(11, 15, 23));
assert.equal(p[3].at, M(11, 16, 9));

assert.equal(localLabel(new Date(M(11, 16, 9)).toISOString()), "Mon 16 Nov, 09:00");
assert.equal(localClock(M(11, 10, 0, 5)), "12:05 AM");
assert.equal(untilLabel(M(11, 11, 9), M(11, 10, 14)), "Tomorrow 09:00 (Wed 11 Nov)");
assert.equal(untilLabel(M(11, 10, 18), M(11, 10, 14)), "18:00 today");
assert.equal(untilLabel(M(11, 16, 9), M(11, 10, 14)), "Mon 16 Nov, 09:00");
assert.equal(localInputToIso("2026-11-12T14:30"), "2026-11-12T14:30:00+08:00");
assert.equal(localInputToIso("12/11/2026"), null);
assert.equal(ageWords(2 * 86400 + 5), "2 days");
assert.equal(ageWords(5 * 3600), "5h");

assert.deepEqual(lineDiff("a\nb\nc", "a\nc\nd"), [
  { op: "same", text: "a" }, { op: "del", text: "b" }, { op: "same", text: "c" }, { op: "add", text: "d" }]);
assert.deepEqual(lineDiff("", "x").filter((l) => l.op !== "same").map((l) => l.op), ["del", "add"]);

assert.equal(automationOf("This is the unattended 18:00 evening report run (quiet day)"), "evening_report");
assert.equal(automationOf("This is the unattended 07:00 morning plan run on Tue"), "morning_plan");
assert.equal(automationOf("What changed?"), null);
assert.equal(automationOf("This is the unattended Friday 17:00 weekly review run for the week of Mon 9 Nov 2026; Owner"), "weekly_review");
// local calendar day words: 23:30 UTC on the 10th is already the 11th in local.
assert.equal(localDayWord(M(11, 11, 7, 30), M(11, 11, 9)), "today");
assert.equal(localDayWord(M(11, 10, 23, 59), M(11, 11, 0, 30)), "yesterday");
assert.equal(localDayWord(M(11, 8, 9), M(11, 11, 9)), "Sun 8 Nov");
console.log("release 3 helpers: ok");

// Task 7: Mail and Settings helpers.
import("../src/mailText.ts").then((t) => {
  assert.equal(t.fileSize(421888), "412 KB");
  assert.equal(t.fileSize(38 * 1024), "38 KB");
  assert.equal(t.fileSize(12), "12 bytes");
  assert.equal(t.fileSize(1.5 * 1024 * 1024), "1.5 MB");
  assert.equal(t.waitAge(86400 + 5), "1 day");
  assert.equal(t.waitAge(3 * 86400), "3 days");
  assert.equal(t.waitAge(5 * 3600), "5h");
  assert.equal(t.accountLetter("owner@globex.example.com"), "G");
  assert.equal(t.accountLetter("sam.owner@gmail.example"), "G");
  // base64url VAPID key -> bytes (65-byte uncompressed P-256 point starts with 0x04)
  const k = t.keyBytes("BAEC_-8");
  assert.deepEqual([...k], [4, 1, 2, 255, 239]);
  assert.ok(t.sameKey(k.buffer, k));
  assert.ok(!t.sameKey(new Uint8Array([4, 1]).buffer, k));
  assert.ok(!t.sameKey(null, k));
  assert.equal(t.deviceLabel("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/130.0 Mobile Safari/537.36", true), "Android · Chrome app");
  assert.equal(t.deviceLabel("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit Version/17.0 Mobile/15E148 Safari/604.1", true), "iPhone · Home Screen app");
  assert.equal(t.presetHosts({ imap_host: "mail.{domain}", imap_port: 993, smtp_host: "mail.{domain}", smtp_port: 465 }, "owner@example.org"),
    "mail.example.org 993 and mail.example.org 465");
  assert.match(t.passwordNote("google_workspace"), /2-step verification and an app password.*admin must allow/);
  assert.match(t.passwordNote("hostinger"), /mailbox password/);
  // Next run (local): Tue 10 Nov 2026.
  assert.equal(t.nextRun("07:00", "12:00", null, false, M(11, 10, 6)), "Every day 07:00 · next today 07:00");
  assert.equal(t.nextRun("07:00", "12:00", "2026-11-10", false, M(11, 10, 8)), "Every day 07:00 · next Wed 07:00");
  assert.equal(t.nextRun("07:00", "12:00", "2026-11-09", false, M(11, 10, 8)), "Every day 07:00 · runs within a minute");
  assert.equal(t.nextRun("07:00", "12:00", "2026-11-09", false, M(11, 10, 13)), "Every day 07:00 · next Wed 07:00");
  assert.equal(t.nextRun("18:00", "23:00", "2026-11-09", false, M(11, 10, 14)), "Every day 18:00 · next today 18:00");
  assert.equal(t.nextRun("18:00", "23:00", null, true, M(11, 10, 14)), "Every day 18:00 · paused");
  // 23:30 UTC on 9 Nov = 07:30 local on 10 Nov.
  assert.equal(t.nextRun("07:00", "12:00", "2026-11-10", false, Date.UTC(2026, 10, 9, 23, 30)), "Every day 07:00 · next Wed 07:00");
  assert.equal(t.lastRunLine({ run_date: "2026-11-10", status: "ok" }, M(11, 10, 8)), "Last run today: done");
  assert.equal(t.lastRunLine({ run_date: "2026-11-09", status: "missed" }, M(11, 10, 8)), "Last run yesterday: missed (not run before the cutoff)");
  assert.equal(t.lastRunLine(null, M(11, 10, 8)), "Not run yet");
  assert.equal(t.draftAsk("0123456789abcdef0123456789abcdef"),
    "Draft a reply to email thread E:0123456789abcdef0123456789abcdef. Read the thread first, then save a draft for me to check. Don't send anything.");
  console.log("check-release3 (task 7): ok");
});

// Final review: source-level guards for two state bugs the browser check covers in full.
import("node:fs").then(({ readFileSync }) => {
  const dec = readFileSync(new URL("../src/screens/Decisions.tsx", import.meta.url), "utf8");
  assert.match(dec, /<ProposalCard key=\{sel\.id\} p=\{sel\}/, "the detail card must be keyed by the card id");
  const voice = readFileSync(new URL("../src/voice.ts", import.meta.url), "utf8");
  const press = voice.slice(voice.indexOf("const press = useCallback"), voice.indexOf("const doUndo = useCallback"));
  assert.match(press, /ctxAt\.current = ctxNow\.current/, "the destination conversation is captured at press");
  assert.doesNotMatch(voice.slice(voice.indexOf("const finish"), voice.indexOf("const press")),
    /ctxAt\.current = /, "finish(), release() and listen() must not re-capture the conversation");
  // Release 3.1 (spec 15.5): tap to start, tap again or 2.5 s of silence to stop; no hold, no pointer handlers.
  assert.doesNotMatch(voice, /onPointerDown|onPointerUp|onKeyUp/, "the mic is tap to start, not hold to talk");
  assert.match(voice, /export const SILENCE_MS = 2500;/);
  assert.match(voice, /onClick: \(\) => \{ if \(listening\.current\) release\(\); else press\(\); \}/);
  const listen = voice.slice(voice.indexOf("const listen = useCallback"), voice.indexOf("const press = useCallback"));
  assert.match(listen, /if \(listening\.current\) quiet\(\)/, "new words re-arm the silence timer");
  console.log("check-release3 (final): ok");
});

// Release 3.1 Task 7: the orchestrator's engine and the ChatGPT card states (Figma 59:7037, 59:7199, 59:7317).
import("../src/orchEngine.ts").then(async (e) => {
  const base = { signed_in: true, models: ["gpt-6-astra"], available: false, reason: null, version: "0.164.0",
    pinned: "0.164.0", checked_from: "0.164.0", checked: null, provider_id: null, fallback: null } as const;
  assert.equal(e.headerLine(e.engineName("chatgpt_subscription", "ChatGPT (your subscription, via Codex)"), "GPT-6-astra"),
    `${orchName()} · ChatGPT · GPT-6-astra`);
  assert.equal(e.engineName("claude_subscription", "Claude (your subscription, via Claude Code)"), "Claude");
  assert.equal(e.engineName("xai", "xAI (Grok)"), "xAI");
  // 59:7037: never checked on this Codex
  let c = e.chatgptCard({ ...base, reason: "unchecked" }, false);
  assert.equal(c.pill, "Not available yet");
  assert.equal(c.box?.title, "Not available until the safety check passes");
  assert.match(c.box!.body, /Codex 0\.164\.0 has not been checked yet\.$/);
  assert.equal(c.box?.foot, "The server admin runs the check. It turns on here by itself when it passes.");
  assert.equal(c.usable, false);
  // 59:7199: in use, with the check it passed
  const at = new Date(M(11, 10, 14, 20)).toISOString();
  c = e.chatgptCard({ ...base, available: true, checked: { version: "0.164.0", at } }, true);
  assert.deepEqual([c.pill, c.tone, c.box, c.usable], ["In use", "ok", null, true]);
  assert.equal(c.passed, "Safety check passed · Codex 0.164.0 · Tue 10 Nov, 14:20");
  assert.equal(e.chatgptCard({ ...base, available: true, checked: { version: "0.164.0", at } }, false).pill, "Ready");
  assert.equal(e.chatgptCard({ ...base, available: true, signed_in: false }, false).usable, false);
  // 59:7317: Codex changed under a passed check, the orchestrator back on Claude
  const off = { ...base, reason: "version", version: "0.165.1", checked: { version: "0.164.0", at },
    fallback: { model: "claude-opus-5-5", since: new Date(M(11, 11, 6, 12)).toISOString(), last: at } } as const;
  c = e.chatgptCard(off, false);
  assert.deepEqual([c.pill, c.tone, c.usable], ["Turned off", "warn", false]);
  assert.equal(c.box?.title, "Codex changed: 0.164.0 → 0.165.1");
  assert.equal(c.box?.body, `The safety check passed for 0.164.0 only, so ChatGPT is off for ${orchName()} until it is run again on this version.`);
  assert.deepEqual(e.fallbackBanner(off, "Opus 5.5"), { title: `${orchName()} is back on Claude`,
    body: `ChatGPT turned off at 06:12: Codex updated to 0.165.1. ${orchName()}'s answers since then ran on Claude Opus 5.5.` });
  assert.equal(e.fallbackBanner(off, "")?.title, `${orchName()} can't answer right now`);
  assert.equal(e.fallbackBanner({ ...base, available: true }, "Opus 5.5"), null);
  assert.equal(e.fallbackBanner(null, "Opus 5.5"), null);
  // fix round 1, I-1: signed out of ChatGPT in Chat while it was the orchestrator's engine
  const out = { ...base, available: true, signed_in: false, reason: "signed_out",
    fallback: { model: "claude-opus-5-5", since: new Date(M(11, 11, 9, 5)).toISOString(), last: null } } as const;
  assert.deepEqual(e.fallbackBanner(out, "Opus 5.5"), { title: `${orchName()} is back on Claude`,
    body: `ChatGPT turned off at 09:05: it was signed out in Settings → Chat. ${orchName()} runs on Claude Opus 5.5 until it is back.` });
  c = e.chatgptCard(out, false);
  assert.deepEqual([c.pill, c.usable, c.box?.title], ["Not signed in", false, "Sign in to ChatGPT first"]);
  const orch = (await import("node:fs")).readFileSync(new URL("../src/screens/Orchestrator.tsx", import.meta.url), "utf8");
  assert.match(orch, /inUse \? `Keep \$\{orchName\(\)\} on Claude` : `Use Claude for \$\{orchName\(\)\}`/, "Claude can be kept during a fallback");
  const chat = (await import("node:fs")).readFileSync(new URL("../src/screens/ChatSettings.tsx", import.meta.url), "utf8");
  assert.match(chat, /\$\{orchName\(\)\} also stops using ChatGPT and answers on Claude/, `the sign-out dialog names ${orchName()}`);
  console.log("check-release3 (3.1 task 7): ok");
});

// Release 3.1 Task 5: Chat files and tags (the server's wording, uacc.attachments; Figma row 09).
import("../src/chatFiles.ts").then((f) => {
  const MB = 1024 * 1024;
  assert.equal(f.refusal("contract-2019.doc", 10), "Word 97-2003 files are not supported; save it as DOCX");
  assert.equal(f.refusal("budget.xlsm", 10), "contains macros or embedded files");
  assert.equal(f.refusal("letter.docm", 10), "contains macros or embedded files");
  assert.equal(f.refusal("logo.svg", 10), "SVG files are not supported (they can carry scripts)");
  assert.equal(f.refusal("a.zip", 10), "this file type is not supported (send PDF, DOCX, XLSX, TXT, MD, CSV, PNG or JPG)");
  assert.equal(f.refusal("site-survey.pdf", 14.2 * MB), "too big (10 MB per file)");
  assert.equal(f.refusal("empty.txt", 0), "the file is empty");
  assert.equal(f.refusal("photo.JPEG", 10 * MB), null);
  assert.equal(f.kindOf("notes.markdown"), "md");
  const file = (name: string, size: number) => ({ name, size });
  // the sixth file is not attached; the macro file is refused with the server's reason
  let r = f.sortFiles([1, 2, 3, 4, 5, 6].map((n) => file(`a${n}.pdf`, MB)).concat([file("m.docm", 1)]), { count: 0, bytes: 0 }, null);
  assert.equal(r.go.length, 5);
  assert.deepEqual(r.limits, ["count"]);
  assert.deepEqual(r.refused.map((x) => x.reason), ["contains macros or embedded files"]);
  r = f.sortFiles([file("a.pdf", 9 * MB), file("b.pdf", 9 * MB), file("c.pdf", 9 * MB)], { count: 0, bytes: 0 }, null);
  assert.deepEqual([r.go.length, r.limits], [2, ["message"]]);
  r = f.sortFiles([file("a.pdf", 2 * MB)], { count: 1, bytes: MB }, { used: 299 * MB, cap: 300 * MB });
  assert.deepEqual([r.go.length, r.limits], [0, ["storage"]]);
  assert.equal(f.limitOf("Delete old conversations or remove files to free space"), "storage");
  assert.equal(f.limitOf("at most 5 files per message"), "count");
  assert.equal(f.limitOf("at most 25 MB of files per message"), "message");
  assert.match(f.LIMIT_TEXT.storage.body, /^Delete old conversations or remove files to free space\./);
  const att = { id: "x", kind: "pdf", name: "Metro-tender-v3.pdf", size: 2.4 * MB, status: "read", summary: "12 pages", removed: false } as never;
  assert.equal(f.menuLine(att), "PDF · 2.4 MB · 12 pages read");
  const img = { id: "y", kind: "jpg", name: "site-photo.jpg", size: 1, status: "read", summary: "1920×1080", removed: false } as never;
  const bad = { id: "z", kind: "pdf", name: "old.pdf", size: 1, status: "unreadable", summary: "Couldn't read: password protected", removed: false } as never;
  assert.equal(f.readLine([att, img, bad], "ChatGPT", false),
    "Read: Metro-tender-v3.pdf (12 pages) · site-photo.jpg (ChatGPT can't view pictures) · old.pdf (couldn't read)");
  assert.equal(f.readLine([img], "Claude", true), "Read: site-photo.jpg (picture)");
  assert.equal(f.readLine([], "Claude", true), null);
  assert.equal(f.hasText(img), false);
  assert.equal(f.hasText(bad), false);
  assert.equal(f.chipLine({ ...(att as object), removed: true } as never), "File removed · the text stays (12 pages)");
  // the @ menu's chips (Figma 60:7209): local times
  const agent = (can: object, plan: object = {}) => ({ name: "Juno", company: "Contoso", online: { state: "online", label: "Online", checked: null },
    can_send: { ok: true, code: null, reason: null, sent_today: 12, cap: 30, busy_since: null, ...can },
    authorized: { plan_today: "approved", plan_at: "2026-11-09T23:04:00Z", paused: false, text: "", ...plan } }) as never;
  assert.deepEqual(f.agentChips(agent({})).map((c: { text: string }) => c.text), ["Online", "Can send · 12 of 30", "Plan approved 07:04"]);
  assert.deepEqual(f.agentChips(agent({ ok: false, code: "busy", reason: "Busy", busy_since: "2026-11-10T01:12:00Z" }, { plan_today: "waiting" }))
    .map((c: { text: string }) => c.text), ["Online", "Busy since 09:12", "Plan waiting"]);
  assert.equal(f.cantSendLine("Juno", { ok: false, code: "busy" } as never), "Can't send now: busy. Your message is kept and waits.");
  assert.equal(f.cantSendLine("Juno", { ok: false, code: "unreachable", reason: "Not reachable right now" } as never),
    "Can't send now: not reachable right now. A card is made and waits for you.");
  assert.equal(f.cantSendLine("Juno", { ok: true } as never), null);
  assert.equal(f.dispatchLine({ agent: "Atlas", tag: "@atlas", kind: "sent", title: "Status check" }, "x"),
    "Sent to Atlas · status check (fixed request, free)");
  assert.equal(f.dispatchLine({ agent: `${orchName()}`, tag: "@orchestrator", kind: "asked" }, "Metro tender"), `Asked ${orchName()} in “From Chat: Metro tender”`);
  assert.equal(f.waitLine({ agent: "Juno", tag: "@juno", kind: "card", can_send: { ok: false, code: "busy", reason: "Busy",
    sent_today: 3, cap: 30, busy_since: "2026-11-10T01:12:00Z" } }), "Juno is busy since 09:12. Approved, it waits and goes when Juno is free.");
  assert.equal(f.safeHash("#agents?item=11111111-1111-4111-8111-000000000001", "agents"), "#agents?item=11111111-1111-4111-8111-000000000001");
  assert.equal(f.safeHash("javascript:alert(1)", "agents"), null);
  assert.equal(f.safeHash("#orchestrator?thread=x\"><b>", "orchestrator"), null);
  console.log("check-release3 (3.1 task 5): ok");
});

// Release 3.1 Task 5 fix round 1: source guards for state bugs the browser check covers in full.
import("node:fs").then(({ readFileSync }) => {
  const chat = readFileSync(new URL("../src/screens/Chat.tsx", import.meta.url), "utf8");
  const leave = chat.slice(chat.indexOf("const leave = useCallback"), chat.indexOf("const open = useCallback"));
  assert.match(leave, /\/quote`\)/, "I-2: quotes shown only on screen are dropped on the server when the chat is left");
  assert.match(chat, /first && r\.pending_quotes\?\.length\) api\.del/, "I-2: quotes the server kept but the screen lost are dropped");
  assert.match(chat, /window\.addEventListener\("drop", end\)/, "I-5: a file dropped outside the zone never opens in the tab");
  assert.match(chat, /proposals\/\$\{encodeURIComponent\(old\.id\)\}\/dismiss/, "I-3: the card Edit came from is closed on send");
  assert.match(chat, /creating\.current \?\?=/, "M-1: one new chat for files added twice");
  // Fix round 2 (C-1): only the chat this screen made for a file, and only through the server's only_if_empty check.
  assert.match(leave, /left === madeForFiles\.current/, "C-1: only a chat made here for a file is cleaned up");
  assert.match(leave, /\?only_if_empty=1`/, "C-1: the clean-up delete asks the server to refuse a non-empty chat");
  assert.equal((leave.match(/api\.del\(`\/api\/v2\/chat\/conversations\/\$\{encodeURIComponent\(left\)\}`/g) ?? []).length, 0,
    "C-1: leaving never sends a plain Delete conversation");
  console.log("check-release3 (3.1 task 5 fix 1): ok");
});

// Release 3.1 Task 6: the board's wording (three separate chips, "reports done", the four stages) and source guards.
import("../src/board.ts").then(async (b) => {
  const NOW = Date.parse("2026-11-11T02:42:00Z");  // Wed 11 Nov, 10:42 local
  const can = (o: object) => ({ ok: true, code: null, reason: null, sent_today: 12, cap: 30, busy_since: null, ...o }) as never;
  assert.deepEqual(b.canSendChip(can({})), { key: "can_send", title: "Can send", tone: "ok", value: "Yes · 12 of 30 today" });
  assert.equal(b.canSendChip(can({ ok: false, code: "busy", reason: "Busy", busy_since: "2026-11-11T01:12:00Z" })).value, "Busy since 09:12");
  assert.equal(b.canSendChip(can({ ok: false, code: "cap", reason: "Daily limit reached", sent_today: 30 })).tone, "bad");
  assert.equal(b.canSendTitle(can({ ok: false, code: "busy", reason: "Busy", busy_since: "2026-11-11T01:12:00Z" })), "Not right now: busy since 09:12");
  // Authorized never reads as a green light, whatever the plan says.
  assert.equal(b.authorizedChip({ authorized: { plan_today: "approved", plan_at: null, paused: false, text: "Fixed requests · plan approved 07:04" } }).tone, "neutral");
  assert.equal(b.onlineChip({ online: { state: "online", label: "Online", checked: "2026-11-11T02:38:00Z" } }, NOW).value, "Online · checked 4 min ago");
  assert.equal(b.checkText({ key: "contract", ok: true, text: "Version 0.21.5 matches the tested contract" }, "hermes"), "Hermes 0.21.5 matches the tested contract");
  assert.equal(b.checkText({ key: "contract", ok: true, text: "Status only (OpenClaw): no contract to match" }, "openclaw"), "Status only (OpenClaw): no contract to match");
  assert.equal(b.cantSendShort("Juno", can({ ok: false, code: "busy", reason: "Busy", busy_since: "2026-11-11T01:12:00Z" })), "Juno can't be sent to now: busy since 09:12");
  assert.equal(b.cantSendShort("Juno", can({})), null);
  assert.equal(b.dayTime("2026-11-11T02:12:00Z", NOW), "10:12");
  assert.equal(b.dayTime("2026-11-08T08:40:00Z", NOW), "Sun 16:40");
  assert.equal(b.stuckLine({ since: "2026-11-09T02:00:00Z", nudges: 1, reason: "no reply after a status check" }, NOW),
    "Stuck 2 days · nudged once · no reply after a status check");
  assert.equal(b.planHeading({ total: 3, confirmed: 1, reported_done: 1, blocked: 0, not_delivered: 0 } as never), "1 of 3 confirmed · 1 reports done");
  assert.equal(b.planHeading({ total: 1, confirmed: 0, reported_done: 0, blocked: 0, not_delivered: 1 } as never), "0 of 1 confirmed · 1 not delivered");
  const st = (d: boolean | null, reason: string | null = null) => ({ planned: { done: true, at: null }, delivered: { done: d, at: null, reason },
    reported: { done: false, at: null, status: null }, confirmed: { done: false, at: null } });
  assert.equal(b.stageStates(st(null, "Busy. It goes when Juno can be sent to.")).delivered, "failed");
  assert.equal(b.stageStates(st(null)).delivered, "pending");
  // An agent's "done" is "<Agent> reports done" until Owner confirms; the quote is passed through as text.
  const inst = { state: "done", by: "agent", delivered: true, delivered_reason: null, reply_excerpt_untrusted: "<b>x</b>", confirmed_at: null } as never;
  assert.equal(b.instructionBody(inst, "Atlas", NOW).text, "Atlas reports done: “<b>x</b>”");
  assert.equal(b.instructionBody({ ...(inst as object), by: "owner", confirmed_at: "2026-11-11T02:40:00Z" } as never, "Atlas", NOW).text, "You confirmed done at 10:40");
  assert.ok(b.reportsDone({ by: "agent", state: "done" }) && !b.reportsDone({ by: "owner", state: "done" }) && !b.reportsDone({ by: "agent", status: "open" }));
  // The evening report's sections, with the post-check's "Reported, not cited:".
  const parts = b.reportParts("Confirmed 1\nA [T:1]\nReported done — 2 items\nB\nStuck (1)\nC\n\nReported, not cited:\nD");
  assert.deepEqual(parts.map((p) => [p.key, p.count]), [["confirmed", "1"], ["reported", "2"], ["stuck", "1"], ["uncited", ""]]);
  assert.equal(b.TRUST_CHIP["OWNER-CONFIRMED"].cls, "owner");
  const fs = await import("node:fs");
  const src = (f: string) => fs.readFileSync(new URL(`../src/${f}`, import.meta.url), "utf8");
  // Confirm done only goes through Owner's route; no board file ever sets by: owner itself or renders agent text as HTML.
  for (const f of ["screens/Agents.tsx", "screens/BoardParts.tsx", "screens/Decisions.tsx", "boardActions.ts", "board.ts"]) {
    assert.doesNotMatch(src(f), /dangerouslySetInnerHTML/, `${f}: agent text is plain text`);
  }
  assert.match(src("boardActions.ts"), /\/api\/v2\/tasks\/\$\{encodeURIComponent\(r\.task_id\)\}\/confirm/);
  assert.equal((src("App.tsx").match(/#agents\\\?item=/g) ?? []).length >= 1, true, "the board deep link is checked before use");
  console.log("check-release3 (3.1 task 6): ok");
});

// Release 3.1 Task 6 fix round 1.
import("../src/board.ts").then(async (b) => {
  const NOW = Date.parse("2026-11-11T02:42:00Z");
  // I-4: a card-less the orchestrator instruction is the orchestrator's fixed request, never Owner's word.
  assert.equal(b.fromWords("loki", false), `From ${orchName()} · fixed request`);
  assert.equal(b.fromWords("loki", true), `From you in ${orchName()}`);
  assert.equal(b.plannedWords({ from: "loki", card: false, at: "2026-11-11T01:40:00Z" }, NOW), `${orchName()} sent a fixed request (no card needed) at 09:40.`);
  assert.equal(b.plannedWords({ from: "loki", card: true, at: "2026-11-08T08:40:00Z" }, NOW), "You approved the card on Sun 16:40.");
  // I-2 / M-9: the Reported stage keeps the agent's words after Owner confirms.
  assert.equal(b.reportedWords("Atlas", "done", "2026-11-11T02:31:00Z", null, NOW), "10:31 Atlas reports done");
  assert.equal(b.reportedWords("Atlas", "replied", null, null, NOW), "Atlas replied");
  // M-2: snoozed instructions and snoozed plans leave the Decisions rows.
  const st = { planned: { done: true, at: null }, delivered: { done: true, at: null, reason: null }, reported: { done: true, at: null, status: "done" },
    confirmed: { done: false, at: null } };
  const agent = { name: "Wren", working_on: [{ task_id: "a", state: "done", by: "agent", snoozed_until: "2026-11-11T05:00:00Z", stages: st }],
    plan_today: { task_id: "p", snoozed_until: null, items: [{ n: 1, status: "done", by: "agent", text: "x", stages: st }] } };
  assert.deepEqual(b.reportedDoneItems({ agents: [agent] } as never, NOW).map((r) => r.task_id), ["p"]);
  assert.equal(b.metaLine({ from: "loki", card: false, sent_at: null, delivered: null, snoozed_until: "2026-11-11T10:00:00Z" }, NOW),
    `From ${orchName()} · fixed request · snoozed until 18:00 today`);
  // M-8: zero is bad, not warn.
  assert.deepEqual(b.countsPill({ counts: { agents: 3, online: 3, can_send: 0, plans_approved: 2 } } as never).map((c) => c.tone), ["ok", "bad", "warn"]);
  // M-3: deterministic agent | text split.
  assert.deepEqual(b.reportRows("Atlas: ORBIT price list updated\nConfirm 2 items\n- Nova: brief done [T:1]", ["Atlas", "Nova"]),
    [{ agent: "Atlas", text: "ORBIT price list updated" }, { agent: null, text: "Confirm 2 items" }, { agent: "Nova", text: "brief done [T:1]" }]);
  const fs = await import("node:fs");
  const mc = fs.readFileSync(new URL("../src/screens/MissionControl.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(mc, /toLocale(Date|Time)String/, "I-3: the Overview clock is local time");
  const dec = fs.readFileSync(new URL("../src/screens/Decisions.tsx", import.meta.url), "utf8");
  assert.match(dec, /const total = data\?\.count \?\? 0;/, "I-1: one server count for the header and the badge");
  console.log("check-release3 (3.1 task 6 fix 1): ok");
});

// Release 3.1 Task 6 fix round 2: no overlapping hit areas on catch-up links (I-6); stage labels come from the API (M-13).
import("node:fs").then(({ readFileSync }) => {
  const css = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");
  assert.doesNotMatch(css, /\.cu-go::after/, "I-6: the catch-up link's 44 px comes from its row, not an overlapping ::after");
  assert.match(css, /\.cu-list li:has\(\.cu-go\) \{ min-height: 44px; align-items: center; \}/);
  const parts = readFileSync(new URL("../src/screens/BoardParts.tsx", import.meta.url), "utf8");
  assert.match(parts, /r\.stages\[k\]\.label \?\? FALLBACK_LABEL\[k\]/, "M-13: the stage label is the server's");
  assert.doesNotMatch(parts, /STAGE_LABEL\b/, "M-13: no static stage label map");
  console.log("check-release3 (3.1 task 6 fix 2): ok");
});

// Release 3.1 final fix round (Astra): one length budget for quotes + text; Edit replaces a card only on card/sent.
import("../src/chatFiles.ts").then((f) => {
  const q = (n: number) => ({ text: "x".repeat(n) });
  assert.equal(f.messageBody([{ text: "> a\n" }], "  hi "), "> a\n\nhi");
  assert.equal(f.messageBody([], "  hi "), "hi");
  assert.equal(f.budgetLine([], "hello"), null);
  assert.deepEqual(f.budgetLine([], "x".repeat(7600)), { over: false, text: "400 characters left" });
  assert.equal(f.budgetLine([q(10)], "hi")!.text, "7,987 characters left, quotes included");
  const four = [q(2000), q(2000), q(2000), q(2000)];
  const over = f.budgetLine(four, "ok")!;
  assert.equal(over.over, true);
  assert.match(over.text, /^Too long by 6 characters with the quotes\. Shorten the message or remove a quote/);
  assert.equal(f.budgetLine([], "x".repeat(8000))!.over, false);
  assert.equal(f.budgetLine([q(7990)], "x".repeat(9))!.over, false);  // 7990 + "\n" + 9 = 8000
  assert.equal(f.budgetLine([q(7990)], "x".repeat(10))!.over, true);
  const old = { integration_id: "h", profile_key: "main" };
  const d = (kind: string, extra = {}) => ({ agent: "Wren", tag: "@wren", integration_id: "h", profile_key: "main", kind, ...extra });
  assert.deepEqual(f.editOutcome(old, [d("card")] as never), { replace: true, why: null });
  assert.deepEqual(f.editOutcome(old, [d("sent")] as never), { replace: true, why: null });
  assert.deepEqual(f.editOutcome(old, [d("refused", { reason: "Daily limit reached." })] as never),
    { replace: false, why: "Wren: Daily limit reached. The first card stays open." });
  assert.equal(f.editOutcome(old, [{ ...d("card"), profile_key: "side" }] as never).replace, false);
  assert.equal(f.editOutcome(old, undefined).replace, false);
  console.log("check-release3 (3.1 final fix): ok");
});
