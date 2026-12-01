// Release 3.9 Task 10: Settings → Skills. The skills library (Pond's own build-an-agent marked "Built in", read
// only), New skill (name, when to use it, steps, extra files), Paste a SKILL.md and Upload (.md or .zip) which fill the
// same form through /skills/import (nothing is saved until Save), editing with versions and Restore, Archive and Bring
// back; then the orchestrator's own skills (attach, detach, pin). Skill text is shown as plain text only, never as
// HTML.
// Release 3.10 Task 11: the skills shipped with Pond come first, read only, with the "Shipped with Pond" badge and their
// attribution line; a database skill a shipped one hides says so; the orchestrator's list has an on/off switch for each
// shipped orchestrator skill (build-an-agent's is always on). A version is a number or a shipped skill's own label
// ("3.10.0").
import { useCallback, useEffect, useRef, useState } from "react";
import {
  errorText, skillsApi, type OrchSkill, type PondSkill, type PondSkillFields, type PondSkillFull, type PondSkillVersion,
} from "../api";
import { ConfirmDialog } from "../ConfirmDialog";
import { Icon } from "../icons";
import { setLeaveGuard } from "../leaveGuard";
import { Fold } from "../PondCard";
import { bytesLabel, NEW_WORDS, SKILL_NAME_HINT, skillNameProblem, versionLine } from "../pondText";
import { orchName } from "../orchestrator.ts";
import {
  ALWAYS_ON, forLine, fromAgents, orchSwitchSaid, SAVE_THEM_AS_YOURS, SHIPPED_BADGE, SHIPPED_HIDDEN, SHIPPED_NOTE, SKILL_FROM_AGENT,
  SKILL_ORIGIN_WAIT, versionText, waitOrigins,
} from "../studioText";

const DESCRIPTION_MAX = 1024;
const BODY_MAX = 20_000;
const FILES_MAX = 10;
const FILES_BYTES = 200 * 1024;
const EMPTY: PondSkillFields = { name: "", description: "", body: "", files: [] };
const bytesOf = (s: string) => new TextEncoder().encode(s).length;
const same = (a: PondSkillFields, b: PondSkillFields) => JSON.stringify(a) === JSON.stringify(b);
const fieldsOf = (s: PondSkillFull): PondSkillFields => ({ name: s.name, description: s.description, body: s.body, files: s.files });

/** What blocks saving, in the server's words where it has them (it checks again and has the final say). */
function formProblem(f: PondSkillFields): string | null {
  const name = skillNameProblem(f.name);
  if (name) return name;
  if (!f.description.trim()) return "Say when to use it.";
  if (!f.body.trim()) return "Write the steps.";
  if (f.files.reduce((n, x) => n + bytesOf(x.text), 0) > FILES_BYTES) return "The other files can be at most 200 KB together.";
  return null;
}

type View = { kind: "list" } | { kind: "new"; start: PondSkillFields; via: "screen" | "import"; problem: string | null }
  | { kind: "open"; id: string };

