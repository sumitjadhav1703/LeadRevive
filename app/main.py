import json
import logging
import re
import threading
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from sqlalchemy import text

from app.auth import seed_tenants
from app.config import get_settings
from app.db import SessionLocal
from app.errors import AppError, install_error_handlers
from app.routes import router

_LOG_FIELDS = ("request_id", "tenant_id", "lead_id", "job_id", "latency_ms", "event_key")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {"level": record.levelname, "logger": record.name, "msg": record.getMessage()}
        entry.update({k: getattr(record, k) for k in _LOG_FIELDS if hasattr(record, k)})
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=get_settings().log_level, handlers=[handler], force=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    settings = get_settings()
    if settings.demo_tenants:
        with SessionLocal() as db:
            seed_tenants(db, settings.demo_tenants)
    stop = threading.Event()
    if settings.run_embedded_worker:
        from app.worker import run_forever

        threading.Thread(target=run_forever, args=(stop,), daemon=True, name="worker").start()
    yield
    stop.set()


app = FastAPI(
    title="Zizzet AI Lead Recovery Engine",
    version="1.0.0",
    description=(
        "Multi-tenant lead analysis API. Authenticate with the `X-API-Key` header "
        "(click **Authorize**). The API key decides the tenant."
    ),
    lifespan=lifespan,
)
install_error_handlers(app)
app.include_router(router)

_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


@app.middleware("http")
async def request_id(request: Request, call_next):
    incoming = request.headers.get("X-Request-ID", "")
    request.state.request_id = (
        incoming if _REQUEST_ID.match(incoming) else f"req_{uuid.uuid4().hex}"
    )
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


@app.get("/healthz", tags=["ops"], summary="Liveness")
def healthz():
    return {"status": "ok"}


@app.get("/readyz", tags=["ops"], summary="Readiness (database reachable)")
def readyz():
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
    except Exception as e:
        raise AppError(503, "not_ready", "Database is not reachable.", retry_after=5) from e
    return {"status": "ready"}
