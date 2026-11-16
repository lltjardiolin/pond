"""Release 3.6: orchestrator turns started from the app run in their own task, so a viewer leaving (a locked phone, a closed
tab) never stops them. Each run keeps its event log in memory (AG-UI event names); any number of viewers replay it
from a sequence number and then follow it live. The registry holds each person's runs while they run and for KEEP_S
seconds after (the service is one process, and the question gate allows one orchestrator turn per person at a time).
A STEP_STARTED may have no STEP_FINISHED (the tool raised or was cancelled): viewers drop it at the terminal event."""
import asyncio
import json
import logging
import time
from typing import AsyncIterator
from uuid import UUID, uuid4

from . import instance

log = logging.getLogger("uacc.orch_runs")
KEEP_S = 60  # how long a finished run stays live (resume, a second device) before only the saved turn remains
KEEPALIVE_S = 15  # an SSE comment this often, so proxies and phones keep an idle stream open
# Each SSE response ends after this long even with the run still going (the client reconnects with after=<last seq>):
# an open stream never holds up a graceful restart for a whole turn (uvicorn waits for open responses first).
STREAM_MAX_S = 30
TERMINAL = frozenset({"RUN_FINISHED", "RUN_ERROR"})
# Release 3.6 Task 2: the stored error (and the RUN_ERROR message) of a turn the owner stopped, and of one a restart cut off
STOPPED_TEXT = f"Stopped. Anything {instance.orchestrator()} already did is shown above."
INTERRUPTED_TEXT = f"Interrupted: the app restarted before {instance.orchestrator()} finished."
STOP_GRACE_S = 5  # Stop lets a tool call already running finish for this long before the turn is cancelled
STOP_WAIT_S = 5  # then how long Stop waits for the cancelled turn to store its stopped state

Event = dict  # {"seq": 1-based per run, "type": AG-UI name, ...the event's fields}


def _clock() -> float:
    return time.monotonic()


class Run:
    """One orchestrator turn's live state. `turn_id` and `thread_id` are set when the turn row exists (just before
    RUN_STARTED); `task` is the detached job; `events` the log; `done` once a terminal event is in it."""

    def __init__(self, user_id: UUID):
        self.user_id = user_id
        self.turn_id: UUID | None = None
        self.thread_id: UUID | None = None
        self.task: asyncio.Task | None = None
        self.ctx = None  # the turn's agent_tools.TurnContext, once it exists
        self.events: list[Event] = []
        self.done = False
        self.finished_at: float | None = None
        self.started = asyncio.Event()  # set with RUN_STARTED: the POST /runs handler waits for it
        self.stopping = False  # Stop was pressed: run_ask stores the turn stopped when its task is cancelled
        self._wake = asyncio.Event()  # replaced on every emit; followers wait on the one they saw

    def emit(self, type: str, **fields) -> None:
        """Append an event and wake every follower. Nothing is added after the terminal event."""
        if self.done:
            return
        self.events.append({"seq": len(self.events) + 1, "type": type, **fields})
        if type == "RUN_STARTED":
            self.started.set()
        if type in TERMINAL:
            self.done, self.finished_at = True, _clock()
        wake, self._wake = self._wake, asyncio.Event()
        wake.set()

    async def follow(self, after: int = 0, *, idle: float | None = None,
                     deadline: float | None = None) -> AsyncIterator[Event | None]:
        """The events with seq > `after` (the buffered ones first, then live ones), ending after the terminal event.
        With `idle`, yields None whenever that many seconds pass with no event (the SSE keepalive). With `deadline`
        (event-loop time), it also ends once that time has passed, terminal event or not."""
        seen = max(0, after)
        loop = asyncio.get_running_loop()
        while True:
            wake = self._wake
            while seen < len(self.events):
                event = self.events[seen]
                seen += 1
                yield event
                if event["type"] in TERMINAL:
                    return
            if self.done:
                return
            timeout = idle
            if deadline is not None:
                left = deadline - loop.time()
                if left <= 0:
                    return
                timeout = left if timeout is None else min(timeout, left)
            try:
                await asyncio.wait_for(wake.wait(), timeout)
            except TimeoutError:
                if deadline is not None and loop.time() >= deadline:
                    return
                yield None

    async def stop(self) -> bool:
        """Stop the run (approved item 3: a step already running finishes; nothing new starts): no tool call starts
        from now on (call_tool refuses it, TurnContext.stopping), the one running gets up to STOP_GRACE_S seconds,
        then the task is cancelled and run_ask stores the turn stopped. False if the run had already finished, or
        finished anyway (the cancel landed after its answer was saved: it ends with RUN_FINISHED)."""
        if self.task is None or self.task.done() or self.done:
            return False
        self.stopping = True
        ctx = self.ctx
        if ctx is not None:
            ctx.stopping = True
            loop = asyncio.get_running_loop()
            deadline = loop.time() + STOP_GRACE_S
            while getattr(ctx, "running", 0) > 0 and loop.time() < deadline and not self.task.done():
                await asyncio.sleep(0.02)
        self.task.cancel()
        await asyncio.wait({self.task}, timeout=STOP_WAIT_S)
        return not (self.done and self.events[-1]["type"] == "RUN_FINISHED")

    def settled(self, task: asyncio.Task) -> None:
        """The task's done callback: its outcome is read (no "never retrieved" warning), and a run that began but
        ended with no terminal event (a bug) still ends its viewers' streams."""
        if task.cancelled():
            exc = None
        else:
            exc = task.exception()
            if exc is not None and getattr(exc, "status_code", None) is None:
                log.error("orchestrator run failed", exc_info=exc)
        if self.events and not self.done:
            self.emit("RUN_ERROR", message="The orchestrator hit an internal error.", code="internal",
                      threadId=str(self.thread_id) if self.thread_id else None)


