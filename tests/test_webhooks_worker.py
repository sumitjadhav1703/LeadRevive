"""Case E (idempotent webhooks), concurrency, and worker retry behavior."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import update

from app import worker
from app.db import Job, SessionLocal
from app.llm import LLMUnavailable, MockProvider
from app.main import app
from app.services import utcnow
from tests.conftest import KEY_A, A, B, count, payload

URL = "/api/v1/webhooks/leads"


def event(event_id="evt_001", **kw):
    body = {
        "event_type": "lead.updated",
        "data": payload("What is the pricing for 50 users?", **kw),
    }
    if event_id:
        body["event_id"] = event_id
    return body


def job_status(client, job_id, headers=A):
    return client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()


def test_case_e_duplicate_webhook_creates_one_job_and_one_result(client):
    first = client.post(URL, json=event(), headers=A)
    second = client.post(URL, json=event(), headers=A)
    assert first.status_code == second.status_code == 202
    assert first.json()["duplicate"] is False and second.json()["duplicate"] is True
    assert first.json()["job_id"] == second.json()["job_id"]

    provider = MockProvider()
    assert worker.run_once(provider) is True
    assert worker.run_once(provider) is False  # nothing left to process
    assert (count("webhook_events"), count("jobs"), count("lead_analyses")) == (1, 1, 1)
    assert provider.call_count == 1
    assert job_status(client, first.json()["job_id"])["status"] == "succeeded"

    third = client.post(URL, json=event(), headers=A).json()
    assert third["duplicate"] is True and third["status"] == "succeeded"
    analysis = client.get("/api/v1/leads/lead_1024/analysis", headers=A).json()
    assert analysis["priority"] == "high"


def test_dedupe_without_event_id_uses_payload_hash(client):
    a = client.post(URL, json=event(event_id=None), headers=A).json()
    b = client.post(URL, json=event(event_id=None), headers=A).json()
    c = client.post(URL, json=event(event_id=None, lead_id="other"), headers=A).json()
    assert a["job_id"] == b["job_id"] and b["duplicate"] is True
    assert c["job_id"] != a["job_id"] and count("jobs") == 2


def test_dedupe_with_idempotency_key_header(client):
    h = {**A, "Idempotency-Key": "idem-123"}
    a = client.post(URL, json=event(event_id=None), headers=h).json()
    b = client.post(URL, json=event(event_id=None, lead_id="changed"), headers=h).json()
    assert a["job_id"] == b["job_id"] and b["duplicate"] is True


def test_same_event_id_in_different_tenants_is_not_a_duplicate(client):
    a = client.post(URL, json=event(), headers=A).json()
    b = client.post(URL, json=event(), headers=B).json()
    assert a["duplicate"] is b["duplicate"] is False and count("jobs") == 2
    # job ids are tenant-scoped too
    assert client.get(f"/api/v1/jobs/{a['job_id']}", headers=B).status_code == 404


def test_ten_parallel_identical_webhooks_create_exactly_one_job():
    def send(_):
        with TestClient(app) as c:
            return c.post(URL, json=event("evt_race"), headers={"X-API-Key": KEY_A}).json()

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(send, range(10)))

    assert len({r["job_id"] for r in results}) == 1
    assert sum(not r["duplicate"] for r in results) == 1
    assert (count("webhook_events"), count("jobs")) == (1, 1)

    with ThreadPoolExecutor(max_workers=4) as pool:  # competing workers
        list(pool.map(lambda _: worker.run_once(MockProvider()), range(4)))
    assert count("lead_analyses") == 1


def test_webhook_tenant_mismatch_and_validation(client):
    r = client.post(URL, json=event(tenant_id="business_002"), headers=A)
    assert r.status_code == 403 and count("jobs") == 0
    r = client.post(URL, json={"event_type": "lead.deleted", "data": {}}, headers=A)
    assert r.status_code == 422
    assert client.post(URL, json=event()).status_code == 401


def test_stop_webhook_is_processed_without_llm(client):
    body = {"event_id": "evt_stop", "data": payload("STOP. Don't message me again.")}
    job_id = client.post(URL, json=body, headers=A).json()["job_id"]
    provider = MockProvider()
    worker.run_once(provider)
    assert provider.call_count == 0
    assert job_status(client, job_id)["status"] == "succeeded"
    assert client.get("/api/v1/leads/lead_1024/analysis", headers=A).json()["do_not_contact"]


def _make_due(job_id):
    with SessionLocal() as db:
        db.execute(update(Job).where(Job.id == job_id).values(run_at=utcnow()))
        db.commit()


def test_transient_failure_is_retried_then_succeeds(client):
    job_id = client.post(URL, json=event(), headers=A).json()["job_id"]
    worker.run_once(MockProvider(script=[LLMUnavailable("429")]))
    status = job_status(client, job_id)
    assert status["status"] == "queued" and status["attempts"] == 1 and status["last_error"]

    _make_due(job_id)
    worker.run_once(MockProvider())
    status = job_status(client, job_id)
    assert status["status"] == "succeeded" and status["attempts"] == 2
    assert count("lead_analyses") == 1


def test_retries_are_bounded(client):
    job_id = client.post(URL, json=event(), headers=A).json()["job_id"]
    for _ in range(10):
        _make_due(job_id)
        worker.run_once(MockProvider(script=[LLMUnavailable("timeout")]))
    status = job_status(client, job_id)
    assert status["status"] == "failed" and status["attempts"] == status["max_attempts"] == 5
    assert count("lead_analyses") == 0


def test_malformed_output_fails_job_without_endless_retry(client):
    job_id = client.post(URL, json=event(), headers=A).json()["job_id"]
    provider = MockProvider(script=["nonsense", "more nonsense"])
    worker.run_once(provider)
    status = job_status(client, job_id)
    assert provider.call_count == 2  # original + exactly one repair
    assert status["status"] == "failed" and status["attempts"] == 1


def test_stuck_running_job_is_reclaimed(client):
    job_id = client.post(URL, json=event(), headers=A).json()["job_id"]
    assert worker.claim_job().id == job_id  # simulate a worker that crashed mid-job
    assert worker.claim_job() is None  # still within visibility timeout
    with SessionLocal() as db:
        db.execute(
            update(Job).where(Job.id == job_id).values(locked_at=utcnow() - timedelta(hours=1))
        )
        db.commit()
    assert worker.run_once(MockProvider()) is True
    status = job_status(client, job_id)
    assert status["status"] == "succeeded" and status["attempts"] == 2


def test_concurrent_duplicate_blocks_on_unique_index_then_returns_existing_job(client):
    """Deterministic race: an uncommitted insert of the same event holds the unique index;
    the HTTP request must wait for it and then report a duplicate (never a second job)."""
    import threading

    from sqlalchemy import select

    from app.db import Tenant
    from app.repositories import TenantRepo

    holder = SessionLocal()
    tenant_id = holder.scalar(select(Tenant.id).where(Tenant.name == "business_001"))
    repo = TenantRepo(holder, tenant_id)
    event_id = repo.insert_event_once("evt_held", "lead.updated", event("evt_held"))
    held_job = repo.add_job(event_id, 5)
    holder.flush()  # uncommitted: other transactions block on the unique index

    result = {}
    t = threading.Thread(
        target=lambda: result.update(client.post(URL, json=event("evt_held"), headers=A).json())
    )
    t.start()
    t.join(timeout=1)
    assert t.is_alive()  # the request is blocked by the in-flight insert
    holder.commit()
    holder.close()
    t.join(timeout=5)
    assert result == {"job_id": held_job.id, "duplicate": True, "status": "queued"}
    assert count("jobs") == 1


def test_reclaimed_job_without_attempts_left_fails(client):
    job_id = client.post(URL, json=event(), headers=A).json()["job_id"]
    with SessionLocal() as db:
        db.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(status="running", attempts=5, locked_at=utcnow() - timedelta(hours=1))
        )
        db.commit()
    assert worker.claim_job() is None
    status = job_status(client, job_id)
    assert status["status"] == "failed" and "visibility timeout" in status["last_error"]


def test_corrupt_payload_fails_without_retry(client):
    from app.db import WebhookEvent

    job_id = client.post(URL, json=event(), headers=A).json()["job_id"]
    with SessionLocal() as db:
        db.execute(update(WebhookEvent).values(payload={"data": {"lead_id": ""}}))
        db.commit()
    provider = MockProvider()
    worker.run_once(provider)
    status = job_status(client, job_id)
    assert status["status"] == "failed" and status["attempts"] == 1
    assert provider.call_count == 0


def test_double_run_of_same_job_stores_one_analysis(client):
    client.post(URL, json=event(), headers=A)
    job = worker.claim_job()
    worker.run_job(job, MockProvider())
    worker.run_job(job, MockProvider())  # e.g. a slow worker finishing after a reclaim
    assert count("lead_analyses") == 1
    assert job_status(client, job.id)["status"] == "succeeded"
