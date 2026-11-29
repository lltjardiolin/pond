import { useCallback, useEffect, useState } from "react";
import { api, calendarApi, mainProfiles, type Board, type Catchup, type Integration } from "../api";
import { canSendChip, countsPill, notDelivered, spanWords } from "../board";
import { ErrorNote, MineNote, MineToggle, Status, When } from "../components";
import { useMyVentures } from "../mine";
import { mineLine } from "../peopleText";
import { Icon } from "../icons";
import { localDay, localOffsetMs, localTime } from "../localtime";
import { localIsoDate, nextLine } from "../calendarText";

/** Release 3.8: on a phone, "Next: 15:00 Call with Ana" from today and tomorrow, opening the Calendar. Nothing shows
 * when the calendar is not connected, Google did not answer, or nothing timed is still to come. */
function NextEvent({ openCalendar }: { openCalendar: () => void }) {
  const [line, setLine] = useState<string | null>(null);
  useEffect(() => {
    if (!window.matchMedia?.("(max-width: 760px)").matches) return;  // the wide nav has Calendar itself
    let gone = false;
    const get = () => {
      const today = localIsoDate(Date.now());
      calendarApi.events(today, 2).then((r) => {
        if (gone) return;
        // not connected: nothing to show until the page is opened again, so stop asking (final fix M-9)
        if (r.status === "not_connected") { clearInterval(t); setLine(null); return; }
        setLine(nextLine(r.events, Date.now(), today));
      }).catch(() => { /* no line */ });
    };
    const t = setInterval(get, 5 * 60000);  // declared before the first answer can arrive (get's .then reads it)
    get();
    return () => { gone = true; clearInterval(t); };
  }, []);
  if (!line) return null;
  return <button type="button" className="cal-next narrow-only-flex" onClick={openCalendar}>
    <Icon name="calendar" size={16} /><span className="grow">{line}</span><Icon name="chevRight" size={14} /></button>;
}

/** The Overview's catch-up lines about the board (Figma 65:8701): reports done to confirm, stuck, not delivered. */
function boardLines(c: Catchup | null, b: Board | null, now: number): { key: string; text: string; action: string; link: string | null }[] {
  const out: { key: string; text: string; action: string; link: string | null }[] = [];
  for (const i of c?.waiting ?? []) {
    if (i.kind === "reported_done") out.push({ key: `r:${i.id}:${i.n ?? ""}`, text: i.line ?? `${i.agent ?? "An agent"} reports done: ${i.title}`, action: "Confirm", link: typeof i.link === "string" ? i.link : null });
    if (i.kind === "tracker_stuck") {
      const span = i.at ? ` ${spanWords(i.at, now)}` : "";
      out.push({ key: `s:${i.id}`, text: `${i.agent ?? "An agent"} stuck${span}: ${i.title}`, action: "Board", link: typeof i.link === "string" ? i.link : null });
    }
  }
  for (const d of notDelivered(b)) out.push({ key: `d:${d.key}`, text: `Not delivered: ${d.title} · ${d.why}`, action: "Board", link: d.link });
  return out.slice(0, 6);
}