class Registry:
    """Each person's runs: the running one and those finished less than KEEP_S seconds ago."""

    def __init__(self):
        self._runs: dict[UUID, list[Run]] = {}
        # The app is shutting down (set first thing, before any task is cancelled): an orchestrator turn cancelled from now
        # on, with or without a sink, is stored interrupted (INTERRUPTED_TEXT), not stopped.
        self.closing = False

    def register(self, run: Run) -> None:
        self._live(run.user_id).append(run)
        if run.task is not None:
            run.task.add_done_callback(run.settled)

    def _live(self, user_id) -> list[Run]:
        now = _clock()
        runs = self._runs.setdefault(user_id, [])
        runs[:] = [r for r in runs
                   if not (r.task is not None and r.task.done() and r.turn_id is None)  # ended, never started
                   and (not r.done or now - r.finished_at < KEEP_S)]
        return runs

    def current(self, user_id) -> Run | None:
        """The person's latest run that has started: running, or finished less than KEEP_S seconds ago."""
        started = [r for r in self._live(user_id) if r.turn_id is not None]
        return started[-1] if started else None

    def get(self, user_id, turn_id) -> Run | None:
        return next((r for r in self._live(user_id) if r.turn_id == turn_id), None)

    async def close(self) -> None:
        """At shutdown: every running run tells its viewers it was interrupted, then its task is cancelled."""
        self.closing = True
        running = [r for runs in self._runs.values() for r in runs if r.task is not None and not r.task.done()]
        for run in running:
            if run.events:
                run.emit("RUN_ERROR", message=INTERRUPTED_TEXT, code="interrupted",
                         threadId=str(run.thread_id) if run.thread_id else None)
            run.task.cancel()
        if running:
            await asyncio.gather(*(r.task for r in running), return_exceptions=True)


async def settle(coro):
    """Run a turn's finalising write to the end even if its task is cancelled meanwhile (a second Stop, shutdown),
    as chat._settle does: the write is shielded and awaited until it finishes; a cancel that arrived is re-raised
    afterwards, and so is the write's own exception when no cancel came."""
    task = asyncio.ensure_future(coro)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    if cancelled:
        if not task.cancelled() and task.exception() is not None:
            log.error("orchestrator finalising write failed", exc_info=task.exception())
        raise asyncio.CancelledError
    return task.result()


