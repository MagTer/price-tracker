"""FastAPI application factory with scheduler lifespan."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin import get_db
from api.admin import router as admin_router
from domain import metrics
from domain.scheduler import PriceCheckScheduler, scheduler_enabled_from_env
from infra.db import async_session_factory, engine
from infra.leader_lock import PostgresLeaderLock
from infra.logbuffer import install as install_log_buffer
from infra.providers import (
    get_block_registry,
    get_check_log,
    get_email_service,
    get_fetcher,
    get_leaflet,
    get_rate_limiter,
)
from mcp_server.server import get_mcp_app

logger = logging.getLogger(__name__)

# Tail the app's own log records into the in-memory ring buffer the portal's Loggar page
# reads. Done at import (before any request) and idempotent, so tests and prod share it.
install_log_buffer()

mcp_app, mcp_http_app = get_mcp_app()


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp_http_app.lifespan(mcp_http_app):
        # Read before anything starts: an unrecognised value raises here and the app does
        # not come up, rather than guessing which way the operator meant it.
        scheduler_enabled = scheduler_enabled_from_env()
        fetcher = get_fetcher()
        email_service = get_email_service()
        # Only pass email_service if it is actually configured
        scheduler = PriceCheckScheduler(
            session_factory=async_session_factory,
            fetcher=fetcher,
            email_service=email_service if email_service.is_configured() else None,
            # Share the process-wide politeness ledger so background checks and the
            # interactive quick-add fetches throttle against ONE per-store budget.
            rate_limiter=get_rate_limiter(),
            # Share the process-wide circuit breaker too: a bot wall found by the scheduler
            # must silence the "Kolla nu" button and quick-add as well, and vice versa.
            block_registry=get_block_registry(),
            # Durable per-check telemetry (check_attempts). The scheduler is the bulk of the
            # traffic, so without this wiring the table would only ever hold the handful of
            # checks a human triggered by hand.
            attempt_log=get_check_log(),
            # THE veckoblad cross-check. Shared so the butik's erbjudandesida is fetched
            # once per local day no matter how many ICA links come due.
            leaflet=get_leaflet(),
            # One scheduler per database, whatever the replica count (infra/leader_lock.py).
            leader_lock=PostgresLeaderLock(engine),
            enabled=scheduler_enabled,
        )
        await scheduler.start()
        app.state.scheduler = scheduler
        yield
        await scheduler.stop()
        await fetcher.close()


def create_app() -> FastAPI:
    # strict_content_type=False: a JSON body sent without a Content-Type header is read, as
    # it was before FastAPI 0.132 made refusing it the default. Kept by the dependency
    # upgrade of 2026-12-26, which changed no behaviour it did not have to; turning the
    # check on is its own decision.
    app = FastAPI(title="Price Tracker", lifespan=lifespan, strict_content_type=False)

    # Old bookmark compatibility: the UI lived under /admin until 2026-07-13
    # (holdover from the source platform where OpenWebUI owned "/").
    @app.get("/admin", include_in_schema=False)
    @app.get("/admin/", include_in_schema=False)
    async def legacy_admin_redirect():
        return RedirectResponse(url="/", status_code=308)

    @app.get("/health")
    async def health():
        db_ok = True
        try:
            async with asyncio.timeout(3):
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
        except Exception:
            db_ok = False

        scheduler = getattr(app.state, "scheduler", None)
        sched_status = scheduler.get_status() if scheduler else {}
        scheduler_running = bool(sched_status.get("running"))

        return JSONResponse(
            {
                "status": "ok" if db_ok else "degraded",
                "db": db_ok,
                "scheduler_running": scheduler_running,
                # Off by configuration, or on standby behind another instance: both are
                # healthy, and neither may read as a dead scheduler.
                "scheduler_enabled": sched_status.get("enabled"),
                "scheduler_role": sched_status.get("role"),
            },
            # 503 makes the container healthcheck surface a dead DB in Dokploy
            status_code=200 if db_ok else 503,
        )

    # The operational snapshot for the home platform (domain/metrics.py). Off the gated
    # router like /health, because its reader is Layer 0 running `kubectl exec` into this
    # pod and fetching localhost — it has no identity to present. From outside the cluster
    # the whole host is behind Cloudflare Access; only /mcp/ is exempt there. It carries
    # counts per store and nothing about any product.
    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics(session: AsyncSession = Depends(get_db)):
        try:
            async with asyncio.timeout(10):
                stores = await metrics.snapshot(session, datetime.now(UTC).replace(tzinfo=None))
        except Exception as e:
            # Unknown, never zeros: a page of zero broken links read from a dead database
            # is the confident wrong answer the brief must not repeat.
            logger.warning("GET /metrics could not read the database: %s", e)
            return PlainTextResponse("# database unreadable\n", status_code=503)
        return PlainTextResponse(
            metrics.render(stores), media_type="text/plain; version=0.0.4; charset=utf-8"
        )

    app.include_router(admin_router)

    # Vendored JS (Chart.js) — self-hosted so the portal has no CDN
    # dependency; public library files, so no auth on this mount.
    app.mount(
        "/static",
        StaticFiles(directory=Path(__file__).parent / "static"),
        name="static",
    )

    # MCP server mounted at /mcp — the ingress bypasses the Entra gate for
    # exactly this path; bearer-only, fail-closed auth (D-29)
    app.mount("/mcp", mcp_app)

    return app


app = create_app()
