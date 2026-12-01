// The Pond agent page's tabs (Release 3.9 Task 9): How it works · Skills · Tools · Files · Versions. Each save is
// the owner's own and saves directly as a new version (the page shows "Saved as version N" with Undo). Turning on Read
// email or Calendar, Restore and Undo of a version that turns one on, and Wipe files ask for the passkey (withStepUp).
// An archived agent is read only here: its files can be listed, downloaded and wiped, nothing else.
import { useCallback, useEffect, useRef, useState } from "react";
import { setLeaveGuard } from "../leaveGuard";
import {
  ApiError, errorText, modelName, pondApi, type PondAgent as Agent, type PondFile, type PondFiles, type PondSaved,
  type PondSkill, type PondSkillRef, type PondVersion, type SandboxStatus,
} from "../api";
import { withStepUp } from "../passkey";
import { ConfirmDialog } from "../ConfirmDialog";
import { Icon } from "../icons";
import { localDay, localTime } from "../localtime";
import {
  attachableToAgent, CLEAR_ITS_FILES, FILES_WAIT, HANDED_OVER, INSTRUCTIONS_FROM_AGENT, instructionsMarked, ITS_FILES, mineBody, MINE_TITLE,
  SAVE_THEM_AS_YOURS, skillFromAgent, skillMarked, STUDIO_NOT_SET_UP, THESE_ARE_MINE, versionText,
} from "../studioText";
import { DeliveryList } from "./Deliveries";
import type { Delivery, DriveState } from "../api";
import {
  BRING_BACK, bytesLabel, filesDownLine, GROUPS, howProblem, MODELS, NAME_HINT, nameProblem, sandboxDownLine,
  STALE_REFRESHED, STALE_REFRESHED_DRAFT, usageLine, versionLine, WORDS, type HowForm,
} from "../pondText";

type Saver = (r: { agent: Agent; saved: PondSaved }) => void;
type Latest = (a: Agent) => void;

/** The words for a refused save. A 409 because the agent moved on (another tab, a card, Undo elsewhere): the page is
 * refreshed with the newest version (onLatest) and says so in `staleWords`; anything else, the server's words. */
async function refusedSave(agent: Agent, e: unknown, onLatest: Latest, fallback: string, staleWords: string): Promise<string> {
  if (e instanceof ApiError && e.status === 409) {
    try {
      const latest = (await pondApi.get(agent.id)).agent;
      if (latest.version !== agent.version) { onLatest(latest); return staleWords; }
    } catch { /* the server's own words below */ }
  }
  return errorText(e, fallback);
}
export type TabId = "how" | "skills" | "tools" | "files" | "versions";
const TABS: { id: TabId; label: string }[] = [
  { id: "how", label: "How it works" }, { id: "skills", label: "Skills" }, { id: "tools", label: "Tools" },
  { id: "files", label: "Files" }, { id: "versions", label: "Versions" },
];
const INSTRUCTIONS_MAX = 8000;
const DESCRIPTION_MAX = 200;

const refsOf = (a: Agent): PondSkillRef[] => a.skills.filter((s): s is PondSkillRef => typeof s !== "string");

/** How it works' fields. The draft lives in PondAgentTabs, so it outlasts a tab switch and a save elsewhere. */
export type { HowForm };
const howBase = (a: Agent): HowForm => ({ name: a.name, description: a.description, model: a.model, instructions: a.instructions ?? "" });
const howDirty = (a: Agent, draft: HowForm | null): boolean =>
  draft !== null && (Object.keys(draft) as (keyof HowForm)[]).some((k) => draft[k] !== howBase(a)[k]);

/** Name, What it does, Model and How it works, as inputs: the agent page's How it works tab, and the new agent's
 * editor (Edit myself, Task 10). `keepName`: the name the agent already has (never flagged as taken). */
