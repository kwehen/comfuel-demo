"""FastAPI app factory with health endpoints, error handling and a uvicorn runner."""
import logging
from contextlib import asynccontextmanager

import anyio.to_thread
import uvicorn
from ddtrace.trace import TraceFilter, tracer
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import SERVICE, VERSION, env_int
from .errors import ComFuelError, record_exception
from .logs import log_event, setup_logging

log = logging.getLogger("comfuel.web")
QUIET_PATHS = ("/healthz", "/readyz")


class DropHealthChecks(TraceFilter):
    """Drop traces for probe endpoints so they do not drown real traffic."""

    def process_trace(self, trace):
        for span in trace:
            url = span.get_tag("http.url") or ""
            if span.parent_id is None and url.split("?")[0].endswith(QUIET_PATHS):
                return None
        return trace


def make_app(title: str, ready_check=None, startup=None, shutdown=None) -> FastAPI:
    setup_logging()
    tracer.configure(trace_processors=[DropHealthChecks()])

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Default anyio thread pool is 40; slow scenarios (S1) need more.
        anyio.to_thread.current_default_thread_limiter().total_tokens = env_int("THREAD_POOL_SIZE", 200)
        if startup:
            await startup(app)
        log_event(log, logging.INFO, "service_started", version=VERSION)
        yield
        if shutdown:
            await shutdown(app)

    app = FastAPI(title=title, version=VERSION, lifespan=lifespan)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "service": SERVICE, "version": VERSION}

    @app.get("/readyz")
    def readyz():
        if ready_check is not None:
            try:
                ready_check()
            except Exception as exc:  # noqa: BLE001
                return JSONResponse({"status": "not_ready", "reason": str(exc)}, status_code=503)
        return {"status": "ready", "service": SERVICE, "version": VERSION}

    @app.exception_handler(ComFuelError)
    async def comfuel_error(request: Request, exc: ComFuelError):
        # Mark the service entry span so Error Tracking and the error rate see it.
        record_exception(tracer.current_root_span(), exc)
        return JSONResponse(
            {"error": type(exc).__name__, "message": str(exc)}, status_code=exc.status_code
        )

    return app


def run(app: FastAPI, port: int = None) -> None:
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port or env_int("PORT", 8080),
        log_config=None,
        access_log=False,
    )
