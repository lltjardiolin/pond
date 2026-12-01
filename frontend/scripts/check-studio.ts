// Focused check for the Studio's Settings words (Release 3.10 Task 11): `node scripts/check-studio.ts`.
import assert from "node:assert/strict";
import * as text from "../src/studioText.ts";
import {
  BANNED_STUDIO, brandHint, brandStale, brandWrittenBy, DRIVE_CONNECT, DRIVE_DENIED, DRIVE_ROW, driveLine, forLine, GOOGLE_LABEL,
  GOOGLE_LEAD, logoProblem, noteCount, SAVE_AS_YOURS, SHIPPED_BADGE, SHIPPED_HIDDEN, staleLine, versionText,
} from "../src/studioText.ts";
import { connectErrorText } from "../src/calendarText.ts";
import { BANNED } from "../src/pondText.ts";

// the constants, exactly
assert.deepEqual(BANNED_STUDIO, ["image", "scope", "OAuth", "pptxgenjs", "Remotion"]);
assert.equal(SHIPPED_BADGE, "Shipped with Pond");
assert.equal(GOOGLE_LABEL, "Google");
assert.equal(GOOGLE_LEAD, "Your Google Calendar and Drive. Pond adds nothing to your calendar without your tap, and saves only files it made into a Pond folder in your Drive.");
assert.equal(DRIVE_ROW, "Lets Pond save files it made into a Pond folder in your Drive. Pond sees nothing else in your Drive.");
assert.equal(DRIVE_CONNECT, "Connect again to allow Drive");
assert.equal(DRIVE_DENIED, "Google did not grant Drive access; tap Connect again and allow Drive");
assert.equal(SHIPPED_HIDDEN, "Hidden by a skill shipped with Pond: rename it.");
assert.equal(SAVE_AS_YOURS, "Save it as yours to use it without a tap. If the Studio used it, also clear its files.");
// final review I2: the Brand page and the agent page agree, and the warning has its one-tap way out
assert.ok(SAVE_AS_YOURS.length <= 100, "two lines at 390 px");
assert.ok(/clear its files/.test(SAVE_AS_YOURS) && /clear its files/.test(text.FILES_WAIT));
assert.equal(text.CLEAR_ITS_FILES, "Clear its files");
{
  const { readFileSync: read } = await import("node:fs");
  const tabs = read(new URL("../src/screens/PondAgentTabs.tsx", import.meta.url), "utf8");
  assert.ok(/files_marked[\s\S]{0,300}\{FILES_WAIT\}[\s\S]{0,200}setWipeAsked\(true\)[\s\S]{0,40}\{CLEAR_ITS_FILES\}/.test(tabs),
    "Clear its files sits next to the warning and opens the Wipe confirm");
  // follow-up N3: a Clear asked while the files cannot be shown is reset, never a confirm that pops up later
  assert.ok(/if \(filesDown && wipeAsked\) onWipeAskEnd\?\.\(\)/.test(tabs) && /if \(filesDown\) return/.test(tabs));
}

// the Drive row's three states
assert.equal(driveLine({ connected: true, status: "ok" }), "Drive connected");
assert.equal(driveLine({ connected: false, status: "reconnect" }), "Google access ended. Connect again");
assert.equal(driveLine({ connected: false, status: null }), "Drive not connected");

// the callback: a Drive refusal says Drive, a calendar refusal says the calendar (never the other way round)
assert.equal(connectErrorText("drive_scope"), DRIVE_DENIED);
assert.ok(!/drive/i.test(connectErrorText("scope")));
assert.ok(/calendar/i.test(connectErrorText("scope")));

// stale after 90 days
const now = new Date("2026-12-01T00:00:00Z");
const ago = (days: number) => new Date(now.getTime() - days * 86_400_000).toISOString();
assert.equal(brandStale(ago(89), now), false);
assert.equal(brandStale(ago(91), now), true);
assert.equal(brandStale(null, now), false);
assert.equal(brandStale(ago(91), now.getTime()), true);