export function HowFields({ form, setForm, taken, keepName, models }: {
  form: HowForm; setForm: (f: HowForm) => void; taken: string[]; keepName?: string; models: string[];
}) {
  const nameErr = form.name.trim() === keepName ? null : nameProblem(form.name, taken);
  const set = (k: keyof HowForm) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) =>
    setForm({ ...form, [k]: e.target.value });
  return <>
    <label>Name
      <input value={form.name} maxLength={40} autoComplete="off" onChange={set("name")} aria-invalid={!!nameErr} />
      <span className={`small${nameErr ? " ind-text-bad" : " muted"}`}>{nameErr ?? NAME_HINT}</span>
    </label>
    <label>What it does
      <input value={form.description} maxLength={DESCRIPTION_MAX} onChange={set("description")} aria-invalid={!form.description.trim()} />
      <span className="small muted">One line. {form.description.length} of {DESCRIPTION_MAX}.</span>
    </label>
    <label>Model
      <select value={form.model} onChange={set("model")}>
        {[...new Set([...MODELS, ...models])].map((m) => <option key={m} value={m}>{modelName(m)}</option>)}
      </select>
    </label>
    <label>How it works
      <textarea className="pond-instructions-box" rows={12} value={form.instructions} maxLength={INSTRUCTIONS_MAX}
        onChange={set("instructions")} placeholder="Steps, in your own words: what it does, in what order, and what it never does." />
      <span className="small muted">{form.instructions.length.toLocaleString()} of {INSTRUCTIONS_MAX.toLocaleString()} characters.</span>
    </label>
  </>;
}

function HowItWorks({ agent, taken, onSaved, onLatest, readOnly, draft, setDraft }: {
  agent: Agent; taken: string[]; onSaved: Saver; onLatest: Latest; readOnly: boolean;
  draft: HowForm | null; setDraft: (d: HowForm | null) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const base = howBase(agent);
  const form = draft ?? base;
  const dirty = howDirty(agent, draft);
  const problem = howProblem(form, taken, agent.name);
  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const fields: Record<string, string> = {};
      for (const k of Object.keys(base) as (keyof HowForm)[]) if (form[k] !== base[k]) fields[k] = form[k];
      onSaved(await withStepUp(() => pondApi.change(agent.id, agent.version, fields)));
      setDraft(null);
    } catch (e) {
      // a stale version: the page shows the newest one and the draft stays as the owner left it, to check and save
      // again
      setError(await refusedSave(agent, e, onLatest, "Couldn't save. Try again.", STALE_REFRESHED_DRAFT));
    } finally {
      setBusy(false);
    }
  };
  if (readOnly) return (
    <div className="pond-tab-body">
      <p className="small muted">{WORDS.archivedEdit}</p>
      <pre className="pond-instructions">{agent.instructions || "No instructions written."}</pre>
    </div>
  );
  return (
    <form className="pond-tab-body" onSubmit={(e) => { e.preventDefault(); if (dirty && !problem) void save(); }}>
      <HowFields form={form} setForm={setDraft} taken={taken} keepName={agent.name} models={[agent.model]} />
      {error && <p className="note note-error small" role="alert">{error}</p>}
      <div className="row">
        <button type="submit" className="primary" disabled={!dirty || busy || !!problem}>{busy ? "Saving…" : "Save"}</button>
        {dirty && <button type="button" disabled={busy} onClick={() => { setDraft(null); setError(null); }}>Cancel</button>}
      </div>
    </form>
  );
}

