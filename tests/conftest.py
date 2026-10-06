import os

# Point the app at the test database before anything imports app.config.
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/leadrecovery_test",
)
os.environ["LLM_PROVIDER"] = "mock"
os.environ["DEMO_TENANTS"] = ""
os.environ["RUN_EMBEDDED_WORKER"] = "false"
os.environ["QUEUE_BACKOFF_BASE_SECONDS"] = "0"
os.environ["QUEUE_BACKOFF_CAP_SECONDS"] = "0"

import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.auth import seed_tenants  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.llm import MockProvider, get_provider  # noqa: E402
from app.main import app  # noqa: E402
from app.messaging import MockWhatsApp, get_messenger  # noqa: E402

KEY_A = "test-key-tenant-a-0001"
KEY_B = "test-key-tenant-b-0002"
TABLES = "outbound_messages, lead_analyses, jobs, webhook_events, opt_outs, leads, tenants"


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield


@pytest.fixture(autouse=True)
def clean_db(migrated_db):
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {TABLES} CASCADE"))
    with SessionLocal() as db:
        seed_tenants(db, f"business_001:{KEY_A},business_002:{KEY_B}")
    yield


@pytest.fixture
def provider():
    return MockProvider()


@pytest.fixture
def messenger():
    return MockWhatsApp()


@pytest.fixture
def client(provider, messenger):
    app.dependency_overrides[get_provider] = lambda: provider
    app.dependency_overrides[get_messenger] = lambda: messenger
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


A = {"X-API-Key": KEY_A}
B = {"X-API-Key": KEY_B}


def payload(*messages, lead_id="lead_1024", status="contacted", source="whatsapp", **extra):
    """Build an analyze request. messages are (role, text) tuples or plain customer strings."""
    conversation = [
        {"role": m[0], "message": m[1]}
        if isinstance(m, tuple)
        else {"role": "customer", "message": m}
        for m in messages
    ]
    body = {
        "lead_id": lead_id,
        "customer": {"name": "Arun Kumar", "phone": "+919876543210"},
        "lead": {
            "source": source,
            "status": status,
            "created_at": "2026-09-20",
            "last_contacted_at": "2026-09-25",
        },
        "conversation": conversation,
    }
    body.update(extra)
    return body


def count(table: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
