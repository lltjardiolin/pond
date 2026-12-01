"""FastAPI app: lifespan wiring, request hardening, background connectivity probes."""
import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import (calendar, calendar_google, catalog, chat, connector, daily_runs, deliveries, drive_save, ideas, instance,
               leads, orch_runs, mail,
               memvault, outbound, pond_agents, pond_turns, push, reminders, sandbox, scheduler, sessions,
               skills, version, weekly, worker)
# pond_agents and skills register the pond_agent and pond_skill card approvers when imported (Release 3.9 Task 8)
from .api import (agent_routes, attachment_routes, auth_routes, automation_routes, board_routes, brand_routes,
                  calendar_routes,
                  catchup_routes,
                  chat_routes, connect_routes, connection_routes, deps, hook_routes,
                  documents_routes, idea_routes, lead_routes,
                  mail_routes, memory_routes, orchestrator_routes, people_routes, pond_routes, proposal_routes,
                  push_routes,
                  reminder_routes, venture_routes, version_routes, week_routes,
                  work_routes)
from .config import Settings, get_settings
from .connectors import apollo
from .connectors.base import ConnectorError
from .connectors.hermes import HermesConnector
from .connectors.webhook import WebhookConnector
from .db import make_pool, migrate
from .registry import Registry, load_config, probe, sync_config

log = logging.getLogger("uacc")
PUSH_FLUSH_S = 30  # with the 2-minute batch window, a push leaves at most ~2.5 minutes after the first event
FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "dist"

# Final review I1: the app's pages (not the API) may frame and embed only their own blob: addresses, so a PDF the
# app read with its own sign-in shows inside it. Nothing may frame Pond (frame-ancestors, X-Frame-Options).
APP_FRAMES = "; frame-src 'self' blob:; object-src 'self' blob:"

SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                                "base-uri 'none'; form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=31536000",
}


async def _sweep_interrupted(pool) -> None:
    """An OpenClaw turn (or, Release 3.9, a Pond agent's task turn) runs inside this process; after a restart it cannot
    be resumed or safely retried. Mark it uncertain so it no longer blocks dispatch, and tell the owner."""
    async with pool.connection() as conn, conn.transaction():
        rows = await (await conn.execute(
            """update message_commands c set state = 'uncertain',
                   reconciliation = 'interrupted by a restart; not retried', updated_at = now()
               where c.mode in ('openclaw_cli', 'pond') and c.state = 'sent'
               returning c.id, c.actor_user_id, c.mode,
                   (select p.display_name from profiles p
                    where p.integration_id = c.integration_id and p.profile_key = c.profile_key) as agent""")
        ).fetchall()
        for r in rows:
            await conn.execute("""update tasks set execution_state = 'failed', updated_at = now()
                                  where message_command_id = %s and execution_state in ('queued', 'running')""", (r["id"],))
            if r["mode"] == "pond":
                title, body = ("Pond task outcome unknown",
                               f"The command center restarted while {r['agent'] or 'a Pond agent'} was working. "
                               "Check its page in Pond before re-sending.")
            else:
                env, agent = instance.openclaw_names()
                title, body = (f"{env} task outcome unknown",
                               f"The command center restarted while {agent} was working. Check {env} before re-sending.")
            await worker.notify(conn, r["actor_user_id"], "send_uncertain", title, body, {},
                                f"cmd:{r['id']}:interrupted")


async def _purge_expired(pool) -> None:
    async with pool.connection() as conn:
        await conn.execute("delete from webauthn_challenges where expires_at < now() - interval '1 hour'")
        await conn.execute("delete from web_sessions where expires_at < now() - interval '7 days'")


async def _probe_loop(app: FastAPI) -> None:
    state = app.state
    while True:
        try:
            await _purge_expired(state.pool)
        except OSError:
            pass
        for integration_id in state.registry.integration_ids():
            try:
                await probe(state.pool, state.registry, state.hermes, integration_id)
            except (ConnectorError, OSError) as exc:
                log.warning("probe %s failed: %s", integration_id, type(exc).__name__)
        await asyncio.sleep(state.settings.probe_interval_seconds)