function Skills({ agent, onSaved, readOnly }: { agent: Agent; onSaved: Saver; readOnly: boolean }) {
  const [library, setLibrary] = useState<PondSkill[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    pondApi.skills().then((r) => setLibrary(r.skills)).catch((e) => setError(errorText(e, "Couldn't load the skills library.")));
  }, []);
  const refs = refsOf(agent);
  const save = async (next: { skill_id: string; pin: number | null }[]) => {
    setBusy(true);
    setError(null);
    try { onSaved(await pondApi.setSkills(agent.id, agent.version, next)); }
    catch (e) { setError(errorText(e, "Couldn't change the skills. Try again.")); }
    finally { setBusy(false); }
  };
  const plain = refs.map((s) => ({ skill_id: s.skill_id, pin: s.pin }));
  // Release 3.10 (as Settings → Skills): a database skill hidden by a shipped one of its name is left out, and a
  // shipped skill is offered only when it is for Pond agents (the orchestrator's own stay its own)
  const attachable = (library ?? []).filter((s) => attachableToAgent(s) && !refs.some((r) => r.skill_id === s.id));
  return (
    <div className="pond-tab-body">
      {readOnly && <p className="small muted">{WORDS.archivedEdit}</p>}
      <h3>Attached</h3>
      {refs.length === 0 ? <p className="small muted">{WORDS.noSkills}</p> : (
        <ul className="pond-list">
          {refs.map((s, i) => {
            const lib = library?.find((x) => x.id === s.skill_id);
            // Release 3.10: a skill shipped with Pond has its own version label ("3.10.0") and is never pinned
            const shippedLib = !!lib && typeof lib.version !== "number";
            const latest = typeof lib?.version === "number" ? lib.version : (s.pin ?? 1);
            return (
              <li key={s.skill_id} className="pond-row">
                <div className="grow pond-row-text">
                  <b>{s.name ?? WORDS.skillMissing}</b>
                  {lib?.description && <span className="small muted">{lib.description}</span>}
                </div>
                {shippedLib ? <span className="small muted">{versionText(lib.version)}</span>
                  : <select aria-label={`Version of ${s.name ?? "this skill"}`} value={s.pin ?? ""} disabled={readOnly || busy || !lib}
                  onChange={(e) => save(plain.map((p, n) => (n === i ? { ...p, pin: e.target.value ? Number(e.target.value) : null } : p)))}>
                  <option value="">Latest</option>
                  {Array.from({ length: latest }, (_, n) => latest - n).map((v) => <option key={v} value={v}>Version {v}</option>)}
                </select>}
                {!readOnly && <button type="button" disabled={busy} onClick={() => save(plain.filter((_, n) => n !== i))}>Detach</button>}
              </li>
            );
          })}
        </ul>
      )}
      {!readOnly && <>
        <h3>Attach from the library</h3>
        {library === null ? <p className="small muted">Loading…</p> : attachable.length === 0 ? <p className="small muted">{WORDS.noLibrary}</p> : (
          <ul className="pond-list">
            {attachable.map((s) => (
              <li key={s.id} className="pond-row">
                <div className="grow pond-row-text"><b>{s.name}</b><span className="small muted">{s.description}</span></div>
                <button type="button" disabled={busy} onClick={() => save([...plain, { skill_id: s.id, pin: null }])}>Attach</button>
              </li>
            ))}
          </ul>
        )}
      </>}
      {error && <p className="note note-error small" role="alert">{error}</p>}
    </div>
  );
}

