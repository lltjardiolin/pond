// The Calendar screen (Release 3.8 Task 7): the signed-in person's own Google Calendar as Month, Week or Agenda, in
// local time, an event's details, and the Add form (the person's own action: no card, guests emailed only when they
// tick it). Event text is outside content, shown as text only.
import { useCallback, useEffect, useRef, useState, type TouchEvent } from "react";
import { ApiError, calendarApi, errorText, type CalendarEvents, type CalendarStatus } from "../api";
import {
  addDaysIso, AGENDA_DAYS, attendeeCount, chipText, chipsFor, dayLabel, defaultEnd, eventBody, eventDays, eventsOn, formProblem, groupAgenda,
  chipParts, HOUR_FROM, HOUR_TO, hhmm, splitDay, inviteLine, lastDay, localIsoDate, monthGrid, periodTitle, rangeFor, responseWord, safeLink,
  shiftAnchor, shortDay, splitGuests, statusText, timeRange, titleOf, WEEKDAYS, weekDays, whenLine,
  type CalEvent, type CalView, type EventForm,
} from "../calendarText";
import { Icon, TextIcon } from "../icons";
import { localTime } from "../localtime";
import { readDevice, writeDevice } from "../personal";
import { Overlay } from "./Channels";
import { orchName } from "../orchestrator.ts";
import { OPEN_GOOGLE } from "../studioText";

/** A line from Google's redirect back (#calendar?connected=1 or ?calendar_error=<code>), shown once. */
/** `settings` (Release 3.10): the notice offers Open Settings → Google (a Drive refusal: this tab has no Drive button). */
export interface CalendarNotice { text: string; error?: boolean; settings?: boolean }

const VIEW_KEY = "pond-calendar-view";  // per device, kept across sign-outs (personal.ts readDevice)
const VIEWS: { id: CalView; label: string }[] = [{ id: "month", label: "Month" }, { id: "week", label: "Week" }, { id: "agenda", label: "Agenda" }];
const PX_PER_MIN = 0.8;  // the Week view's hour grid: 48 px an hour
const GRID_FROM = HOUR_FROM * 60, GRID_TO = HOUR_TO * 60;

const media = (q: string) => typeof window !== "undefined" && !!window.matchMedia?.(q).matches;
function useMedia(q: string): boolean {
  const [on, setOn] = useState(() => media(q));
  useEffect(() => {
    const m = window.matchMedia?.(q);
    if (!m) return;
    const f = () => setOn(m.matches);
    m.addEventListener("change", f);
    return () => m.removeEventListener("change", f);
  }, [q]);
  return on;
}