// who wrote the note
assert.equal(brandWrittenBy({ outside: false, written_by: "Owner" }), "Written by you");
assert.equal(brandWrittenBy({ outside: true, written_by: "Nova" }), "From Nova: outside text");
assert.equal(brandWrittenBy({ outside: true, written_by: null }), "From the venture's agent: outside text");
assert.equal(staleLine("Nova"), "May be stale: ask Nova again");
assert.equal(brandHint("Nova", "NORTHWIND"), "Orchestrator can ask Nova for the brand: say 'ask Nova for the brand'");

// the logo: 2 MB, PNG or JPG
assert.equal(logoProblem({ size: 2 * 1024 * 1024 + 1, type: "image/png" }), "The logo is at most 2 MB.");
assert.equal(logoProblem({ size: 2 * 1024 * 1024, type: "image/png" }), null);
assert.equal(logoProblem({ size: 1000, type: "image/gif" }), "Use a PNG or JPG.");
assert.equal(logoProblem({ size: 1000, type: "image/jpeg" }), null);

// the note's count
assert.equal(noteCount(1234), "1,234 of 4,000");
assert.equal(noteCount("abc"), "3 of 4,000");

// a version that is a number or a string
assert.equal(versionText(3), "Version 3");
assert.equal(versionText("3.10.0"), "Version 3.10.0");
assert.equal(versionText(""), "");
assert.equal(versionText(null), "");
assert.equal(forLine(["loki", "agents"]), "For Orchestrator and Pond agents");
assert.equal(forLine(["agents"]), "For Pond agents");

// --- Release 3.10 Task 12: deliveries ------------------------------------------------------------------------------
import {
  actionLabel, ADD_STUDIO, addStudioHint, canPreview, CATCHUP_LINES, connectedText, deliveriesMoving, deliveryLine, driveLink, fileName,
  FILES_WAIT, kindLabel, noticeAction, OPEN_GOOGLE, SAVE_AGAIN, STUDIO_NOT_SET_UP, talkLine, WAIT_TAP,
} from "../src/studioText.ts";

assert.equal(STUDIO_NOT_SET_UP, "Studio not set up yet");
assert.equal(ADD_STUDIO, "Add Studio");
assert.equal(addStudioHint(), "Makes decks, documents and videos from Orchestrator's briefs or yours");
assert.equal(FILES_WAIT, "Files from this agent wait for your tap until you clear its files.");
assert.equal(WAIT_TAP, "Made with outside text: tap to save it");
assert.equal(kindLabel("deck"), "Deck");
assert.equal(kindLabel("document"), "Document");
assert.equal(kindLabel("pdf"), "PDF");
assert.equal(kindLabel("video"), "Video");
assert.equal(fileName("Globex pitch", "deck"), "Globex pitch.pptx");
assert.equal(fileName("Notes", "document"), "Notes.docx");
assert.equal(fileName("Promo", "video"), "Promo.mp4");
assert.equal(fileName("Deck", "pdf"), "Deck.pdf");

// the six states
const d = { title: "Globex pitch", kind: "deck", status: "ready", marked: false, can_save: false };
assert.deepEqual(deliveryLine({ ...d, marked: true, can_save: true }),
  { text: "Globex pitch · Made with outside text: tap to save it", action: "save" });