export default function MissionControl({ integrations: allIntegrations, reload, openBoard, isOwner = true, outsideHosted = false, openCalendar }: {
  integrations: Integration[]; reload: () => void; openBoard: (link?: string | null) => void;
  /** Release 3.8: the Calendar screen (left out for the outside-hosted member). */
  openCalendar?: () => void;
  /** Release 3.4: a member reads their ventures' counts and board only (no catch me up, no Check now). */
  isOwner?: boolean; outsideHosted?: boolean;
}) {
  const [board, setBoard] = useState<(Board & { mine_hint?: string | null }) | null>(null);
  const [catchup, setCatchup] = useState<Catchup | null>(null);
  // An owner's "My ventures" (it only hides): the board and the environments of their saved ventures.
  const [mine, setMine] = useState(false);
  const [mineIntegrations, setMineIntegrations] = useState<Integration[] | null>(null);
  const { titles, total } = useMyVentures(isOwner);
  const loadBoard = useCallback(() => {
    api.get<Board>(`/api/v2/board${mine ? "?mine=true" : ""}`).then(setBoard).catch(() => { /* the pill falls back to connectivity */ });
    if (mine) api.get<{ data: Integration[] }>("/api/v2/integrations?mine=true").then((r) => setMineIntegrations(r.data)).catch(() => { /* all shown */ });
    // Reading catch me up does not mark it seen (that is POST /catchup/seen, from the orchestrator's block only). Owners only.
    if (isOwner) api.get<Catchup>("/api/v2/catchup").then(setCatchup).catch(() => { /* no lines */ });
  }, [isOwner, mine]);
  // Release 3.9 (R14): the environment cards and counts are the connected systems; Pond's own agents (runtime `pond`,
  // no native sessions, never offline) are on the board instead.
  const integrations = (mine && mineIntegrations ? mineIntegrations : allIntegrations).filter((i) => i.runtime_kind !== "pond");
  useEffect(() => {
    loadBoard();
    const t = window.setInterval(() => { if (!document.hidden) loadBoard(); }, 30000);
    return () => window.clearInterval(t);
  }, [loadBoard]);
  const openAgents = () => openBoard();
  const [probing, setProbing] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);

  async function probe(id: string) {
    setProbing(id);
    setError(null);
    try {
      await api.post(`/api/v2/integrations/${encodeURIComponent(id)}/probe`);
      reload();
      loadBoard();
    } catch (e) {
      setError(e);
    } finally {
      setProbing(null);
    }
  }

  const profiles = integrations.filter((i) => !i.status_only || i.runtime_kind === "openclaw").flatMap(mainProfiles);
  const [now, setNow] = useState(new Date());
  useEffect(() => { const t = setInterval(() => setNow(new Date()), 30000); return () => clearInterval(t); }, []);
  const allLive = integrations.length > 0 && integrations.every((i) => i.connectivity === "online");
  // Which companies are not fully online, so "Attention needed" says who and opens the Agents tab.
  const down = integrations.filter((i) => i.connectivity !== "online").map((i) => i.display_name);
  const count = (c: string) => profiles.filter((p) => p.connectivity === c).length;
  const lines = boardLines(catchup, board, now.getTime());
  // Three separate counts, not one green light (spec 15.2); the pill opens the board.
  const pill = board && (
    <button type="button" className="counts-pill" onClick={openAgents}
      aria-label={`${countsPill(board).map((c) => `${c.n} ${c.text}`).join(", ")}. Open the board`}>
      {countsPill(board).map((c) => <span key={c.text} className={`count count-${c.tone}`}><i aria-hidden /><b>{c.n}</b> {c.text}</span>)}
      <Icon name="chevRight" size={14} />
    </button>
  );
  const agentOf = (iid: string, pkey: string) => board?.agents.find((a) => a.integration_id === iid && a.profile_key === pkey);

  return (
    <section>
      <header className="hero">
        <div>
          <h1>Pond</h1>
          <p className="tagline">Monitor · Automate · Execute</p>
          {!isOwner && <p className="small muted hero-scope">Read only · your ventures: {titles.join(", ") || "none yet"}</p>}
          {isOwner && <div className="hero-mine"><MineToggle mine={mine} setMine={(on) => { setMine(on); if (!on) setMineIntegrations(null); }} /></div>}
        </div>
        <div className="clock">
          {/* local time, like every time in the app (Global Constraints). */}
          <span>{localDay(now)} {new Date(now.getTime() + localOffsetMs()).getUTCFullYear()}<br />{localTime(now)}</span>
          {board ? <>{pill}<span className="small muted counts-hint">Opens the board</span>
          </> : allLive
            ? <span className="live-pill"><i aria-hidden />Live systems</span>
            : <button className="live-pill down" onClick={openAgents}
                title={`Not fully online: ${down.join(", ")}. Open Agents to see why.`}>
                <i aria-hidden />Attention needed{down.length ? `: ${down.join(", ")}` : ""}
              </button>}
        </div>
      </header>
      {outsideHosted && <p className="outside-banner" role="note"><Icon name="eyeOff" size={18} />Outside-hosted account: statuses, counts and
        app-written titles only.</p>}
      {mine && <MineNote line={mineLine(titles, total)} hint={board?.mine_hint} />}
      {openCalendar && <NextEvent openCalendar={openCalendar} />}
      {board && <div className="counts-narrow">{pill}
        <span className="small muted counts-hint">Tap to open the board. Three separate checks, not one green light.</span></div>}

      <div className="stats">
        <div className="stat"><b>{count("online")}</b><span>main agents readable</span></div>
        <div className="stat"><b>{count("auth_error")}</b><span>need a key</span></div>
        <div className="stat"><b>{count("offline") + count("degraded")}</b><span>offline or degraded</span></div>
        <div className="stat"><b>{integrations.length}</b><span>environments</span></div>
      </div>

      <ErrorNote error={error} />

      {lines.length > 0 && (
        <section className="mc-catchup" aria-label="Catch me up">
          <p className="cu-label cu-label-gold">Catch me up · {localTime(now)}</p>
          <ul>{lines.map((l) => (
            <li key={l.key}><span className="grow">{l.text}</span>
              <button type="button" className="link strong" onClick={() => openBoard(l.link)}>{l.action} ›</button></li>
          ))}</ul>
        </section>
      )}

      <div className="cards">
        {integrations.map((i) => (
          <article key={i.id} className="card">
            <div className="card-head">
              <div>
                <h2>{i.display_name}</h2>
                <p className="muted small">{i.host ? `${i.host} · ` : ""}{i.status_only
                  ? `OpenClaw${i.pinned_version ? ` ${i.pinned_version}` : ""} · sessions read-only, tasks by approval`
                  : i.pinned_version ? `Hermes ${i.observed_version ?? "?"} (pinned ${i.pinned_version})` : "Hermes"}</p>
              </div>
              <Status value={i.connectivity} />
            </div>
            {i.contract_state === "contract_mismatch" && (
              <p className="note note-warn">Version differs from the tested contract. Sending is disabled until
                the contract tests pass again.</p>
            )}
            <ul className="mini-profiles">
              {mainProfiles(i).map((p) => {
                const a = agentOf(i.id, p.profile_key);
                const chip = a ? canSendChip(a.can_send) : null;
                const stuck = a?.stuck?.length ?? 0;
                return (
                  <li key={p.profile_key} title={p.role_summary ?? ""}>
                    <i className={`dot dot-${p.connectivity}`} aria-hidden />{p.display_name}
                    {a && chip && <span className={`small mini-send${chip.tone === "ok" ? " muted" : ` ind-text-${chip.tone}`}`}>
                      {a.can_send.ok ? `${a.can_send.sent_today} of ${a.can_send.cap} sent today`
                        : a.can_send.code === "busy" && a.can_send.busy_since ? `Busy since ${localTime(a.can_send.busy_since)}` : chip.value}
                      {stuck > 0 && ` · ${stuck} stuck`}</span>}
                  </li>
                );
              })}
            </ul>
            <div className="card-foot">
              <span className="muted small">
                Checked <When iso={i.last_attempt_at} />
                {i.last_error_class && i.connectivity !== "online" && <> · {i.last_error_class}</>}
              </span>
              <span className="row">
                <button onClick={openAgents}>Board</button>
                {isOwner && <button disabled={probing === i.id} onClick={() => probe(i.id)}>
                  {probing === i.id ? "Checking…" : "Check now"}
                </button>}
              </span>
            </div>
          </article>
        ))}
      </div>

    </section>
  );
}