/** The form for a new skill and for a change. `base` is what is saved (EMPTY for a new one): dirty is any difference. */
function SkillForm({ base, start, readOnly, busy, onSave, onCancel, saveWord, notice, problemNote, dirtyRef }: {
  base: PondSkillFields; start: PondSkillFields; readOnly: boolean; busy: boolean; saveWord: string;
  onSave: (f: PondSkillFields) => Promise<void>; onCancel: () => void; notice: string | null; problemNote: string | null;
  dirtyRef: React.MutableRefObject<boolean>;
}) {
  const [f, setF] = useState<PondSkillFields>(start);
  const [error, setError] = useState<string | null>(null);
  const [path, setPath] = useState("");
  const [fileText, setFileText] = useState("");
  const [adding, setAdding] = useState(false);
  const dirty = !same(f, base);
  dirtyRef.current = dirty && !readOnly;
  const nameErr = f.name ? skillNameProblem(f.name) : null;
  const total = f.files.reduce((n, x) => n + bytesOf(x.text), 0);
  const set = (k: "name" | "description" | "body") => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => setF({ ...f, [k]: e.target.value });
  const addFile = () => {
    const p = path.trim();
    if (!p) { setError("Give the file a path, like scripts/run.sh."); return; }
    if (f.files.some((x) => x.path === p)) { setError("Two files have the same path."); return; }
    if (f.files.length >= FILES_MAX) { setError(`A skill can have at most ${FILES_MAX} files besides its SKILL.md.`); return; }
    setF({ ...f, files: [...f.files, { path: p, text: fileText }].sort((a, b) => a.path.localeCompare(b.path)) });
    setPath(""); setFileText(""); setAdding(false); setError(null);
  };
  const save = async () => {
    const problem = formProblem(f);
    if (problem) { setError(problem); return; }
    setError(null);
    try { await onSave(f); } catch (e) { setError(errorText(e, "Couldn't save the skill. Try again.")); }
  };
  if (readOnly) return (
    <div className="pond-tab-body skill-form">
      <div><p className="move-label">When to use it</p><p className="pond-card-text skill-ro">{f.description}</p></div>
      <div><p className="move-label">Steps</p><pre className="pond-card-pre">{f.body}</pre></div>
      {f.files.length > 0 && <div className="skill-files"><p className="move-label">Extra files</p>
        <ul className="pond-list">{f.files.map((x) => <li key={x.path} className="pond-row skill-file"><div className="grow pond-row-text">
          <span className="pond-file-name">{x.path}</span><span className="small muted">{bytesLabel(bytesOf(x.text))}</span>
          <Fold label={NEW_WORDS.showText}><pre className="pond-card-pre pond-code">{x.text}</pre></Fold></div></li>)}</ul></div>}
      <div role="status" aria-live="polite">{notice && <p className="note small skill-saved"><Icon name="checkOk" size={16} />{notice}</p>}</div>
    </div>
  );
  return (
    <form className="pond-tab-body skill-form" onSubmit={(e) => { e.preventDefault(); if (dirty) void save(); }}>
      {problemNote && <p className="note note-warn small" role="status">{problemNote} Fix it here, then save.</p>}
      <label>Name
        <input value={f.name} maxLength={64} autoComplete="off" onChange={set("name")} aria-invalid={!!nameErr} />
        <span className={`small${nameErr ? " ind-text-bad" : " muted"}`}>{nameErr ?? SKILL_NAME_HINT}</span>
      </label>
      <label>When to use it
        <textarea rows={3} value={f.description} maxLength={DESCRIPTION_MAX} onChange={set("description")}
          placeholder="After a sales call, when a follow-up email is due." />
        <span className="small muted">Agents read this to decide when the skill fits. {f.description.length.toLocaleString()} of {DESCRIPTION_MAX.toLocaleString()}.</span>
      </label>
      <label>Steps
        <textarea className="pond-instructions-box" rows={12} value={f.body} maxLength={BODY_MAX} onChange={set("body")}
          placeholder={"1. Read the call notes.\n2. Write three short paragraphs.\n3. End with the next step and a date."} />
        <span className="small muted">{f.body.length.toLocaleString()} of {BODY_MAX.toLocaleString()} characters.</span>
      </label>
      <div className="skill-files">
        <p className="skill-files-head"><b className="grow">Extra files</b>
          <span className="small muted">{f.files.length} of {FILES_MAX} · {bytesLabel(total)} of 200 KB</span></p>
        {f.files.length === 0 && <p className="small muted">None. Scripts, templates or examples the steps use, text only.</p>}
        {f.files.length > 0 && <ul className="pond-list">{f.files.map((x) => (
          <li key={x.path} className="pond-row skill-file">
            <div className="grow pond-row-text">
              <span className="pond-file-name">{x.path}</span><span className="small muted">{bytesLabel(bytesOf(x.text))}</span>
              <Fold label={NEW_WORDS.showText}><pre className="pond-card-pre pond-code">{x.text}</pre></Fold>
            </div>
            <button type="button" onClick={() => setF({ ...f, files: f.files.filter((y) => y.path !== x.path) })}>Remove</button>
          </li>
        ))}</ul>}
        {adding ? <div className="skill-add-file">
          <label>Path<input value={path} maxLength={120} placeholder="scripts/run.sh" onChange={(e) => setPath(e.target.value)} /></label>
          <label>Text<textarea rows={5} value={fileText} onChange={(e) => setFileText(e.target.value)} /></label>
          <div className="row"><button type="button" onClick={addFile}>Add the file</button>
            <button type="button" className="link" onClick={() => { setAdding(false); setPath(""); setFileText(""); }}>Cancel</button></div>
        </div> : <button type="button" className="link strong skill-add-btn" disabled={f.files.length >= FILES_MAX} onClick={() => setAdding(true)}>
          <Icon name="plus" size={14} />Add a file</button>}
      </div>
      {error && <p className="note note-error small" role="alert">{error}</p>}
      <div role="status" aria-live="polite">{notice && !dirty && <p className="note small skill-saved"><Icon name="checkOk" size={16} />{notice}</p>}</div>
      <div className="row">
        <button type="submit" className="primary" disabled={!dirty || busy}>{busy ? "Saving…" : saveWord}</button>
        <button type="button" disabled={busy} onClick={onCancel}>{dirty ? "Cancel" : "Back to skills"}</button>
      </div>
    </form>
  );
}

