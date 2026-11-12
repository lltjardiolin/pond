"""FastAPI app: lifespan wiring, request hardening, background connectivity probes."""
import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import chat, connector, daily_runs, instance, mail, memvault, push, reminders, scheduler, worker
from .api import (agent_routes, attachment_routes, auth_routes, automation_routes, board_routes, catchup_routes,
                  chat_routes, connection_routes,
                  documents_routes,
                  mail_routes, memory_routes, orchestrator_routes, people_routes, proposal_routes, push_routes,
                  reminder_routes,
                  work_routes)
from .config import Settings, get_settings
from .connectors.base import ConnectorError
from .connectors.hermes import HermesConnector
from .db import make_pool, migrate
from .registry import Registry, load_config, probe, sync_config

log = logging.getLogger("uacc")
PUSH_FLUSH_S = 30  # with the 2-minute batch window, a push leaves at most ~2.5 minutes after the first event
FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "dist"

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
    """A NORTHWIND turn runs inside this process; after a restart it cannot be resumed or safely retried.
    Mark it uncertain so it no longer blocks dispatch, and tell the owner."""
    async with pool.connection() as conn, conn.transaction():
        rows = await (await conn.execute(
            """update message_commands set state = 'uncertain', reconciliation = 'interrupted by a restart; not retried',
                   updated_at = now()
               where mode = 'openclaw_cli' and state = 'sent' returning id, actor_user_id""")).fetchall()
        for r in rows:
            await conn.execute("""update tasks set execution_state = 'failed', updated_at = now()
                                  where message_command_id = %s and execution_state in ('queued', 'running')""", (r["id"],))
            env, agent = instance.openclaw_names()
            await worker.notify(conn, r["actor_user_id"], "send_uncertain", f"{env} task outcome unknown",
                                f"The command center restarted while {agent} was working. Check {env} before re-sending.",
                                {}, f"cmd:{r['id']}:interrupted")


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
        memvault.configure(settings)  # before sync_config: the registry hook writes agent stubs
        pool = make_pool(settings)
        await pool.open()
        if settings.migrate_on_start:
            await migrate(pool)
        integrations = load_config(settings.integrations_file)
        await sync_config(pool, integrations)
        client = httpx.AsyncClient(timeout=settings.connector_timeout_seconds, follow_redirects=False)
        app.state.settings, app.state.pool = settings, pool
        mail.SETTINGS = settings  # the approver and the worker read email_enabled at the moment they act
        app.state.registry, app.state.hermes = Registry(integrations), HermesConnector(client)
        # Release 3: one in-process scheduler. Later tasks add their jobs with app.state.scheduler.register/daily
        # before the loop starts (the loop only runs with the background workers).
        app.state.push_http = client
        app.state.scheduler = sched = scheduler.Scheduler(pool)
        sched.register("push.flush", PUSH_FLUSH_S,
                       lambda now: push.flush(pool, now, settings=settings, client=client))
        sched.register("reminders.fire", reminders.FIRE_EVERY_S, lambda now: reminders.fire_due(pool, now))
        sched.register("mail.sync", settings.mail_sync_seconds,
                       lambda now: mail.scheduled_sync(pool, now, settings=app.state.settings))
        # Task 5: 07:00 morning plan (recovery until 12:00) and 18:00 evening report (until 23:00), local; they run
        # only with settings.automations_enabled and when the person has not paused them.
        # Release 3.2a: the memory vault's hourly reconcile (orphans, changed notes, vault switched off).
        sched.register("vault.reconcile", memvault.RECONCILE_EVERY_S, lambda now: memvault.reconcile_all(pool, now))
        app.state.daily_runs = daily_runs.DailyRuns(app.state)
        app.state.daily_runs.register(sched)
        tasks = []
        await chat.start(app)
        if runtime is not None:
            await connector.start(app)
        if start_background:
            await _sweep_interrupted(pool)
        if start_background and settings.workers_enabled:
            tasks = [asyncio.create_task(_probe_loop(app)),
                     asyncio.create_task(worker.loop(pool, app.state.registry, app.state.hermes)),
                     asyncio.create_task(sched.loop())]
        try:
            async with runtime.session_manager.run() if runtime is not None else contextlib.nullcontext():
                try:
                    yield
                finally:
                    if runtime is not None:
                        await connector.stop(app)
        finally:
            # the scheduler and worker first: a scheduler tick must not start a mail sync once mail.stop() runs
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await chat.stop(app)
            await mail.stop()
            await client.aclose()
            await pool.close()

    app = FastAPI(title="UACC", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def harden(request: Request, call_next):
        # State-changing API calls must come from our own origin and carry the custom header
        # (cross-site forms cannot set it). Cookies are also SameSite=Strict.
        if request.url.path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("x-uacc-request") != "1" or request.headers.get("origin") != settings.origin:
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        if request.url.path.startswith("/api/"):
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

    # Release 2: the Claude / ChatGPT connector, before the SPA catch-all. Its host guard is always on: with the
    # connector off, the public host serves nothing at all.
    runtime = connector.mount(app, settings)
    app.add_middleware(connector.PublicHostGuard, settings=settings)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    if FRONTEND.exists():
        app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str):
            candidate = (FRONTEND / path).resolve()
            if path and candidate.is_file() and FRONTEND in candidate.parents:
                return FileResponse(candidate)
            # index.html names the hashed assets, so it must revalidate; the assets themselves keep their caching
            return FileResponse(FRONTEND / "index.html", headers={"Cache-Control": "no-cache"})

    return app