// last round (A2): a ready row is labelled from its stored status (waiting, with Save), never "saving"
assert.deepEqual(deliveryLine(d), { text: "Globex pitch · waiting to save to your Drive", action: "save" });
assert.deepEqual(deliveryLine({ ...d, drive: "ok" }), { text: "Globex pitch · waiting to save to your Drive", action: "save" });
assert.deepEqual(deliveryLine({ ...d, drive: "connect" }), { text: "Globex pitch · Connect Drive to save", action: "connect" });
assert.deepEqual(deliveryLine({ ...d, drive: "reconnect" }), { text: "Globex pitch · Google access ended. Connect again", action: "connect" });
assert.deepEqual(deliveryLine({ ...d, status: "saving" }), { text: "Globex pitch · saving to your Drive…", action: null });
assert.deepEqual(deliveryLine({ ...d, status: "saved" }), { text: "Globex pitch · saved", action: null });
const failed = deliveryLine({ ...d, status: "failed", error: "Google Drive is busy; wait a few minutes.", can_save: true });
assert.deepEqual(failed, { text: "Globex pitch · Google Drive is busy; wait a few minutes.", action: "again" });
assert.equal(actionLabel("again"), SAVE_AGAIN);
assert.equal(actionLabel("save"), "Save to Google Drive");
assert.equal(actionLabel("connect"), OPEN_GOOGLE);
// one rule: "Save it again" is the button's label only, never the line's words too
assert.ok(!failed.text.toLowerCase().includes("save it again"));
assert.equal(deliveryLine({ ...d, status: "failed", error: null, can_save: true }).text, "Globex pitch · The save did not finish.");
// another owner's delivery: no action (only its owner saves it), and never "your Drive"
assert.deepEqual(deliveryLine({ ...d, mine: false, drive: "connect" }), { text: "Globex pitch · ready", action: null });
assert.equal(deliveryLine({ ...d, status: "failed", error: "x", can_save: false, mine: false }).action, null);
// fix round 1: another owner's failure says neutral words, never that owner's error
assert.deepEqual(deliveryLine({ ...d, status: "failed", error: "Your Google Drive is full. Free some space first.", can_save: false, mine: false }),
  { text: "Globex pitch · The save did not finish.", action: null });
// a failure a retry cannot fix: the server sends can_save false, so no Save it again
assert.deepEqual(deliveryLine({ ...d, status: "failed", error: "The file is no longer in the agent's files.", can_save: false }),
  { text: "Globex pitch · The file is no longer in the agent's files.", action: null });
assert.equal(canPreview("pdf"), true);
assert.equal(canPreview("video"), true);
assert.equal(canPreview("deck"), false);

// the Talk box's line: "<title>.<ext> · saving to your Drive…" / "· saved" / "· Download · Save to Google Drive"
assert.deepEqual(talkLine(d), { text: "Globex pitch.pptx", action: "save", buttons: true });
assert.deepEqual(talkLine({ ...d, status: "saving" }), { text: "Globex pitch.pptx · saving to your Drive…", action: null, buttons: false });
assert.deepEqual(talkLine({ ...d, status: "saved" }), { text: "Globex pitch.pptx · saved", action: null, buttons: false });
assert.deepEqual(talkLine({ ...d, marked: true, can_save: true }), { text: "Globex pitch.pptx", action: "save", buttons: true });

// polling: only while one saves or is about to
assert.equal(deliveriesMoving([{ status: "saved", marked: false }]), false);
assert.equal(deliveriesMoving([{ status: "saving", marked: false }]), true);
assert.equal(deliveriesMoving([{ status: "ready", marked: false }], "ok"), true);
assert.equal(deliveriesMoving([{ status: "ready", marked: false }], "connect"), false);
assert.equal(deliveriesMoving([{ status: "ready", marked: true }], "ok"), false);

// the Drive link: Google's own https address only
assert.equal(driveLink("https://drive.google.com/file/d/abc/view"), "https://drive.google.com/file/d/abc/view");
assert.equal(driveLink("https://docs.google.com/presentation/d/abc"), "https://docs.google.com/presentation/d/abc");
assert.equal(driveLink("javascript:alert(1)"), null);
assert.equal(driveLink("http://drive.google.com/x"), null);
assert.equal(driveLink("https://drive.google.com.evil.example/x"), null);
assert.equal(driveLink(null), null);

// a file notice's action, from its kind and words
assert.equal(noticeAction("file_ready", "Saving to your Drive…"), null);
assert.equal(noticeAction("file_ready", WAIT_TAP), "save");
assert.equal(noticeAction("file_ready", `${WAIT_TAP}\nFiles from this agent wait for your tap until you clear its files.`), "save");
assert.equal(noticeAction("file_ready", "Connect Drive to save"), "connect");
assert.equal(noticeAction("file_wait", "Google access ended. Connect again"), "connect");
assert.equal(noticeAction("file_wait", "Google access ended. Connect again in Settings → Google."), "connect");
assert.equal(noticeAction("file_wait", "Drive is not connected. Connect it in Settings → Google."), "connect");
assert.equal(noticeAction("file_wait", "Google Drive is busy; wait a few minutes."), "again");
assert.equal(noticeAction("file_wait", "The file changed since it was made; ask the agent to hand it over again.", true), null);
assert.equal(noticeAction("file_wait", "Google Drive is busy; wait a few minutes.", false), "again");
assert.equal(noticeAction("file_saved", "Saved to your Drive"), null);
assert.equal(noticeAction("agent_reply", WAIT_TAP), null);