/** One skill: its form, Archive or Bring back, its versions with Restore. The built-in is read only. */
function SkillPage({ id, notice: first, onBack, onChanged, dirtyRef }: {
  id: string; notice: string | null; onBack: (notice?: string) => void; onChanged: () => void; dirtyRef: React.MutableRefObject<boolean>;
}) {
  const [skill, setSkill] = useState<PondSkillFull | null>(null);
  const [versions, setVersions] = useState<PondSkillVersion[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(first);
  const [busy, setBusy] = useState(false);
  const [ask, setAsk] = useState<{ kind: "archive" } | { kind: "restore"; version: number } | null>(null);
  const [formKey, setFormKey] = useState(0);
  const load = useCallback(async () => {
    try {
      const s = (await skillsApi.get(id)).skill;
      setSkill(s);
      if (!s.builtin) setVersions((await skillsApi.versions(id)).versions);
    } catch (e) { setError(errorText(e, "Couldn't load the skill.")); }
  }, [id]);
  useEffect(() => { void load(); }, [load]);
  if (!skill) return error ? <p className="note note-error small" role="alert">{error}</p> : <p className="small muted">Loading…</p>;
  const archived = skill.archived_at !== null;
  const base = fieldsOf(skill);
  const save = async (f: PondSkillFields, asYours = false) => {
    setBusy(true);
    try {
      // Save as yours: the steps and the files, unchanged, are the owner's own now (follow-up 3, N6: the files count
      // too)
      const changed: Partial<PondSkillFields> = asYours ? { body: f.body, files: f.files } : {};
      (Object.keys(f) as (keyof PondSkillFields)[]).forEach((k) => { if (JSON.stringify(f[k]) !== JSON.stringify(base[k])) Object.assign(changed, { [k]: f[k] }); });
      const s = (await skillsApi.change(skill.id, Number(skill.version), changed)).skill;
      setSkill(s);
      setVersions((await skillsApi.versions(id)).versions);
      setNotice(s.version === skill.version ? "Nothing changed." : `Saved as version ${s.version}.`);
      setFormKey((k) => k + 1);
      onChanged();
    } finally { setBusy(false); }
  };
  const confirm = async () => {
    if (!ask) return;
    setBusy(true);
    setError(null);
    try {
      if (ask.kind === "archive") {
        await skillsApi.archive(skill.id, true);
        onChanged();
        onBack(`Archived ${skill.name}. Bring it back from Archived below.`);
        return;
      }
      const s = (await skillsApi.restore(skill.id, ask.version)).skill;
      setSkill(s);
      setVersions((await skillsApi.versions(id)).versions);
      setNotice(`Restored version ${ask.version}: saved as version ${s.version}.`);
      setFormKey((k) => k + 1);
      onChanged();
    } catch (e) {
      setError(errorText(e, "Couldn't do that. Try again."));
    } finally { setBusy(false); setAsk(null); }
  };
  const bringBack = async () => {
    setBusy(true);
    setError(null);
    try { setSkill((await skillsApi.archive(skill.id, false)).skill); setNotice(`${skill.name} is back.`); onChanged(); }
    catch (e) { setError(errorText(e, "Couldn't bring it back.")); }
    finally { setBusy(false); }
  };
  return (
    <div className="card skill-page">
      <div className="skill-page-head">
        <h2 className="grow pond-file-name">{skill.name}</h2>
        {skill.builtin ? <span className="pill pill-accent">{skill.shipped ? (skill.badge || SHIPPED_BADGE) : NEW_WORDS.builtIn}</span>
          : <span className="small muted">{versionText(skill.version)}</span>}
        {archived && <span className="pill pill-idle">Archived</span>}
      </div>
      {skill.builtin && <p className="small muted">{skill.name === "build-an-agent" ? NEW_WORDS.builtInNote
        : [forLine(skill.for), versionText(skill.version), SHIPPED_NOTE].filter(Boolean).join(" · ")}</p>}
      {skill.shipped && skill.attribution && <p className="small muted skill-attribution">{skill.attribution}</p>}
      {skill.outside_sources.length > 0 && <p className="card-suggested"><Icon name="alert" size={14} />
        <span>Written after reading outside text. Check the steps before you use it.</span></p>}
      {!skill.builtin && waitOrigins(skill.outside_sources).length > 0 && <p className="small muted">{SKILL_ORIGIN_WAIT}</p>}
      {/* follow-up 2: another agent's words in it keep files made with it waiting until the owner saves it as their
          own */}
      {!skill.builtin && fromAgents(skill.outside_sources).length > 0 && <div className="note small note-warn pond-files-marked">
        <Icon name="alert" size={16} /><span className="grow">{SKILL_FROM_AGENT}</span>
        <button type="button" className="link strong" disabled={busy || archived} onClick={() => void save(base, true)}>
          {SAVE_THEM_AS_YOURS}</button></div>}
      {archived && <div className="note small skill-archived"><span className="grow">Archived: agents read it as gone. Bring it back to change it.</span>
        <button type="button" className="primary" disabled={busy} onClick={bringBack}>Bring back</button></div>}
      <SkillForm key={formKey} base={base} start={base} readOnly={skill.builtin || archived} busy={busy} saveWord="Save"
        onSave={save} onCancel={() => onBack()} notice={notice} problemNote={null} dirtyRef={dirtyRef} />
      {(skill.builtin || archived) && <button type="button" onClick={() => onBack()}>Back to skills</button>}
      {!skill.builtin && <>
        <h3>Versions</h3>
        <ul className="pond-list">{versions.map((v) => (
          <li key={v.version} className="pond-row">
            <span className="grow small">{versionLine(v)}</span>
            {v.version === skill.version ? <span className="pill pill-accent">Current</span>
              : !archived && <button type="button" disabled={busy} onClick={() => setAsk({ kind: "restore", version: v.version })}>Restore</button>}
          </li>
        ))}</ul>
        {!archived && <div className="pond-wipe"><button type="button" className="danger" disabled={busy} onClick={() => setAsk({ kind: "archive" })}>Archive</button>
          <span className="small muted">Hidden from agents and {orchName()}; its versions are kept.</span></div>}
      </>}
      {error && <p className="note note-error small" role="alert">{error}</p>}
      {ask?.kind === "archive" && <ConfirmDialog title={NEW_WORDS.archiveSkillTitle} body={NEW_WORDS.archiveSkillBody} confirm="Archive" danger busy={busy}
        onConfirm={confirm} onClose={() => setAsk(null)} />}
      {ask?.kind === "restore" && <ConfirmDialog title="Restore this version?" body={`Version ${ask.version}: ${NEW_WORDS.restoreSkillBody}`}
        confirm="Restore" busy={busy} onConfirm={confirm} onClose={() => setAsk(null)} />}
    </div>
  );
}

/** The orchestrator's own skills: build-an-agent always on, then the ones attached (each pinned to latest or a version). */
function OrchSkills({ library, reloadKey }: { library: PondSkill[]; reloadKey: number }) {
  const [rows, setRows] = useState<OrchSkill[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ text: string; error?: boolean } | null>(null);
  useEffect(() => {
    skillsApi.orch().then((r) => setRows(r.skills)).catch((e) => setNote({ text: errorText(e, `Couldn't load ${orchName()}'s skills.`), error: true }));
  }, [reloadKey]);
  const mine = (rows ?? []).filter((s) => !s.builtin && !s.shipped);
  // Release 3.10: the shipped orchestrator skills (build-an-agent first), each with its switch; local until the list
  // reloads
  const [flipped, setFlipped] = useState<Record<string, boolean>>({});
  const shipped = library.filter((s) => s.shipped && s.loki_on !== null && s.loki_on !== undefined);
  const isOn = (s: PondSkill) => s.name === "build-an-agent" || (flipped[s.name] ?? !!s.loki_on);
  const flip = async (s: PondSkill) => {
    const on = !isOn(s);
    setBusy(true);
    setNote(null);
    try {
      await skillsApi.setOrchShipped(s.name, on);
      setFlipped((m) => ({ ...m, [s.name]: on }));
      setNote({ text: orchSwitchSaid(s.name, on) });
    } catch (e) { setNote({ text: errorText(e, `Couldn't change ${orchName()}'s skills.`), error: true }); }
    finally { setBusy(false); }
  };
  const save = async (next: { skill_id: string; pin: number | null }[], said: string) => {
    setBusy(true);
    setNote(null);
    try { setRows((await skillsApi.setOrch(next)).skills); setNote({ text: said }); }
    catch (e) { setNote({ text: errorText(e, `Couldn't change ${orchName()}'s skills.`), error: true }); }
    finally { setBusy(false); }
  };
  const plain = mine.map((s) => ({ skill_id: s.skill_id, pin: s.pin }));
  const attachable = library.filter((s) => !s.builtin && !s.shipped && !s.hidden_by_shipped && !s.archived_at
    && !mine.some((m) => m.skill_id === s.id));
  return (
    <div className="card">
      <h2>{NEW_WORDS.orchHead}</h2>
      <p className="small muted">{NEW_WORDS.orchLead}</p>
      {rows === null ? <p className="small muted">Loading…</p> : <ul className="pond-list">
        {shipped.length === 0 && <li className="pond-row"><div className="grow pond-row-text"><b>build-an-agent</b>
          <span className="small muted">How {orchName()} drafts an agent with you.</span></div><span className="pill pill-accent">{ALWAYS_ON}</span></li>}
        {shipped.map((s) => {
          const always = s.name === "build-an-agent";
          return (
            <li key={s.id} className="pond-row">
              <div className="grow pond-row-text"><b className="pond-file-name">{s.name}</b>
                <span className="small muted skill-desc">{always ? `How ${orchName()} drafts an agent with you.` : s.description}</span>
                <span className="small muted">{always ? ALWAYS_ON : SHIPPED_BADGE}</span></div>
              <button type="button" role="switch" aria-checked={isOn(s)} aria-label={`${orchName()} uses ${s.name}`}
                disabled={busy || always} className={`toggle${isOn(s) ? " on" : ""}`} onClick={() => void flip(s)}><span className="knob" /></button>
            </li>
          );
        })}
        {mine.length === 0 && shipped.length === 0 && <li className="small muted">{NEW_WORDS.noOrchSkills}</li>}
        {mine.map((s, i) => {
          const latest = Math.max(1, Math.floor(Number(library.find((x) => x.id === s.skill_id)?.version ?? s.version ?? 1)) || 1);
          return (
            <li key={s.skill_id} className="pond-row">
              <div className="grow pond-row-text"><b>{s.name ?? "archived or gone"}</b>
                {s.description && <span className="small muted skill-desc">{s.description}</span>}</div>
              <select aria-label={`Version of ${s.name ?? "this skill"} for ${orchName()}`} value={s.pin ?? ""} disabled={busy || s.missing}
                onChange={(e) => save(plain.map((p, n) => (n === i ? { ...p, pin: e.target.value ? Number(e.target.value) : null } : p)),
                  `${orchName()} uses ${s.name} at ${e.target.value ? `version ${e.target.value}` : "its latest version"}.`)}>
                <option value="">Latest</option>
                {Array.from({ length: latest }, (_, n) => latest - n).map((v) => <option key={v} value={v}>Version {v}</option>)}
              </select>
              <button type="button" disabled={busy} onClick={() => save(plain.filter((_, n) => n !== i), `Detached ${s.name ?? "it"} from ${orchName()}.`)}>Detach</button>
            </li>
          );
        })}
      </ul>}
      <div role="status" aria-live="polite">{note && !note.error && <p className="note small skill-saved"><Icon name="checkOk" size={16} />{note.text}</p>}</div>
      {note?.error && <p className="note note-error small" role="alert">{note.text}</p>}
      {attachable.length > 0 && <Fold label={`Attach to ${orchName()} (${attachable.length})`}>
        <ul className="pond-list">{attachable.map((s) => (
          <li key={s.id} className="pond-row"><div className="grow pond-row-text"><b>{s.name}</b><span className="small muted skill-desc">{s.description}</span></div>
            <button type="button" disabled={busy} onClick={() => save([...plain, { skill_id: s.id, pin: null }], `Attached ${s.name} to ${orchName()}.`)}>Attach</button></li>
        ))}</ul>
      </Fold>}
    </div>
  );
}

export default function SkillSettings() {
  const [skills, setSkills] = useState<PondSkill[] | null>(null);
  const [limit, setLimit] = useState<{ used: number; max: number } | null>(null);
  const [view, setView] = useState<View>({ kind: "list" });
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pasting, setPasting] = useState(false);
  const [pasted, setPasted] = useState("");
  const [busy, setBusy] = useState(false);
  const [askLeave, setAskLeave] = useState<View | null>(null);
  const [orchKey, setOrchKey] = useState(0);
  const picker = useRef<HTMLInputElement>(null);
  const dirty = useRef(false);

  const load = useCallback(async () => {
    try { const r = await skillsApi.list(); setSkills(r.skills); setLimit(r.limit); }
    catch (e) { setError(errorText(e, "Couldn't load the skills.")); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  // Unsaved skill edits: Back, the nav, a link or a reload ask first (App's leaving dialog).
  useEffect(() => {
    setLeaveGuard(() => dirty.current, { title: NEW_WORDS.discardSkillTitle, body: NEW_WORDS.discardSkillBody });
    const onUnload = (e: BeforeUnloadEvent) => { if (dirty.current) e.preventDefault(); };
    addEventListener("beforeunload", onUnload);
    return () => { setLeaveGuard(null); removeEventListener("beforeunload", onUnload); };
  }, []);

  /** Go to another view; with unsaved edits, ask first. */
  const go = (v: View, said: string | null = null) => {
    if (dirty.current) { setAskLeave(v); return; }
    dirty.current = false;
    setNotice(said);
    setError(null);
    setView(v);
    window.scrollTo?.(0, 0);
  };
  const changed = () => { void load(); setOrchKey((k) => k + 1); };

  const fromImport = async (read: () => Promise<{ skill: PondSkillFields; problem: string | null }>) => {
    setBusy(true);
    setError(null);
    try {
      const r = await read();
      setPasting(false);
      setPasted("");
      go({ kind: "new", start: { ...EMPTY, ...r.skill, files: r.skill.files ?? [] }, via: "import", problem: r.problem });
    } catch (e) {
      setError(errorText(e, "Couldn't read that skill."));
    } finally {
      setBusy(false);
      if (picker.current) picker.current.value = "";
    }
  };
  const create = async (f: PondSkillFields) => {
    if (view.kind !== "new") return;
    setBusy(true);
    try {
      const s = (await skillsApi.create(f, view.via)).skill;
      dirty.current = false;
      changed();
      setView({ kind: "open", id: s.id });
      setNotice(`Added ${s.name} as version 1.`);
    } finally { setBusy(false); }
  };

  const live = (skills ?? []).filter((s) => !s.archived_at);
  const archived = (skills ?? []).filter((s) => s.archived_at);
  const full = limit !== null && limit.used >= limit.max;
  const bringBack = async (s: PondSkill) => {
    setBusy(true);
    try { await skillsApi.archive(s.id, false); setNotice(`${s.name} is back.`); changed(); }
    catch (e) { setError(errorText(e, "Couldn't bring it back.")); }
    finally { setBusy(false); }
  };

  return (
    <div className="skill-settings">
      {view.kind === "new" && <div className="card">
        <button type="button" className="link pond-back" onClick={() => go({ kind: "list" })}><Icon name="back" size={16} />Skills</button>
        <h2>{view.via === "import" ? "New skill from a SKILL.md" : "New skill"}</h2>
        <SkillForm base={EMPTY} start={view.start} readOnly={false} busy={busy} saveWord="Add skill" onSave={create}
          onCancel={() => go({ kind: "list" })} notice={null} problemNote={view.problem} dirtyRef={dirty} />
      </div>}
      {view.kind === "open" && <>
        <button type="button" className="link pond-back" onClick={() => go({ kind: "list" })}><Icon name="back" size={16} />Skills</button>
        <SkillPage key={view.id} id={view.id} notice={notice} dirtyRef={dirty} onChanged={changed}
          onBack={(said) => { dirty.current = false; go({ kind: "list" }, said ?? null); }} />
      </>}
      {view.kind === "list" && <>
        <div className="card">
          <div className="skill-list-head">
            <h2 className="grow">Skills</h2>
            {limit && <span className="small muted">{limit.used} of {limit.max} skills</span>}
          </div>
          <div className="skill-actions">
            <button type="button" className="primary" disabled={full || busy} onClick={() => go({ kind: "new", start: EMPTY, via: "screen", problem: null })}>
              <Icon name="plus" size={16} />New skill</button>
            <button type="button" disabled={full || busy} aria-expanded={pasting} onClick={() => { setPasting((v) => !v); setError(null); }}>Paste a SKILL.md</button>
            <input ref={picker} type="file" hidden accept=".md,.zip,text/markdown,application/zip"
              onChange={(e) => { const file = e.target.files?.[0]; if (file) void fromImport(() => skillsApi.importFile(file)); }} />
            <button type="button" disabled={full || busy} onClick={() => picker.current?.click()}><Icon name="upload" size={16} />Upload</button>
          </div>
          {full && <p className="note note-warn small">Pond has {limit?.max} skills. Archive one to add another.</p>}
          <p className="small muted">Upload a SKILL.md, or a .zip of one folder with its SKILL.md and up to 10 text files. Nothing is saved until you tap Add skill.</p>
          {pasting && <form className="skill-paste" onSubmit={(e) => { e.preventDefault(); if (pasted.trim()) void fromImport(() => skillsApi.importText(pasted)); }}>
            <label htmlFor="skill-paste-box"><b>Paste the SKILL.md</b></label>
            <textarea id="skill-paste-box" rows={8} value={pasted} maxLength={24 * 1024} onChange={(e) => setPasted(e.target.value)}
              placeholder={"---\nname: follow-up\ndescription: After a sales call.\n---\n\n1. Read the call notes."} />
            <div className="row"><button type="submit" className="primary" disabled={!pasted.trim() || busy}>{busy ? "Reading…" : "Read it"}</button>
              <button type="button" onClick={() => { setPasting(false); setPasted(""); }}>Cancel</button></div>
          </form>}
          {error && <p className="note note-error small" role="alert">{error}</p>}
          <div role="status" aria-live="polite">{notice && <p className="note small skill-saved"><Icon name="checkOk" size={16} />{notice}</p>}</div>
          {skills === null ? <p className="small muted">Loading…</p> : <ul className="pond-list skill-list">
            {live.map((s) => (
              <li key={s.id}><button type="button" className="pond-row skill-row" onClick={() => go({ kind: "open", id: s.id })}>
                <span className="grow pond-row-text">
                  <span className="skill-row-name"><b className="pond-file-name">{s.name}</b>{s.builtin && <span className="pill pill-accent">
                    {s.shipped ? (s.badge || SHIPPED_BADGE) : NEW_WORDS.builtIn}</span>}</span>
                  <span className="small muted skill-desc">{s.description}</span>
                  <span className="small muted">{s.builtin ? ["Read only", forLine(s.for), versionText(s.version)].filter(Boolean).join(" · ")
                    : `${versionText(s.version)}${s.files.length ? ` · ${s.files.length} file${s.files.length === 1 ? "" : "s"}` : ""}`}
                    {s.outside_sources.length > 0 && " · written after reading outside text"}</span>
                  {s.shipped && s.attribution && <span className="small muted skill-attribution">{s.attribution}</span>}
                  {s.hidden_by_shipped && <span className="small note-warn skill-hidden">{SHIPPED_HIDDEN}</span>}
                </span>
                <Icon name="chevRight" size={16} />
              </button></li>
            ))}
            {!live.some((s) => !s.builtin) && <li className="small muted">{NEW_WORDS.noSkills}</li>}
          </ul>}
          {archived.length > 0 && <Fold label={`Archived (${archived.length})`}>
            <ul className="pond-list">{archived.map((s) => (
              <li key={s.id} className="pond-row"><div className="grow pond-row-text"><b className="pond-file-name">{s.name}</b>
                <span className="small muted skill-desc">{s.description}</span></div>
                <button type="button" className="link" onClick={() => go({ kind: "open", id: s.id })}>Open</button>
                <button type="button" disabled={busy || full} onClick={() => bringBack(s)}>Bring back</button></li>
            ))}</ul>
          </Fold>}
        </div>
        <OrchSkills library={skills ?? []} reloadKey={orchKey} />
      </>}
      {askLeave && <ConfirmDialog title={NEW_WORDS.discardSkillTitle} body={NEW_WORDS.discardSkillBody} confirm="Discard changes" cancel="Keep editing" danger
        onClose={() => setAskLeave(null)} onConfirm={() => { const v = askLeave; setAskLeave(null); dirty.current = false; go(v); }} />}
    </div>
  );
}