/** A fresh id for one submit of the Add form (the server turns it into the Google event id: a retry is one event). */
function newRequestId(): string {
  try { return crypto.randomUUID(); } catch {
    const b = crypto.getRandomValues(new Uint8Array(16));
    b[6] = (b[6] & 15) | 64; b[8] = (b[8] & 63) | 128;
    const h = [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
    return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
  }
}

const blankForm = (date: string, start = "09:00"): EventForm => ({
  title: "", date, start, end: defaultEnd(start), allDay: false, location: "", notes: "", guests: "", emailGuests: false,
});

export default function Calendar({ notice, clearNotice, openSettings }: {
  notice: CalendarNotice | null; clearNotice: () => void;
  /** Settings → Google (Pond's Google app, the calendars read, which agents see it). */
  openSettings: () => void;
}) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 60000); return () => clearInterval(t); }, []);
  const today = localIsoDate(now);
  const wide = useMedia("(min-width: 761px)");

  const [view, setViewState] = useState<CalView>(() => {
    const v = readDevice(VIEW_KEY);
    return v === "month" || v === "week" || v === "agenda" ? v : media("(min-width: 761px)") ? "month" : "agenda";
  });
  const [anchor, setAnchor] = useState(today);
  const [status, setStatus] = useState<CalendarStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [data, setData] = useState<(CalendarEvents & { key: string }) | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [selDay, setSelDay] = useState<string | null>(today);
  const [detail, setDetail] = useState<CalEvent | null>(null);
  const [adding, setAdding] = useState<EventForm | null>(null);
  const [flash, setFlash] = useState<string | null>(null);
  const [connecting, setConnecting] = useState(false);
  const [connectError, setConnectError] = useState<string | null>(null);
  const seq = useRef(0);

  const range = rangeFor(view, anchor);
  const key = `${range.from}:${range.days}`;

  const loadStatus = useCallback(async () => {
    try { setStatus(await calendarApi.status()); setStatusError(null); }
    catch (e) { setStatusError(errorText(e, "Couldn't reach Pond to read your calendar. Try again.")); }
  }, []);
  useEffect(() => { loadStatus(); }, [loadStatus]);

  const ready = !!status?.connected && status.status === "ok";
  const load = useCallback(async () => {
    const n = ++seq.current;
    setLoading(true);
    setLoadError(null);
    try {
      const r = await calendarApi.events(range.from, range.days);
      if (n !== seq.current) return;
      setData({ ...r, key });
      if (r.status === "reconnect" || r.status === "not_connected") loadStatus();
    } catch (e) {
      if (n === seq.current) setLoadError(errorText(e, "Couldn't load your events. Try again."));
    } finally {
      if (n === seq.current) setLoading(false);
    }
  }, [range.from, range.days, key, loadStatus]);
  useEffect(() => { if (ready) load(); }, [ready, load]);

  const refresh = () => { setFlash(null); loadStatus(); if (ready) load(); };
  const setView = (v: CalView) => { setViewState(v); writeDevice(VIEW_KEY, v); };
  const move = (dir: 1 | -1) => { const a = shiftAnchor(view, anchor, dir); setAnchor(a); setSelDay(view === "month" ? null : a); };
  const goToday = () => { setAnchor(today); setSelDay(today); };

  async function connect() {
    setConnecting(true);
    setConnectError(null);
    try {
      // Release 3.10 Task 12: Connect keeps Drive for an owner who had it, as Settings → Google does
      const { url } = await calendarApi.connect(!!status?.drive && status.drive.status !== null);
      if (!/^https:\/\//i.test(url)) throw new Error("not https");
      location.assign(url);
    } catch (e) {
      setConnectError(errorText(e, "Couldn't start Connect. Try again."));
      setConnecting(false);
    }
  }

  // Pull to refresh (a phone): a pull down of 70 px from the top of the page refetches.
  const pullFrom = useRef<number | null>(null);
  const [pulling, setPulling] = useState(false);
  const onTouchStart = (e: TouchEvent) => {
    const inner = (e.target as HTMLElement).closest?.(".cal-hours, .sheet");
    pullFrom.current = window.scrollY <= 0 && !inner ? e.touches[0].clientY : null;
  };
  const onTouchMove = (e: TouchEvent) => { if (pullFrom.current !== null) setPulling(e.touches[0].clientY - pullFrom.current > 70); };
  const onTouchEnd = () => { if (pulling) refresh(); pullFrom.current = null; setPulling(false); };

  const events = data?.key === key ? data.events : [];
  const shownStatus = data?.key === key ? data.status : "ok";
  const reconnect = status?.connected && (status.status === "reconnect" || shownStatus === "reconnect");
  const openAdd = (date = selDay ?? (anchor > today ? anchor : today), start?: string) => {
    setFlash(null);
    setAdding(blankForm(date, start));
  };

  let body: React.ReactNode;
  if (!status && !statusError) body = <p className="muted">Loading…</p>;
  else if (!status) body = <div className="note note-error" role="alert">{statusError} <button className="link" onClick={refresh}>Try again</button></div>;
  else if (!status.connected || shownStatus === "not_connected") {
    body = (
      <div className="card cal-connect">
        <div className="cal-connect-head"><span className="doc-empty-badge small-badge"><Icon name="calendar" size={22} /></span>
          <h2>Connect Google Calendar</h2></div>
        <p className="muted small">See your days in Pond, and let {orchName()} read your calendar when you ask. Nothing is added to it
          without your tap.</p>
        {status.app_configured
          ? <button className="primary big" disabled={connecting} onClick={connect}>{connecting ? "Opening Google…" : "Connect Google Calendar"}</button>
          : status.can_configure
            ? <><p className="note small">Pond's Google app is not set up yet. Add it once in Settings → Google, then connect.</p>
              <button className="big" onClick={openSettings}>Open Settings → Google</button></>
            : <p className="note small">Calendar is not set up yet: an owner adds Pond's Google app first.</p>}
        {connectError && <p className="note note-error small" role="alert">{connectError}</p>}
      </div>
    );
  } else if (reconnect) {
    body = (
      <div className="card cal-connect">
        <div className="cal-connect-head"><span className="doc-empty-badge small-badge"><Icon name="alertWarn" size={22} /></span>
          <h2>{statusText("reconnect")}</h2></div>
        <p className="muted small">Google no longer lets Pond read your calendar. Connect again to see your events here.</p>
        <button className="primary big" disabled={connecting} onClick={connect}>{connecting ? "Opening Google…" : "Connect again"}</button>
        {connectError && <p className="note note-error small" role="alert">{connectError}</p>}
      </div>
    );
  } else {
    const note = shownStatus === "error" && !events.length ? "Google didn't answer, and Pond has nothing saved for these days."
      : statusText(shownStatus);
    body = <>
      {note && <p className={`note small${shownStatus === "error" ? " note-warn" : ""}`} role="status">{note}
        {shownStatus === "error" && <> <button className="link" onClick={refresh}>Try again</button></>}</p>}
      {loadError && <p className="note note-error small" role="alert">{loadError} <button className="link" onClick={refresh}>Try again</button></p>}
      {view === "month" && <MonthView events={events} anchor={anchor} today={today} selDay={selDay} setSelDay={setSelDay}
        onEvent={setDetail} onAdd={(d) => openAdd(d)} />}
      {view === "week" && <WeekView events={events} anchor={anchor} today={today} wide={wide} onEvent={setDetail}
        onSlot={(d, t) => openAdd(d, t)} />}
      {view === "agenda" && !(shownStatus === "error" && !events.length) &&
        <AgendaView events={events} anchor={anchor} today={today} onEvent={setDetail} loading={loading && data?.key !== key} />}
      <p className="small muted cal-foot">
        {loading ? "Reading your calendar…" : data?.last_synced_at ? `Updated ${localTime(data.last_synced_at)}` : ""}
        {!loading && <> <button className="link" onClick={refresh}>Refresh</button></>}
        {status.google_email && <span className="cal-foot-acct"> · {status.google_email}</span>}
      </p>
    </>;
  }

  return (
    <section className="cal" onTouchStart={onTouchStart} onTouchMove={onTouchMove} onTouchEnd={onTouchEnd}>
      {pulling && <p className="cal-pull small muted" role="status">Release to refresh</p>}
      <header className="cal-head">
        <div className="cal-title">
          <h1 className="grow">Calendar</h1>
          {ready && !reconnect && <button className="primary cal-add" onClick={() => openAdd()}><TextIcon name="plus" size={14} />Add event</button>}
          <button className="icon-btn ghost" aria-label="Settings → Google" title="Settings → Google" onClick={openSettings}>
            <span aria-hidden>⚙</span></button>
        </div>
        {ready && !reconnect && (
          <div className="cal-bar">
            <div className="cal-nav">
              <button className="cal-step" aria-label={`Previous ${view === "agenda" ? "15 days" : view}`} onClick={() => move(-1)}>‹</button>
              <button className="cal-today" onClick={goToday}>Today</button>
              <button className="cal-step" aria-label={`Next ${view === "agenda" ? "15 days" : view}`} onClick={() => move(1)}>›</button>
              <h2 className="cal-period" aria-live="polite">{periodTitle(view, anchor)}</h2>
            </div>
            <div className="segmented cal-views" role="radiogroup" aria-label="View">
              {VIEWS.map((v) => <button key={v.id} role="radio" aria-checked={view === v.id} className={view === v.id ? "active" : ""}
                onClick={() => setView(v.id)}>{v.label}</button>)}
            </div>
          </div>
        )}
      </header>
      {notice && <p className={`note small${notice.error ? " note-error" : " cal-ok"}`} role={notice.error ? "alert" : "status"}>{notice.text}{notice.settings ? ". " : " "}
        {notice.settings && <><button className="link strong cal-notice-go" onClick={() => { clearNotice(); openSettings(); }}>{OPEN_GOOGLE}</button>{" · "}</>}
        <button className="link" onClick={clearNotice}>Dismiss</button></p>}
      {flash && <p className="note small cal-ok" role="status">{flash}</p>}
      {body}
      {detail && <EventSheet ev={detail} today={today} onClose={() => setDetail(null)} />}
      {adding && <AddSheet start={adding} onClose={() => setAdding(null)}
        onAdded={(msg) => { setAdding(null); setFlash(msg); load(); }} />}
    </section>
  );
}

// --- the views -------------------------------------------------------------------------------------------------

function EventRow({ ev, day, onOpen }: { ev: CalEvent; day: string; onOpen: (ev: CalEvent) => void }) {
  const meta = [ev.location?.trim(), attendeeCount(ev.attendees.length)].filter(Boolean).join(" · ");
  const days = eventDays(ev);
  // a timed event that started the day before shows where it ends on this day
  const time = ev.all_day ? "All day" : days[0] === day ? timeRange(ev.start, ev.end) : `until ${hhmm(ev.end)}`;
  return (
    <li><button className="cal-row" onClick={() => onOpen(ev)}>
      <span className={`cal-row-time${ev.all_day ? " allday" : ""}`}>{time}</span>
      <span className="cal-row-main"><b>{titleOf(ev)}</b>{meta && <span className="meta">{meta}</span>}</span>
      <Icon name="chevRight" size={14} />
    </button></li>
  );
}

function DayList({ day, today, events, onEvent, onAdd, heading = true }: {
  day: string; today: string; events: CalEvent[]; onEvent: (ev: CalEvent) => void; onAdd?: (day: string) => void; heading?: boolean;
}) {
  const on = eventsOn(events, day);
  const label = dayLabel(day, today);
  return (
    <div className="cal-day">
      {heading && <h3 className="cal-day-head">{label}{label !== shortDay(day) && <span className="muted"> · {shortDay(day)}</span>}</h3>}
      {on.length ? <ul className="cal-rows">{on.map((ev) => <EventRow key={`${ev.id ?? ev.start}:${ev.title}`} ev={ev} day={day} onOpen={onEvent} />)}</ul>
        : <p className="small muted cal-none">Nothing on your calendar.</p>}
      {onAdd && <button className="link cal-add-day" onClick={() => onAdd(day)}>+ Add on {shortDay(day)}</button>}
    </div>
  );
}

/** A month chip's text: the cue "↳" always shows; the time ("15:00", "until 00:30") is hidden on phones. */
function chipPart(ev: CalEvent, day: string) {
  const p = chipParts(ev, day);
  return <>{p.cue && <span className="cal-chip-cue">{p.cue} </span>}{p.time && <span className="cal-chip-time">{p.time} </span>}{p.title}</>;
}

function MonthView({ events, anchor, today, selDay, setSelDay, onEvent, onAdd }: {
  events: CalEvent[]; anchor: string; today: string; selDay: string | null; setSelDay: (d: string | null) => void;
  onEvent: (ev: CalEvent) => void; onAdd: (day: string) => void;
}) {
  const cells = monthGrid(anchor, today);
  const shown = selDay && cells.some((c) => c.day === selDay) ? selDay : null;
  return (
    <div className={`cal-month-wrap${shown ? " has-day" : ""}`}>
      <div className="cal-month" role="grid" aria-label={periodTitle("month", anchor)}>
        <div className="cal-dow" role="row">{WEEKDAYS.map((d) => <span key={d} role="columnheader">{d}</span>)}</div>
        {[0, 1, 2, 3, 4, 5].map((w) => (
          <div key={w} className="cal-mrow" role="row">
            {cells.slice(w * 7, w * 7 + 7).map((c) => {
              const { shown: chips, more } = chipsFor(events, c.day);
              const total = chips.length + more;
              return (
                <button key={c.day} role="gridcell" aria-selected={shown === c.day}
                  className={`cal-cell${c.inMonth ? "" : " out"}${c.isToday ? " today" : ""}${shown === c.day ? " sel" : ""}`}
                  aria-label={`${shortDay(c.day)}${c.isToday ? ", today" : ""}: ${total ? `${total} event${total === 1 ? "" : "s"}` : "nothing"}`}
                  onClick={() => setSelDay(shown === c.day ? null : c.day)}>
                  <span className="cal-date">{Number(c.day.slice(8, 10))}</span>
                  {chips.map((ev) => {
                    const startsBefore = ev.all_day && eventDays(ev)[0] < c.day;
                    const goesOn = ev.all_day && lastDay(ev) > c.day;
                    return <span key={`${ev.id ?? ev.start}:${ev.title}`} aria-hidden
                      className={`cal-chip${ev.all_day ? " allday" : ""}${startsBefore ? " from-left" : ""}${goesOn ? " to-right" : ""}`}>
                      {chipPart(ev, c.day)}</span>;
                  })}
                  {more > 0 && <span className="cal-more" aria-hidden>+{more} more</span>}
                </button>
              );
            })}
          </div>
        ))}
      </div>
      {shown && <aside className="cal-day-panel card" aria-label={`Events on ${shortDay(shown)}`}>
        <DayList day={shown} today={today} events={events} onEvent={onEvent} onAdd={onAdd} />
      </aside>}
    </div>
  );
}

function WeekView({ events, anchor, today, wide, onEvent, onSlot }: {
  events: CalEvent[]; anchor: string; today: string; wide: boolean; onEvent: (ev: CalEvent) => void; onSlot: (day: string, hhmm: string) => void;
}) {
  const days = weekDays(anchor);
  const scroller = useRef<HTMLDivElement>(null);
  const perDay = days.map((d) => {
    const on = eventsOn(events, d);
    return { d, allDay: on.filter((e) => e.all_day), ...splitDay(on, d, GRID_FROM, GRID_TO) };
  });
  const earliest = Math.min(...perDay.flatMap((p) => p.grid.map((l) => l.top)), Infinity);
  const startKey = `${days[0]}:${earliest}`;
  useEffect(() => {
    const el = scroller.current;
    if (el) el.scrollTop = Number.isFinite(earliest) ? Math.max(0, (Math.max(earliest, GRID_FROM) - GRID_FROM) * PX_PER_MIN - 8) : 0;
    // only when the week or its earliest event changes, not on every refetch
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [startKey]);

  if (!wide) {
    return <div className="cal-week-list">{days.map((d) => <DayList key={d} day={d} today={today} events={events} onEvent={onEvent}
      onAdd={(day) => onSlot(day, "09:00")} />)}</div>;
  }
  const anyAllDay = perDay.some((p) => p.allDay.length);
  const anyBefore = perDay.some((p) => p.before.length);
  const anyAfter = perDay.some((p) => p.after.length);
  const hours = Array.from({ length: HOUR_TO - HOUR_FROM }, (_, i) => HOUR_FROM + i);
  const outRow = (label: string, pick: (p: typeof perDay[number]) => CalEvent[]) => (
    <div className="cal-wrow cal-wout"><span className="cal-gutter">{label}</span>
      {perDay.map((p) => <div key={p.d} className="cal-wcell">{pick(p).map((ev) => (
        <button key={`${ev.id ?? ev.start}:${ev.title}`} className="cal-chip cal-chip-btn" onClick={() => onEvent(ev)}>
          {chipText(ev, p.d)}</button>))}</div>)}
    </div>
  );
  return (
    <div className="cal-week">
      <div className="cal-wrow cal-whead"><span className="cal-gutter" />
        {days.map((d, i) => <div key={d} className={`cal-wday${d === today ? " today" : ""}`}><span>{WEEKDAYS[i]}</span>
          <b className="cal-date">{Number(d.slice(8, 10))}</b></div>)}
      </div>
      {anyAllDay && <div className="cal-wrow cal-wallday"><span className="cal-gutter">All day</span>
        {perDay.map((p) => <div key={p.d} className="cal-wcell">{p.allDay.map((ev) => (
          <button key={`${ev.id ?? ev.start}:${ev.title}`} onClick={() => onEvent(ev)}
            className={`cal-chip cal-chip-btn allday${eventDays(ev)[0] < p.d ? " from-left" : ""}${lastDay(ev) > p.d ? " to-right" : ""}`}>{titleOf(ev)}</button>))}</div>)}
      </div>}
      {anyBefore && outRow(`Before ${String(HOUR_FROM).padStart(2, "0")}:00`, (p) => p.before)}
      <div className="cal-hours" ref={scroller}>
        <div className="cal-hours-inner" style={{ height: (GRID_TO - GRID_FROM) * PX_PER_MIN }}>
          <div className="cal-gutter cal-hour-labels">{hours.map((h) => (
            <span key={h} style={{ top: (h * 60 - GRID_FROM) * PX_PER_MIN }}>{String(h).padStart(2, "0")}:00</span>))}</div>
          {perDay.map((p) => (
            <div key={p.d} className={`cal-wcol${p.d === today ? " today" : ""}`}>
              {hours.map((h) => (
                <button key={h} className="cal-slot" style={{ top: (h * 60 - GRID_FROM) * PX_PER_MIN, height: 60 * PX_PER_MIN }}
                  aria-label={`Add an event at ${String(h).padStart(2, "0")}:00 on ${shortDay(p.d)}`}
                  onClick={(e) => {
                    const r = e.currentTarget.getBoundingClientRect();
                    const half = e.clientY - r.top >= r.height / 2 && e.detail > 0;  // a keyboard press is the full hour
                    onSlot(p.d, `${String(h).padStart(2, "0")}:${half ? "30" : "00"}`);
                  }} />
              ))}
              {p.grid.map((l) => {
                const top = (Math.max(l.top, GRID_FROM) - GRID_FROM) * PX_PER_MIN;
                const bottom = (Math.min(l.top + l.height, GRID_TO) - GRID_FROM) * PX_PER_MIN;
                const short = bottom - top < 34;
                return (
                  <button key={`${l.event.id ?? l.event.start}:${l.event.title}`} className={`cal-wev${short ? " short" : ""}`}
                    style={{ top, height: Math.max(16, bottom - top - 2), left: `calc(${(l.col / l.cols) * 100}% + 2px)`,
                      width: `calc(${100 / l.cols}% - 4px)` }}
                    onClick={() => onEvent(l.event)}>
                    <b>{titleOf(l.event)}</b>{!short && <span>{timeRange(l.event.start, l.event.end)}</span>}
                  </button>
                );
              })}
            </div>
          ))}
        </div>
      </div>
      {anyAfter && outRow(`After ${HOUR_TO}:00`, (p) => p.after)}
    </div>
  );
}

function AgendaView({ events, anchor, today, onEvent, loading }: {
  events: CalEvent[]; anchor: string; today: string; onEvent: (ev: CalEvent) => void; loading: boolean;
}) {
  const groups = groupAgenda(events, today, AGENDA_DAYS - 1, anchor);
  if (loading) return <p className="muted">Loading…</p>;
  if (!groups.length) return <p className="empty">Nothing on your calendar from {shortDay(anchor)} to {shortDay(addDaysIso(anchor, AGENDA_DAYS - 1))}.</p>;
  return <div className="cal-agenda">{groups.map((g) => <DayList key={g.day} day={g.day} today={today} events={g.events} onEvent={onEvent} />)}</div>;
}

// --- the event's details --------------------------------------------------------------------------------------

function EventSheet({ ev, today, onClose }: { ev: CalEvent; today: string; onClose: () => void }) {
  const link = safeLink(ev.html_link);
  return (
    <Overlay label={titleOf(ev)} onClose={onClose} className="cal-sheet">
      <div className="cal-sheet-head">
        <h2>{titleOf(ev)}</h2>
        <p className="cal-when">{whenLine(ev, today)}</p>
      </div>
      {ev.location?.trim() && <div className="cal-field"><span className="field-label">Where</span><p>{ev.location}</p></div>}
      {ev.organizer_email && <div className="cal-field"><span className="field-label">Organizer</span><p>{ev.organizer_email}</p></div>}
      {ev.attendees.length > 0 && <div className="cal-field"><span className="field-label">{attendeeCount(ev.attendees.length)}</span>
        <ul className="cal-guests">{ev.attendees.map((a) => <li key={a.email}><span className="grow">{a.email}</span>
          <span className="small muted">{responseWord(a.response)}</span></li>)}</ul></div>}
      {ev.description?.trim() && <div className="cal-field"><span className="field-label">Notes</span>
        <p className="cal-desc">{ev.description}</p></div>}
      <p className="small muted">From your Google Calendar, written by whoever made the event.</p>
      <div className="cal-sheet-actions">
        {link && <a className="cal-open" href={link} target="_blank" rel="noreferrer">Open in Google Calendar <Icon name="ext" size={14} /></a>}
        <button className="big confirm-cancel" onClick={onClose}>Close</button>
      </div>
    </Overlay>
  );
}

// --- the Add form ---------------------------------------------------------------------------------------------

function AddSheet({ start, onClose, onAdded }: { start: EventForm; onClose: () => void; onAdded: (msg: string) => void }) {
  const [f, setF] = useState<EventForm>(start);
  const [endTouched, setEndTouched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // One id per submit; a retry of the same, unchanged submit reuses it so Google gets one event, not two.
  const last = useRef<{ id: string; body: string } | null>(null);
  const guests = splitGuests(f.guests);
  const set = (patch: Partial<EventForm>) => setF((x) => ({ ...x, ...patch }));

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const problem = formProblem(f);
    if (problem) { setError(problem); return; }
    const draft = JSON.stringify(eventBody(f, ""));
    const id = last.current && last.current.body === draft ? last.current.id : newRequestId();
    last.current = { id, body: draft };
    setBusy(true);
    setError(null);
    try {
      const r = await calendarApi.add(eventBody(f, id));
      const label = dayLabel(f.date, localIsoDate(Date.now()));
      const when = label === "Today" || label === "Tomorrow" ? label.toLowerCase() : label;
      onAdded(r.existing ? `Already in your calendar: ${titleOf(r.event)}, ${when}.` : `Added to your calendar: ${f.title.trim()}, ${when}.`);
    } catch (err) {
      // a 409 wrote nothing (not connected, or this submit's event was deleted in Google): the next tap is a new add
      if (err instanceof ApiError && err.status === 409) last.current = null;
      setError(errorText(err, "Couldn't add the event. Check your connection and try again."));
      setBusy(false);
    }
  }

  return (
    <Overlay label="Add event" onClose={onClose} className="cal-sheet cal-add-sheet" initialFocus="#cal-title">
      <div className="move-head"><h2>Add event</h2><p>To your main Google Calendar. Times are local time.</p></div>
      <form className="cal-form" onSubmit={submit} noValidate>
        <label>Title<input id="cal-title" value={f.title} maxLength={1000} onChange={(e) => set({ title: e.target.value })} /></label>
        <div className="cal-form-row">
          <label className="grow">Date<input type="date" value={f.date} onChange={(e) => set({ date: e.target.value })} /></label>
          <label className="check cal-allday"><input type="checkbox" checked={f.allDay} onChange={(e) => set({ allDay: e.target.checked })} />All day</label>
        </div>
        {!f.allDay && <div className="cal-form-row">
          <label className="grow">Start<input type="time" step={300} value={f.start}
            onChange={(e) => set({ start: e.target.value, ...(endTouched ? {} : { end: defaultEnd(e.target.value) }) })} /></label>
          <label className="grow">End<input type="time" step={300} value={f.end}
            onChange={(e) => { setEndTouched(true); set({ end: e.target.value }); }} /></label>
        </div>}
        {!f.allDay && f.end && f.start && f.end < f.start && <p className="small muted cal-hint">Ends the next day.</p>}
        <label>Location<input value={f.location} maxLength={1000} onChange={(e) => set({ location: e.target.value })} /></label>
        <label>Notes<textarea rows={3} value={f.notes} maxLength={10000} onChange={(e) => set({ notes: e.target.value })} /></label>
        <label>Guests<input value={f.guests} inputMode="email" autoCapitalize="none" autoCorrect="off" spellCheck={false}
          placeholder="Emails, separated by commas" onChange={(e) => set({ guests: e.target.value })} /></label>
        {guests.length > 0 && <div className="cal-invite">
          <label className="check"><input type="checkbox" checked={f.emailGuests} onChange={(e) => set({ emailGuests: e.target.checked })} />
            Email the invitation to guests</label>
          <p className={`small${f.emailGuests ? " note-warn" : " muted"}`}>{f.emailGuests ? inviteLine(guests)
            : "Off: the guests are added to the event, and Google emails nobody."}</p>
        </div>}
        {error && <p className="note note-error small" role="alert">{error}</p>}
        <div className="confirm-actions">
          <button className="big primary" disabled={busy}>{busy ? "Adding…" : "Add to calendar"}</button>
          <button type="button" className="big confirm-cancel" disabled={busy} onClick={onClose}>Cancel</button>
        </div>
      </form>
    </Overlay>
  );
}