function Tools({ agent, sandbox, onSaved, onLatest, readOnly }: {
  agent: Agent; sandbox: SandboxStatus | null; onSaved: Saver; onLatest: Latest; readOnly: boolean;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const on = new Set(agent.tools ?? []);
  const flip = async (group: string) => {
    const next = new Set(on);
    if (next.has(group)) next.delete(group); else next.add(group);
    setBusy(group);
    setError(null);
    try {
      // Read email and Calendar turned on: the server asks for the passkey, withStepUp asks the owner and tries again.
      onSaved(await withStepUp(() => pondApi.change(agent.id, agent.version, { tools: [...next].sort() })));
    } catch (e) {
      setError(await refusedSave(agent, e, onLatest, "Couldn't change that. Try again.", STALE_REFRESHED));
    } finally {
      setBusy(null);
    }
  };
  return (
    <div className="pond-tab-body">
      {readOnly && <p className="small muted">{WORDS.archivedEdit}</p>}
      <GroupSwitches on={on} sandbox={sandbox} disabled={readOnly || busy !== null} onFlip={(id) => void flip(id)} />
      {error && <p className="note note-error small" role="alert">{error}</p>}
    </div>
  );
}

/** The ten tool groups as switches, each with what it lets the agent do. The Sandbox switch can always be turned
 * off; it turns on only once the sandbox answers. Its line says "Sandbox not set up yet" only when there is no
 * helper; a slow or busy one says its own words. The Tools tab and the new agent's editor (Task 10). */
export function GroupSwitches({ on, sandbox, disabled, onFlip }: {
  on: Set<string>; sandbox: SandboxStatus | null; disabled: boolean; onFlip: (id: string) => void;
}) {
  return (
    <ul className="set-rows">
      {GROUPS.map((g) => {
        // Release 3.10: the Studio switch turns on only once the Studio is set up (it can always be turned off)
        const studioDown = g.id === "studio" && sandbox !== null && !(sandbox.ready && sandbox.studio);
        const notReady = (g.id === "sandbox" && sandbox !== null && !sandbox.ready) || studioDown;
        const checked = on.has(g.id);
        return (
          <li key={g.id} className="set-row">
            <div className="grow"><b id={`grp-${g.id}`}>{g.label}</b>
              <p className="muted small pond-hint">{studioDown ? `${STUDIO_NOT_SET_UP}. ${g.hint}`
                : notReady && sandbox ? sandboxDownLine(sandbox, checked) : g.hint}</p></div>
            <button type="button" role="switch" aria-checked={checked} aria-labelledby={`grp-${g.id}`}
              className={`toggle${checked ? " on" : ""}`} disabled={disabled || (notReady && !checked)}
              onClick={() => onFlip(g.id)}><span className="knob" /></button>
          </li>
        );
      })}
    </ul>
  );
}

/** Release 3.10 Task 12: the agent's deliveries (read by the page, shared with the Talk box). */
export interface DeliveriesState { items: Delivery[] | null; drive: DriveState | null; error: string | null; reload: () => void }

/** The Files tab: what the agent handed over first (Release 3.10), then its sandbox files (3.9). */
function FilesTab({ agent, sandbox, deliveries, focus, onLatest }: {
  agent: Agent; sandbox: SandboxStatus | null; deliveries: DeliveriesState; focus: string | null; onLatest: Latest;
}) {
  const { items, drive, error, reload } = deliveries;
  const any = !!items && items.length > 0;
  // final review I2: "Clear its files" next to the warning opens the same Wipe confirm (passkey) as Wipe files below;
  // files_marked is on an owner's rows only, so only an owner sees either
  const [wipeAsked, setWipeAsked] = useState(false);
  const wiped = useCallback(async () => {
    try { onLatest((await pondApi.get(agent.id)).agent); } catch { /* the warning goes on the next read */ }
  }, [agent.id, onLatest]);
  const [owning, setOwning] = useState(false);
  const [askMine, setAskMine] = useState(false);  // follow-up 3 (N5): the instructions are shown before they are theirs
  const [ownError, setOwnError] = useState<string | null>(null);
  // follow-up 2: the instructions saved unchanged as the owner's own (a new version "Saved as yours")
  const saveAsYours = async () => {
    setOwning(true);
    setOwnError(null);
    try {
      onLatest((await pondApi.change(agent.id, agent.version, { instructions: agent.instructions ?? "" })).agent);
    } catch (e) {
      setOwnError(errorText(e, "Couldn't save. Try again."));
    } finally {
      setOwning(false);
      setAskMine(false);
    }
  };
  // follow-up 3 (N4): the instructions or a skill keep the files waiting, whatever they hold: Clear its files is not
  // the way out then, so its line and button show only when the files alone are the reason
  const recordWait = !!agent.instructions_from_agents || (agent.skills_from_agents ?? []).length > 0
    || (agent.instructions_marked ?? []).length > 0 || (agent.skills_marked ?? []).length > 0;
  return <div className="pond-tab-body">
    {agent.instructions_from_agents && <div className="note small note-warn pond-files-marked"><Icon name="alert" size={16} />
      <span className="grow">{INSTRUCTIONS_FROM_AGENT}</span>
      <button type="button" className="link strong" disabled={owning || agent.status === "archived"} onClick={() => setAskMine(true)}>{SAVE_THEM_AS_YOURS}</button></div>}
    {askMine && <ConfirmDialog title={MINE_TITLE} body={mineBody(agent.instructions_marked ?? [])} confirm={THESE_ARE_MINE} busy={owning}
      onConfirm={() => void saveAsYours()} onClose={() => setAskMine(false)}>
      <pre className="pond-mine-text">{agent.instructions ?? ""}</pre></ConfirmDialog>}
    {(agent.instructions_marked ?? []).length > 0 && <p className="note small note-warn pond-files-marked">
      <Icon name="alert" size={16} /><span className="grow">{instructionsMarked(agent.instructions_marked ?? [])}</span></p>}
    {(agent.skills_marked ?? []).map((m) => <p key={`m-${m.name}`} className="note small note-warn pond-files-marked">
      <Icon name="alert" size={16} /><span className="grow">{skillMarked(m.name, m.origins)}</span></p>)}
    {ownError && <p className="note note-error small" role="alert">{ownError}</p>}
    {(agent.skills_from_agents ?? []).map((name) => <p key={name} className="note small note-warn pond-files-marked">
      <Icon name="alert" size={16} /><span className="grow">{skillFromAgent(name)}</span></p>)}
    {agent.files_marked && !recordWait && <div className="note small note-warn pond-files-marked"><Icon name="alert" size={16} /><span className="grow">{FILES_WAIT}</span>
      <button type="button" className="link strong" onClick={() => setWipeAsked(true)}>{CLEAR_ITS_FILES}</button></div>}
    {any && <>
      <h3>{HANDED_OVER}</h3>
      <DeliveryList agentId={agent.id} items={items} drive={drive} onChanged={reload} focus={focus} />
    </>}
    {error && <p className="note note-error small" role="alert">{error}</p>}
    {any && <h3>{ITS_FILES}</h3>}
    <Files agent={agent} sandbox={sandbox} wipeAsked={wipeAsked} onWipeAskEnd={() => setWipeAsked(false)} onWiped={wiped} />
  </div>;
}

function Files({ agent, sandbox, wipeAsked = false, onWipeAskEnd, onWiped }: {
  agent: Agent; sandbox: SandboxStatus | null;
  /** The warning's "Clear its files" asked for the Wipe confirm. */
  wipeAsked?: boolean; onWipeAskEnd?: () => void; onWiped?: () => void;
}) {
  const sandboxReady = sandbox ? sandbox.ready : null;
  const archived = agent.status === "archived";
  const [folder, setFolder] = useState("");
  const [data, setData] = useState<PondFiles | null>(null);
  const [notSetUp, setNotSetUp] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [progress, setProgress] = useState<number | null>(null);
  const [ask, setAsk] = useState<{ kind: "delete"; entry: PondFile } | { kind: "wipe" } | null>(null);
  const [busy, setBusy] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const load = useCallback(async () => {
    try {
      setData(await pondApi.files(agent.id, folder));
      setError(null);
    } catch (e) {
      if (e instanceof ApiError && e.status === 503) setNotSetUp(true);
      else setError(errorText(e, "Couldn't read the files."));
    }
  }, [agent.id, folder]);
  useEffect(() => { if (sandboxReady !== false) void load(); }, [load, sandboxReady]);
  const filesDown = sandboxReady === false || notSetUp;
  // final review follow-up N3: "Clear its files" while the files cannot be shown asks nothing now and never later
  useEffect(() => { if (filesDown && wipeAsked) onWipeAskEnd?.(); }, [filesDown, wipeAsked, onWipeAskEnd]);
  if (filesDown) return <div className="pond-tab-body"><p className="note small">
    {filesDownLine(notSetUp || !sandbox ? { set_up: false, words: "" } : sandbox)}</p></div>;
  const path = (name: string) => (folder ? `${folder}/${name}` : name);
  const sendFile = async (file: File) => {
    setError(null);
    setProgress(0);
    try {
      await pondApi.upload(agent.id, folder, file, setProgress).done;
      await load();
    } catch (e) {
      setError(errorText(e, "Couldn't upload. Try again."));
    } finally {
      setProgress(null);
      if (picker.current) picker.current.value = "";
    }
  };
  const asked = wipeAsked ? { kind: "wipe" as const } : ask;
  const closeAsk = () => { setAsk(null); onWipeAskEnd?.(); };
  const confirm = async () => {
    if (!asked) return;
    setBusy(true);
    setError(null);
    try {
      if (asked.kind === "delete") await pondApi.deleteFile(agent.id, path(asked.entry.name));
      else { await withStepUp(() => pondApi.wipe(agent.id)); setFolder(""); onWiped?.(); }
      closeAsk();
      await load();
    } catch (e) {
      setError(errorText(e, asked.kind === "wipe" ? "Couldn't wipe the files." : "Couldn't delete it."));
      closeAsk();
    } finally {
      setBusy(false);
    }
  };
  const up = folder.includes("/") ? folder.slice(0, folder.lastIndexOf("/")) : "";
  return (
    <div className="pond-tab-body">
      <div className="pond-files-head">
        <p className="small muted grow">{data ? usageLine(data.usage.used_bytes, data.usage.cap_bytes) : "Reading…"}</p>
        {!archived && <>
          <input ref={picker} type="file" hidden onChange={(e) => { const f = e.target.files?.[0]; if (f) void sendFile(f); }} />
          <button type="button" className="primary" disabled={progress !== null} onClick={() => picker.current?.click()}>
            <Icon name="upload" size={16} />{progress !== null ? `Uploading ${Math.round(progress * 100)}%` : "Upload"}</button>
        </>}
      </div>
      {archived && <p className="note small">{BRING_BACK} Its files can still be downloaded or wiped.</p>}
      {folder && <p className="pond-crumb small"><button type="button" className="link" onClick={() => setFolder(up)}>
        <Icon name="back" size={14} />Up</button><span className="muted pond-file-name">/{folder}</span></p>}
      {data && data.entries.length === 0 && <p className="small muted">{folder ? "This folder is empty." : WORDS.noFiles}</p>}
      {data && data.entries.length > 0 && (
        <ul className="pond-list">
          {data.entries.map((f) => (
            <li key={f.name} className="pond-row pond-file">
              <Icon name={f.type === "dir" ? "folder" : "doc"} size={16} />
              {f.type === "dir"
                ? <button type="button" className="link grow pond-file-name" onClick={() => setFolder(path(f.name))}>{f.name}</button>
                : <div className="grow pond-row-text"><span className="pond-file-name">{f.name}</span>
                  <span className="small muted">{bytesLabel(f.size)}{f.modified ? ` · ${localDay(f.modified)} ${localTime(f.modified)}` : ""}</span></div>}
              {f.type === "file" && <a className="icon-btn pond-download" href={pondApi.downloadUrl(agent.id, path(f.name))} download={f.name}
                aria-label={`Download ${f.name}`}><Icon name="download" size={16} /></a>}
              {!archived && <button type="button" className="icon-btn" aria-label={`Delete ${f.name}`} onClick={() => setAsk({ kind: "delete", entry: f })}>
                <Icon name="trash" size={16} /></button>}
            </li>
          ))}
        </ul>
      )}
      {data?.cut && <p className="small muted">Only the first files are shown.</p>}
      {error && <p className="note note-error small" role="alert">{error}</p>}
      <div className="pond-wipe">
        <button type="button" className="danger" disabled={busy} onClick={() => setAsk({ kind: "wipe" })}>Wipe files</button>
        <span className="small muted">Removes everything in this agent's sandbox. Asks for your passkey.</span>
      </div>
      {asked?.kind === "delete" && <ConfirmDialog title={WORDS.deleteTitle} body={`${asked.entry.name}: ${WORDS.deleteBody}`} confirm="Delete" danger
        busy={busy} onConfirm={confirm} onClose={closeAsk} />}
      {asked?.kind === "wipe" && <ConfirmDialog title={WORDS.wipeTitle} body={WORDS.wipeBody} confirm="Wipe files" danger busy={busy}
        onConfirm={confirm} onClose={closeAsk} />}
    </div>
  );
}

function Versions({ agent, onSaved, readOnly }: { agent: Agent; onSaved: Saver; readOnly: boolean }) {
  const [rows, setRows] = useState<PondVersion[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [ask, setAsk] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    pondApi.versions(agent.id).then((r) => setRows(r.versions)).catch((e) => setError(errorText(e, "Couldn't load the versions.")));
  }, [agent.id, agent.version]);
  const restore = async () => {
    if (ask === null) return;
    setBusy(true);
    setError(null);
    try { onSaved(await withStepUp(() => pondApi.restore(agent.id, ask))); }
    catch (e) { setError(errorText(e, "Couldn't restore it.")); }
    finally { setBusy(false); setAsk(null); }
  };
  return (
    <div className="pond-tab-body">
      {readOnly && <p className="small muted">{WORDS.archivedEdit}</p>}
      {rows === null && !error && <p className="small muted">Loading…</p>}
      {rows && <ul className="pond-list">
        {rows.map((v) => (
          <li key={v.version} className="pond-row">
            <span className="grow small">{versionLine(v)}</span>
            {v.version === agent.version ? <span className="pill pill-accent">Current</span>
              : !readOnly && <button type="button" disabled={busy} onClick={() => setAsk(v.version)}>Restore</button>}
          </li>
        ))}
      </ul>}
      {error && <p className="note note-error small" role="alert">{error}</p>}
      {ask !== null && <ConfirmDialog title={WORDS.restoreTitle} body={`Version ${ask}: ${WORDS.restoreBody}`} confirm="Restore" busy={busy}
        onConfirm={restore} onClose={() => setAsk(null)} />}
    </div>
  );
}