def create_app(settings: Settings | None = None, *, start_background: bool = True) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        process_started = datetime.now(UTC)  # an orchestrator turn created before this belongs to an earlier process
        memvault.configure(settings)  # before sync_config: the registry hook writes agent stubs
        pool = make_pool(settings)
        await pool.open()
        if settings.migrate_on_start:
            await migrate(pool)
        integrations = load_config(settings.integrations_file, tailnet_suffix=settings.tailnet_suffix,
                                   webhook_hosts=settings.webhook_hosts)
        await sync_config(pool, integrations)
        # Two clients: `client` for push services and the LLM providers (public hosts); `agent_client` for agents and
        # webhooks only, through the address-checked transport (uacc.outbound: every connection goes to an address
        # that passed the rule, so a name that re-resolves elsewhere is never reached).
        client = httpx.AsyncClient(timeout=settings.connector_timeout_seconds, follow_redirects=False)
        agent_client = outbound.client(settings)
        app.state.settings, app.state.pool = settings, pool
        mail.SETTINGS = settings  # the approver and the worker read email_enabled at the moment they act
        app.state.registry, app.state.hermes = Registry(integrations), HermesConnector(agent_client)
        # Release 3.9: the agents that live in Pond join the registry (and their integrations/profiles rows)
        pond_agents.REGISTRY, pond_agents.POOL = app.state.registry, pool
        await pond_agents.refresh(pool)
        sandbox.SOCKET = settings.sandbox_socket  # Release 3.9 Task 5: the helper's socket (sandbox tools, Files tab)
        app.state.http = client
        worker.REPLY_BASE = {"origin": settings.origin, "public_url": settings.public_url}
        app.state.webhook = WebhookConnector(agent_client, **worker.REPLY_BASE)
        # Release 3.4 Task 7: the curated connector catalog, and the one client outside connectors (Apollo) use: it
        # reaches only the catalog's hosts, on 443, at public addresses (uacc.outbound public_hosts).
        app.state.catalog = catalog.CURRENT = catalog.load(settings.connectors_path)
        outside_http = app.state.outside_http = outbound.client(settings,
                                                                public_hosts=catalog.all_hosts(app.state.catalog))
        apollo.SETTINGS, apollo.HTTP = settings, outside_http  # Task 8: the orchestrator's Apollo tools read these at call time
        # Release 3.8: Google (OAuth token endpoint and the Calendar API) through its own catalog-style client: those
        # two hosts only, 443, public addresses, no redirects
        google_http = calendar_google.HTTP = outbound.client(settings, public_hosts=calendar_google.GOOGLE_HOSTS)
        calendar_google.POOL = pool  # the reconnect mark commits on its own connection
        # Release 3.10 Task 9: a delivered file goes to its owner's Drive in the background; Drive connecting queues
        # the deliveries that waited for it
        drive_save.POOL, drive_save.STATE = pool, app.state
        deliveries.on_delivered = drive_save.enqueue
        calendar_google.on_drive_connected = drive_save.catch_up
        # Release 3: one in-process scheduler. Later tasks add their jobs with app.state.scheduler.register/daily
        # before the loop starts (the loop only runs with the background workers).
        app.state.push_http = client
        app.state.scheduler = sched = scheduler.Scheduler(pool)
        sched.register("push.flush", PUSH_FLUSH_S,
                       lambda now: push.flush(pool, now, settings=settings, client=client))
        sched.register("reminders.fire", reminders.FIRE_EVERY_S, lambda now: reminders.fire_due(pool, now))
        # Release 3.8 Task 2: every connected person's calendar cache, every 10 minutes, as a background task (the
        # tick never waits on Google; at most one run in flight)
        sched.register("calendar.sync", calendar.SYNC_EVERY_S, lambda now: calendar.schedule_sync(pool, now))
        sched.register("mail.sync", settings.mail_sync_seconds,
                       lambda now: mail.scheduled_sync(pool, now, settings=app.state.settings))
        # Task 5: 07:00 morning plan (recovery until 12:00) and 18:00 evening report (until 23:00), local; they run
        # only with settings.automations_enabled and when the person has not paused them.
        # Release 3.2a: the memory vault's hourly reconcile (orphans, changed notes, vault switched off).
        sched.register("vault.reconcile", memvault.RECONCILE_EVERY_S, lambda now: memvault.reconcile_all(pool, now))
        # Release 3.4: the leads' mail dates (last contact, VERIFIED) and the 7-day purge of unconfirmed leads.
        sched.register("leads.refresh", leads.REFRESH_EVERY_S, lambda now: leads.refresh(pool, now))
        # Release 3.4 Task 5: ideas untouched for 30 days are parked (no model, no notification); unconfirmed ideas
        # older than 7 days are purged.
        sched.register("ideas.park", ideas.PARK_EVERY_S, lambda now: ideas.run(pool, now))
        # Release 3.4 Task 8: 24 hours after an orchestrator turn that read Apollo, its answer becomes a notice.
        sched.register("apollo.purge", apollo.PURGE_EVERY_S, lambda now: apollo.purge(pool, now))
        # Release 3.7 Task 6: agent sessions in Chat; a round whose 20 minutes ran out moves on (the worker's hook
        # after each reply moves the others at once). The registry is read at each tick (a config reload replaces it).
        sched.register("sessions.tick", sessions.TICK_S, lambda now: sessions.tick(pool, app.state.registry, now))
        # Release 3.7 Task 7: the orchestrator's wrap-up of an ended session (started at once after Stop); the orchestrator busy or capped:
        # retried here every 60 s for up to 30 minutes.
        sched.register("sessions.wrapup", sessions.TICK_S, lambda now: sessions.wrapup_tick(app.state, now))
        app.state.daily_runs = daily_runs.DailyRuns(app.state)
        app.state.daily_runs.register(sched)
        # Release 3.3: the Friday 17:00 weekly review (recovery until Sunday 12:00, local), same switches and pause.
        app.state.weekly_review = weekly.WeeklyReview(app.state)
        app.state.weekly_review.register(sched)
        # Release 3.6 Task 1: the orchestrator turns started from the app (POST /orchestrator/runs) and their live events
        app.state.orch_runs = orch_runs.Registry()
        # Release 3.9 Task 6: the Pond agents' Talk box runs, keyed by the agent's id (one at a time per agent)
        app.state.pond_runs = orch_runs.Registry()
        pond_turns.STATE = app.state
        tasks = []
        await chat.start(app)
        if runtime is not None:
            await connector.start(app)
        if start_background:
            await _sweep_interrupted(pool)
            # Release 3.6 Task 2: orchestrator turns the last process was running when it stopped are stored interrupted
            await orchestrator_routes.sweep_interrupted_turns(pool, process_started)
            # Task 9: a save the last process was running is failed; last round (A2): the waiting automatic saves
            # the lost in-memory queue held are queued again (owners with Drive connected)
            await drive_save.startup(pool)
        if start_background and settings.workers_enabled:
            tasks = [asyncio.create_task(_probe_loop(app)),
                     asyncio.create_task(worker.loop(pool, app.state.registry, app.state.hermes)),
                     asyncio.create_task(sched.loop())]
        try:
            async with runtime.session_manager.run() if runtime is not None else contextlib.nullcontext():
                try:
                    yield
                finally:
                    # Release 3.6 Task 2: from here a cancelled orchestrator turn (connector, automation, Chat, app) is
                    # stored interrupted by run_ask, not stopped and not left running
                    app.state.orch_runs.closing = True
                    app.state.pond_runs.closing = True
                    if runtime is not None:
                        await connector.stop(app)
        finally:
            # the scheduler and worker first: a scheduler tick must not start a mail sync once mail.stop() runs
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await app.state.orch_runs.close()  # viewers hear "interrupted" before the turns are cancelled
            await app.state.pond_runs.close()
            await drive_save.stop()
            await chat.stop(app)
            await calendar.stop()
            await mail.stop()
            await client.aclose()
            await agent_client.aclose()
            await outside_http.aclose()
            await google_http.aclose()
            await pool.close()

    app = FastAPI(title="UACC", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # Release 3.6.2 Task 2: the build this server serves (GET /api/v2/version), read from index.html now and again
    # whenever the file changes
    app.state.build_reader = version.BuildReader(FRONTEND)
    # Release 3.8: uvicorn's access line for the Google OAuth callback drops its query string (state and code)
    calendar_google.install_log_redaction()

    @app.middleware("http")
    async def harden(request: Request, call_next):
        # State-changing API calls must come from our own origin and carry the custom header
        # (cross-site forms cannot set it). Cookies are also SameSite=Strict.
        if request.url.path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("x-uacc-request") != "1" or request.headers.get("origin") != settings.origin:
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        response = await call_next(request)
        api = request.url.path.startswith("/api/")
        for key, value in SECURITY_HEADERS.items():
            if key == "Content-Security-Policy" and not api:
                value += APP_FRAMES
            response.headers.setdefault(key, value)
        # every API answer is no-store; Release 3.10 Task 4: a logo says "private, no-store", which is no weaker
        if request.url.path.startswith("/api/") and response.headers.get("Cache-Control") != "private, no-store":
            response.headers["Cache-Control"] = "no-store"
        return response

    app.include_router(auth_routes.router)
    app.include_router(people_routes.router)
    app.include_router(agent_routes.router)
    app.include_router(work_routes.router)
    app.include_router(orchestrator_routes.router)
    app.include_router(proposal_routes.router)
    app.include_router(documents_routes.router)
    app.include_router(connection_routes.router)
    app.include_router(chat_routes.router)
    app.include_router(attachment_routes.router)
    app.include_router(push_routes.router)
    app.include_router(reminder_routes.router)
    app.include_router(catchup_routes.router)
    app.include_router(board_routes.router)
    app.include_router(mail_routes.router)
    app.include_router(automation_routes.router)
    app.include_router(memory_routes.router)
    app.include_router(venture_routes.router)
    app.include_router(brand_routes.router)  # Release 3.10 Task 4: Settings -> Ventures -> Brand
    app.include_router(lead_routes.router)  # Release 3.4 Task 3: the Leads list
    app.include_router(connect_routes.router)  # Release 3.4 Task 7: outside connectors (Apollo)
    app.include_router(idea_routes.router)  # Release 3.4 Task 5: the Ideas list
    app.include_router(week_routes.router)  # Release 3.3 Task 7: the Review screen (Week)
    app.include_router(calendar_routes.router)  # Release 3.8: Settings -> Calendar, connect and disconnect
    app.include_router(pond_routes.router)  # Release 3.9 Task 2: agents that live in Pond
    app.include_router(version_routes.router)  # Release 3.6.2 Task 2: "A new version of Pond is ready."
    app.include_router(hook_routes.router)  # Release 3.3 Task 10: webhook agents' replies (no session, no cookies)

    # Release 2: the Claude / ChatGPT connector, before the SPA catch-all. Its host guard is always on: with the
    # connector off, the public host serves nothing at all.
    runtime = connector.mount(app, settings)
    app.add_middleware(connector.PublicHostGuard, settings=settings)

    @app.get("/healthz", dependencies=[Depends(deps.public)])
    async def healthz():
        return {"ok": True}

    if FRONTEND.exists():
        app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False, dependencies=[Depends(deps.public)])
        async def spa(path: str):
            candidate = (FRONTEND / path).resolve()
            if path and candidate.is_file() and FRONTEND in candidate.parents:
                return FileResponse(candidate)
            # index.html names the hashed assets, so it must revalidate; the assets themselves keep their caching
            return FileResponse(FRONTEND / "index.html", headers={"Cache-Control": "no-cache"})

    return app