# --- Release 3.6 Task 3: live answer text -----------------------------------------------------------------------

MEMORY_OPEN = "```uacc-memory"  # orchestrator.MEMORY_BLOCK's opening fence
FENCE = "```"


class TextFilter:
    """Takes a ```uacc-memory {...}``` block out of text that arrives in pieces (stateful across deltas): feed()
    returns what may be shown now, holding back a tail that could still start a block; flush() returns that tail at
    the end of a message (a block never closed is dropped whole)."""

    def __init__(self):
        self._buf = ""
        self._inside = False

    def feed(self, delta: str) -> str:
        self._buf += delta
        out = []
        while True:
            if self._inside:
                end = self._buf.find(FENCE)
                if end < 0:
                    self._buf = self._buf[-(len(FENCE) - 1):]  # a closing fence may span the next delta
                    break
                self._buf, self._inside = self._buf[end + len(FENCE):], False
                continue
            start = self._buf.find(MEMORY_OPEN)
            if start >= 0:
                out.append(self._buf[:start])
                self._buf, self._inside = self._buf[start + len(MEMORY_OPEN):], True
                continue
            keep = next((n for n in range(min(len(self._buf), len(MEMORY_OPEN) - 1), 0, -1)
                         if MEMORY_OPEN.startswith(self._buf[-n:])), 0)
            out.append(self._buf[:len(self._buf) - keep])
            self._buf = self._buf[len(self._buf) - keep:]
            break
        return "".join(out)

    def flush(self) -> str:
        rest = "" if self._inside else self._buf
        self._buf, self._inside = "", False
        return rest


class TextOut:
    """One engine's live answer text for a turn: TEXT_MESSAGE_START / CONTENT / END per model round through
    ctx.on_event, memory blocks filtered out. Does nothing for a turn with no viewer (on_event None: automations,
    the connector, Chat, Send to the orchestrator). The text is provisional; the turn's stored answer replaces it."""

    def __init__(self, ctx):
        self._on_event = getattr(ctx, "on_event", None)
        self._id: str | None = None
        self._filter = TextFilter()

    @property
    def live(self) -> bool:
        return self._on_event is not None

    def _emit(self, type_: str, **fields) -> None:
        try:
            self._on_event(type_, fields)
        except Exception:
            log.exception("orchestrator live event %s could not be sent", type_)

    def _send(self, text: str) -> None:
        if not text:
            return
        if self._id is None:
            self._id = uuid4().hex
            self._emit("TEXT_MESSAGE_START", messageId=self._id)
        self._emit("TEXT_MESSAGE_CONTENT", messageId=self._id, delta=text)

    def delta(self, text: str) -> None:
        """A piece of the current round's text."""
        if self._on_event is not None and text:
            self._send(self._filter.feed(text))

    def end(self) -> None:
        """The current round's text is complete (its message ends, if it had any text)."""
        if self._on_event is None:
            return
        self._send(self._filter.flush())
        if self._id is not None:
            self._emit("TEXT_MESSAGE_END", messageId=self._id)
            self._id = None

    def message(self, text: str) -> None:
        """A whole message at once (ChatGPT's agent_message)."""
        self.delta(text)
        self.end()


def frame(event: Event) -> str:
    return f"id: {event['seq']}\nevent: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"


async def sse(run: Run, after: int) -> AsyncIterator[str]:
    """The run's events from `after` as text/event-stream frames, a keepalive comment every KEEPALIVE_S seconds of
    quiet; it ends after the terminal event, or after STREAM_MAX_S seconds (the client then reconnects with
    after=<last seq>). Only reads the log: a viewer leaving cancels this, never the run."""
    deadline = asyncio.get_running_loop().time() + STREAM_MAX_S
    async for event in run.follow(after, idle=KEEPALIVE_S, deadline=deadline):
        yield ": keepalive\n\n" if event is None else frame(event)