// Catch-up's three fixed lines
assert.equal(CATCHUP_LINES.file_ready("Globex pitch"), "Ready: Globex pitch");
assert.equal(CATCHUP_LINES.file_saved("Globex pitch"), "Saved to your Drive: Globex pitch");
assert.equal(CATCHUP_LINES.file_wait("Globex pitch"), "Waiting for your tap: Globex pitch");

// the Calendar tab after Google's redirect
assert.equal(connectedText(true), "Google Calendar and Drive are connected.");
assert.equal(connectedText(false), "Google Calendar is connected.");
assert.equal(DRIVE_DENIED, "Google did not grant Drive access; tap Connect again and allow Drive");
assert.equal(OPEN_GOOGLE, "Open Settings → Google");

// no exported string (except BANNED_STUDIO), nor what the helpers say, holds a word the owner never needs to know
const words = [...BANNED_STUDIO, ...BANNED];
const says = (s: string, w: string) => (w === "image" ? /\bimage\b/i.test(s) : s.toLowerCase().includes(w.toLowerCase()));
const shown: string[] = [];
for (const [name, value] of Object.entries(text)) {
  if (name === "BANNED_STUDIO") continue;
  if (typeof value === "string") shown.push(value);
}
shown.push(driveLine({ connected: true, status: "ok" }), driveLine({ connected: false, status: "reconnect" }),
  driveLine({ connected: false, status: null }), brandWrittenBy({ outside: true, written_by: null }), staleLine(null),
  brandHint(null, "ORBIT"), logoProblem({ size: 9e9, type: "image/png" }) ?? "", logoProblem({ size: 1, type: "x" }) ?? "",
  text.orchSwitchSaid("pitch-deck", true), text.orchSwitchSaid("pitch-deck", false), forLine(["loki"]),
  text.brandLead(), text.addStudioHint(),
  ...["ready", "saving", "saved", "failed"].flatMap((status) => [true, false].map((marked) => deliveryLine({ ...d, status, marked, error: "x" }).text)),
  deliveryLine({ ...d, drive: "connect" }).text, deliveryLine({ ...d, drive: "reconnect" }).text, talkLine(d).text,
  actionLabel("save"), actionLabel("again"), actionLabel("connect"), kindLabel("deck"), kindLabel("pdf"), connectedText(true),
  ...Object.values(CATCHUP_LINES).map((f) => f("t")));
for (const s of shown) for (const w of words) assert.ok(!says(s, w), `"${s}" says "${w}"`);
assert.ok(shown.length > 20);

// fix round 1: the words rule is app-wide: Chat's attachment words say "picture", never "image". Every sentence-like
// string literal (one with a space) in those files is checked; class lists are skipped and MIME types have no space.
import { readFileSync } from "node:fs";
import { readLine } from "../src/chatFiles.ts";
for (const f of ["../src/screens/ChatFiles.tsx", "../src/chatFiles.ts"]) {
  const src = readFileSync(new URL(f, import.meta.url), "utf8").replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
  const literals = [...src.matchAll(/"([^"\n]*)"|`([^`]*)`/g)]
    .filter((m) => !src.slice(Math.max(0, m.index - 12), m.index).includes("className="))  // class lists are not words
    .map((m) => m[1] ?? m[2]).filter((t) => t.includes(" "));
  assert.ok(literals.length > 5, f);
  for (const t of literals) for (const w of words) assert.ok(!says(t, w) && !/\bimages\b/i.test(t), `${f}: "${t}" says "${w}"`);
}
const pic = { id: "a", name: "site-photo.jpg", kind: "jpg", status: "ready", summary: "", removed: false } as never;
assert.equal(readLine([pic], "Claude", true), "Read: site-photo.jpg (picture)");

