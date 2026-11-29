// Icons from the approved Figma design (Orchestrator R1, 05 Channels, 06 Connector, 07 Chat). Each SVG is drawn as a
// mask in a theme token (TONE: the role its Figma colour had), so one file reads in both the dark and the light mode.
import type { CSSProperties } from "react";
import alert from "./assets/glyphs/alert.svg";
import archive from "./assets/glyphs/archive.svg";
import archiveSm from "./assets/glyphs/archive-sm.svg";
import ban from "./assets/glyphs/ban.svg";
import checkOk from "./assets/glyphs/check-ok.svg";
import chev from "./assets/glyphs/chev.svg";
import chief from "./assets/glyphs/chief.svg";
import chiefTag from "./assets/glyphs/chief-tag.svg";
import chipAlert from "./assets/glyphs/chip-alert.svg";
import chipBubble from "./assets/glyphs/chip-bubble.svg";
import chipCheck from "./assets/glyphs/chip-check.svg";
import chipUser from "./assets/glyphs/chip-user.svg";
import ext from "./assets/glyphs/ext.svg";
import eyeOff from "./assets/glyphs/eye-off.svg";
import face from "./assets/glyphs/face.svg";
import faceHint from "./assets/glyphs/face-hint.svg";
import folder from "./assets/glyphs/folder.svg";
import lock from "./assets/glyphs/lock.svg";
import memory from "./assets/glyphs/memory.svg";
import mic from "./assets/glyphs/mic.svg";
import models from "./assets/glyphs/models.svg";
import more from "./assets/glyphs/more.svg";
import out from "./assets/glyphs/out.svg";
import pencil from "./assets/glyphs/pencil.svg";
import pencilSm from "./assets/glyphs/pencil-sm.svg";
import plus from "./assets/glyphs/plus.svg";
import radioOn from "./assets/glyphs/radio-on.svg";
import search from "./assets/glyphs/search.svg";
import send from "./assets/glyphs/send.svg";
import tracker from "./assets/glyphs/tracker.svg";
// 06 Connector (Documents, Connections, /connect)
import alertMd from "./assets/glyphs/alert-md.svg";
import alertSm from "./assets/glyphs/alert-sm.svg";
import back from "./assets/glyphs/back.svg";
import chevRight from "./assets/glyphs/chev-right.svg";
import checkGreen from "./assets/glyphs/check-green.svg";
import chiefBrand from "./assets/glyphs/chief-brand.svg";
import clock from "./assets/glyphs/clock.svg";
import doc from "./assets/glyphs/doc.svg";
import faceDoc from "./assets/glyphs/face-doc.svg";
import history from "./assets/glyphs/history.svg";
import outline from "./assets/glyphs/outline.svg";
import pencilDoc from "./assets/glyphs/pencil-doc.svg";
import plug from "./assets/glyphs/plug.svg";
import searchLg from "./assets/glyphs/search-lg.svg";
import shield from "./assets/glyphs/shield.svg";
import trash from "./assets/glyphs/trash.svg";
// 07 Chat
import chat from "./assets/glyphs/chat.svg";
import copy from "./assets/glyphs/copy.svg";
import down from "./assets/glyphs/down.svg";
import handoff from "./assets/glyphs/handoff.svg";
import sendto from "./assets/glyphs/sendto.svg";
// 08 Release 3 (the orchestrator catch me up, Decisions, reminders, card kinds, voice)
import alarm from "./assets/glyphs/alarm.svg";
import alarmMuted from "./assets/glyphs/alarm-muted.svg";
import bell from "./assets/glyphs/bell.svg";
import bellGold from "./assets/glyphs/bell-gold.svg";
import circle from "./assets/glyphs/circle.svg";
import circleDone from "./assets/glyphs/circle-done.svg";
import clockGold from "./assets/glyphs/clock-gold.svg";
import decisions from "./assets/glyphs/decisions.svg";
import decisionsGold from "./assets/glyphs/decisions-gold.svg";
import mail from "./assets/glyphs/mail.svg";
import micDark from "./assets/glyphs/mic-dark.svg";
import moon from "./assets/glyphs/moon.svg";
import playbook from "./assets/glyphs/playbook.svg";
import sun from "./assets/glyphs/sun.svg";
// 08 Release 3 (Mail, Settings: Notifications, Email, Automations)
import alertNote from "./assets/glyphs/alert-note.svg";
import alertWarn from "./assets/glyphs/alert-warn.svg";
import bellPush from "./assets/glyphs/bell-push.svg";
import checkGold from "./assets/glyphs/check-gold.svg";
import clockSm from "./assets/glyphs/clock-sm.svg";
import lockField from "./assets/glyphs/lock-field.svg";
import moonLg from "./assets/glyphs/moon-lg.svg";
import paperclip from "./assets/glyphs/paperclip.svg";
import star from "./assets/glyphs/star.svg";
import sunLg from "./assets/glyphs/sun-lg.svg";
// 09 Release 3.1 Chat (attachments, tags, Quote)
import download from "./assets/glyphs/download.svg";
import quote from "./assets/glyphs/quote.svg";
import saveDoc from "./assets/glyphs/save-doc.svg";
import upload from "./assets/glyphs/upload.svg";
// 10 Release 3.2a Vault (Settings → Memory)
import vaultLink from "./assets/glyphs/vault-link.svg";
// 11 Release 3.3 Week (Weekly plan card, morning plan's weekly priorities)
import calendar from "./assets/glyphs/calendar.svg";
import flag from "./assets/glyphs/flag.svg";
// 11 Release 3.3 Settings → Ventures (tokens, archive)
import box from "./assets/glyphs/box.svg";
import plusSm from "./assets/glyphs/plus-sm.svg";
import x from "./assets/glyphs/x.svg";
import link from "./assets/glyphs/link.svg";
import leads from "./assets/glyphs/leads.svg";
import idea from "./assets/glyphs/idea.svg";
// 12 Release 3.4 Settings → Connections → Outside services (Icon / key 109:12387, Icon / lock 109:12396)
import key from "./assets/glyphs/key.svg";
import lockKey from "./assets/glyphs/lock-key.svg";