export default function PondAgentTabs({ agent, taken, sandbox, onSaved, onLatest, deliveries, initialTab = "how", focus = null, tabKey = 0 }: {
  agent: Agent; taken: string[]; sandbox: SandboxStatus | null; onSaved: Saver; onLatest: Latest;
  /** Release 3.10 Task 12: the agent's deliveries; the tab a notice opened (files) and the delivery it named. */
  deliveries: DeliveriesState; initialTab?: TabId; focus?: string | null;
  /** Changes with every notice link (App's `n`): a second notice for the same delivery opens Files again. */
  tabKey?: number;
}) {
  const [tab, setTab] = useState<TabId>(initialTab);
  useEffect(() => { setTab(initialTab); }, [initialTab, focus, tabKey]);
  const [draft, setDraft] = useState<HowForm | null>(null);
  const readOnly = agent.status === "archived";
  // Unsaved How it works edits: Back, the nav, a link or a reload ask "Discard your changes to How it works?" first
  // (App's leaving dialog). Switching tabs keeps the draft.
  const dirty = useRef(false);
  dirty.current = !readOnly && howDirty(agent, draft);
  useEffect(() => {
    setLeaveGuard(() => dirty.current, { title: WORDS.discardTitle, body: WORDS.discardBody });
    const onUnload = (e: BeforeUnloadEvent) => { if (dirty.current) e.preventDefault(); };
    addEventListener("beforeunload", onUnload);
    return () => { setLeaveGuard(null); removeEventListener("beforeunload", onUnload); };
  }, []);
  return (
    <section className="pond-tabs-wrap" aria-label="About this agent">
      <div className="pond-tabs" role="tablist" aria-label="Sections">
        {TABS.map((t) => (
          <button key={t.id} type="button" role="tab" id={`pond-tab-${t.id}`} aria-selected={tab === t.id} aria-controls="pond-tab-panel"
            className={tab === t.id ? "active" : ""} onClick={() => setTab(t.id)}>{t.label}</button>
        ))}
      </div>
      <div role="tabpanel" id="pond-tab-panel" aria-labelledby={`pond-tab-${tab}`}>
        {tab === "how" && <HowItWorks agent={agent} taken={taken} onSaved={onSaved} onLatest={onLatest} readOnly={readOnly} draft={draft} setDraft={setDraft} />}
        {tab === "skills" && <Skills agent={agent} onSaved={onSaved} readOnly={readOnly} />}
        {tab === "tools" && <Tools agent={agent} sandbox={sandbox} onSaved={onSaved} onLatest={onLatest} readOnly={readOnly} />}
        {tab === "files" && <FilesTab agent={agent} sandbox={sandbox} deliveries={deliveries} focus={focus} onLatest={onLatest} />}
        {tab === "versions" && <Versions agent={agent} onSaved={onSaved} readOnly={readOnly} />}
      </div>
    </section>
  );
}