// final review I1: a PDF opens inside the app (a fetch with the app's sign-in, a blob: frame), never in a tab of its own
import { CLOSE_PREVIEW, PREVIEW_FAILED, PREVIEW_LOADING } from "../src/studioText.ts";
assert.equal(CLOSE_PREVIEW, "Close");
assert.equal(PREVIEW_LOADING, "Opening…");
assert.equal(PREVIEW_FAILED, "Couldn't open the file. Download it instead.");
for (const s of [CLOSE_PREVIEW, PREVIEW_LOADING, PREVIEW_FAILED]) for (const w of words) assert.ok(!says(s, w), `"${s}" says "${w}"`);
{
  const src = readFileSync(new URL("../src/screens/Deliveries.tsx", import.meta.url), "utf8");
  assert.ok(src.includes("pondApi.previewBlob(") && src.includes("URL.createObjectURL(") && src.includes("URL.revokeObjectURL("));
  assert.ok(src.includes("<iframe className=\"pdf-view\""), "the PDF shows in a frame inside the app");
  assert.ok(!/previewUrl\([^)]*\)\}\s*target="_blank"/.test(src), "a PDF preview never opens a tab of its own");
}

// follow-up 2: another agent's words in the instructions or a skill keep the files waiting until saved as the owner's
{
  const t = text as typeof text & Record<string, unknown>;
  assert.equal(t.INSTRUCTIONS_FROM_AGENT, "Its instructions came partly from another agent: save them as yours on this page to stop the wait.");
  assert.equal(text.skillFromAgent("globex-style"),
    "The skill globex-style came partly from another agent: save it as yours in Settings → Skills to stop the wait.");
  assert.equal(text.SAVE_THEM_AS_YOURS, "Save as yours");
  assert.deepEqual(text.fromAgents(["email", "calendar:abc", "agent:nova", "tracker", "sandbox", "brand"]),
    ["agent:nova", "tracker"]);
  assert.deepEqual(text.fromAgents(undefined), []);
  for (const s of [text.INSTRUCTIONS_FROM_AGENT, text.skillFromAgent("x"), text.SKILL_FROM_AGENT, text.SAVE_THEM_AS_YOURS])
    for (const w of words) assert.ok(!says(s, w), `"${s}" says "${w}"`);
  const tabs = readFileSync(new URL("../src/screens/PondAgentTabs.tsx", import.meta.url), "utf8");
  assert.ok(/instructions_from_agents[\s\S]{0,200}\{INSTRUCTIONS_FROM_AGENT\}[\s\S]{0,300}setAskMine\(true\)/.test(tabs));
  assert.ok(/pondApi\.change\(agent\.id, agent\.version, \{ instructions: agent\.instructions/.test(tabs));
  const skillPage = readFileSync(new URL("../src/screens/SkillSettings.tsx", import.meta.url), "utf8");
  assert.ok(/fromAgents\(skill\.outside_sources\)[\s\S]{0,200}\{SKILL_FROM_AGENT\}/.test(skillPage));
}

// follow-up 3: N4 (what keeps the files waiting, named), N5 (the instructions shown first), N6 (the files count),
// N7 (whole parts)
{
  assert.equal(text.originWords(["email"]), "email");
  assert.equal(text.originWords(["email", "apollo"]), "email or Apollo");
  assert.equal(text.originWords(["calendar", "email", "apollo"]), "your calendar, email or Apollo");
  assert.equal(text.skillMarked("globex-style", ["email", "apollo"]),
    "Files made with the skill globex-style wait for your tap: it was written after reading email or Apollo. Detach it, or write a new skill, to stop the wait.");
  assert.equal(text.instructionsMarked(["email"]),
    "Files it makes wait for your tap: its instructions were written after reading email. Restore a version from before that, or make a new agent, to stop the wait.");
  assert.equal(text.SKILL_ORIGIN_WAIT, "Studio files made with this skill wait for your tap.");
  assert.equal(text.MINE_TITLE, "Save these instructions as yours?");
  assert.equal(text.MINE_BODY, "Read them first. Once they are yours, files made with them no longer wait for your tap.");
  assert.equal(text.THESE_ARE_MINE, "These are mine");
  assert.ok(text.SKILL_FROM_AGENT.endsWith("(its steps and files)."));
  for (const s of [text.skillMarked("x", ["email", "apollo", "calendar", "sandbox", "brand"]), text.instructionsMarked(["brand"]),
    text.SKILL_ORIGIN_WAIT, text.MINE_TITLE, text.MINE_BODY, text.THESE_ARE_MINE, text.SKILL_FROM_AGENT])
    for (const w of words) assert.ok(!says(s, w), `"${s}" says "${w}"`);
  const tabs = readFileSync(new URL("../src/screens/PondAgentTabs.tsx", import.meta.url), "utf8");
  assert.ok(tabs.includes("agent.files_marked && !recordWait &&"), "Clear its files only when the files alone are the reason");
  assert.ok(/<ConfirmDialog title=\{MINE_TITLE\}[\s\S]{0,200}confirm=\{THESE_ARE_MINE\}[\s\S]{0,200}<pre className="pond-mine-text">\{agent\.instructions/.test(tabs));
  const skillPage = readFileSync(new URL("../src/screens/SkillSettings.tsx", import.meta.url), "utf8");
  assert.ok(skillPage.includes("{ body: f.body, files: f.files }") && skillPage.includes("{SKILL_ORIGIN_WAIT}"));
  const { draftedFrom } = await import("../src/pondText.ts");
  assert.equal(draftedFrom("agent:emailer"), "Drafted from: text read in this run");
  assert.equal(draftedFrom("history:email"), "Drafted from: an email (earlier in this conversation)");
}

// last round (A1): shipped skills for Pond agents can be attached (shipped rows are builtin too); the orchestrator's
// own, hidden and archived ones cannot
{
  const base = { builtin: false, archived_at: null, name: "x" };
  assert.equal(text.attachableToAgent({ ...base, builtin: true, shipped: true, for: ["agents"], name: "make-a-deck" }), true);
  assert.equal(text.attachableToAgent({ ...base, builtin: true, shipped: true, for: ["loki", "agents"], name: "pptx" }), true);
  assert.equal(text.attachableToAgent({ ...base, builtin: true, shipped: true, for: ["loki"], name: "ask-the-studio" }), false);
  assert.equal(text.attachableToAgent({ ...base, builtin: true, shipped: true, for: ["loki"], name: "build-an-agent" }), false);
  assert.equal(text.attachableToAgent({ ...base, builtin: true, name: "build-an-agent" }), false);
  assert.equal(text.attachableToAgent({ ...base }), true);
  assert.equal(text.attachableToAgent({ ...base, hidden_by_shipped: true }), false);
  assert.equal(text.attachableToAgent({ ...base, archived_at: "2026-12-01T00:00:00Z" }), false);
  const tabs = readFileSync(new URL("../src/screens/PondAgentTabs.tsx", import.meta.url), "utf8");
  assert.ok(tabs.includes("filter((s) => attachableToAgent(s) &&"), "the attach picker uses attachableToAgent");
}

// last round: I-1 (a sandbox-only mark keeps nothing waiting) and M-1 (the confirm's words stay true)
{
  assert.deepEqual(text.waitOrigins(["sandbox"]), []);
  assert.deepEqual(text.waitOrigins(["sandbox", "email", "calendar:abc", "agent:nova", "Apollo"]), ["email", "calendar", "apollo"]);
  assert.equal(text.mineBody([]), text.MINE_BODY);
  assert.equal(text.mineBody(["email"]),
    "Read them first. They were also written after reading email, so files made with them still wait for your tap.");
  for (const w of words) assert.ok(!says(text.mineBody(["email", "apollo"]), w));
  const skillPage = readFileSync(new URL("../src/screens/SkillSettings.tsx", import.meta.url), "utf8");
  assert.ok(skillPage.includes("waitOrigins(skill.outside_sources).length > 0 && <p className=\"small muted\">{SKILL_ORIGIN_WAIT}"));
  const tabs = readFileSync(new URL("../src/screens/PondAgentTabs.tsx", import.meta.url), "utf8");
  assert.ok(tabs.includes("body={mineBody(agent.instructions_marked ?? [])}"));
}

console.log("check-studio: ok");