const ICONS = {
  alert, archive, archiveSm, ban, checkOk, chev, chief, chiefTag, chipAlert, chipBubble, chipCheck, chipUser, ext, eyeOff,
  face, faceHint, folder, lock, memory, mic, models, more, out, pencil, pencilSm, plus, radioOn, search, send, tracker,
  alertMd, alertSm, back, chevRight, checkGreen, chiefBrand, clock, doc, faceDoc, history, outline, pencilDoc, plug, searchLg,
  shield, trash, chat, copy, down, handoff, sendto,
  alarm, alarmMuted, bell, bellGold, circle, circleDone, clockGold, decisions, decisionsGold, mail, micDark, moon, playbook, sun,
  alertNote, alertWarn, bellPush, checkGold, clockSm, lockField, moonLg, paperclip, star, sunLg,
  download, quote, saveDoc, upload,
  vaultLink, vaultDoc: doc, vaultAlertBad: alertNote, vaultAlertWarn: alertNote,
  calendar, flag, box, plusSm, x, xBad: x, link, extMuted: ext, backMuted: back, chevMuted: chevRight,
  leads, idea, key, lockKey,
};

export type IconName = keyof typeof ICONS;

type Tone = "muted" | "accent" | "warn" | "text" | "bad" | "ok" | "idle" | "on-accent";
const TONE: Partial<Record<IconName, Tone>> = {
  alert: "warn", archive: "bad", archiveSm: "bad", ban: "bad", checkOk: "ok", chief: "accent", chiefTag: "accent",
  chipAlert: "warn", chipCheck: "ok", chipUser: "accent", ext: "accent", eyeOff: "text", face: "accent",
  mic: "accent", pencil: "text", pencilSm: "text", plus: "text", radioOn: "accent", send: "on-accent",
  alertMd: "warn", alertSm: "warn", back: "accent", checkGreen: "ok", chiefBrand: "accent", clock: "idle",
  faceDoc: "accent", plug: "accent", trash: "bad", chat: "accent", alarm: "accent", bellGold: "accent",
  circleDone: "ok", clockGold: "accent", decisionsGold: "accent", micDark: "on-accent", moon: "accent",
  sun: "accent", alertWarn: "warn", bellPush: "accent", checkGold: "accent", moonLg: "accent", sunLg: "accent",
  download: "text", quote: "accent", saveDoc: "text", upload: "accent", lock: "accent", doc: "accent",
  playbook: "accent", star: "accent", vaultAlertBad: "bad", vaultAlertWarn: "warn",
  calendar: "accent", flag: "accent", link: "accent", leads: "accent", idea: "accent", key: "accent", plusSm: "accent", xBad: "bad", backMuted: "text", chevMuted: "text",
};
const TOKEN: Record<Tone, string> = {
  muted: "var(--muted)", accent: "var(--accent-ink)", warn: "var(--warn)", text: "var(--text)", bad: "var(--bad)",
  ok: "var(--ok)", idle: "var(--idle)", "on-accent": "var(--accent-text)",
};

/** Decorative icon in the surrounding text colour (the nav's items, which change colour when current). */
export function TextIcon({ name, size }: { name: IconName; size: number }) {
  const style = { width: size, height: size, background: "currentColor", "--icon": `url("${ICONS[name]}")` };
  return <span className="icon" aria-hidden style={style as CSSProperties} />;
}

/** Decorative icon at the given size, in its tone's colour for the current theme. */
export function Icon({ name, size }: { name: IconName; size: number }) {
  const style = { width: size, height: size, background: TOKEN[TONE[name] ?? "muted"], "--icon": `url("${ICONS[name]}")` };
  return <span className="icon" aria-hidden style={style as CSSProperties} />;
}
