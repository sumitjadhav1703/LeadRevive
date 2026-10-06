"""Follow-up generation, the mock messaging provider and the send-time opt-out guard."""

from app.db import SessionLocal, Tenant
from app.llm import LLMUnavailable
from app.repositories import TenantRepo
from tests.conftest import A, count, payload

URL = "/api/v1/leads/lead_1024/follow-up"


def analyze(client, *messages, **kw):
    r = client.post("/api/v1/leads/analyze", json=payload(*messages, **kw), headers=A)
    assert r.status_code == 200, r.text


def test_draft_does_not_send(client, messenger):
    analyze(client, "What is the pricing for 50 users?")
    r = client.post(URL, json={"tone": "professional"}, headers=A)
    assert r.status_code == 200
    body = r.json()
    assert body["sent"] is False and body["channel"] == "whatsapp"
    assert body["message"].startswith("Hi Arun")
    assert len(messenger.sent) == 0 and count("outbound_messages") == 0


def test_send_uses_mock_provider_and_persists(client, messenger):
    analyze(client, "What is the pricing for 50 users?")
    body = client.post(URL, json={"send": True}, headers=A).json()
    assert body["sent"] is True and body["provider_msg_id"].startswith("mock_")
    assert len(messenger.sent) == 1 and messenger.sent[0].destination == "+919876543210"
    assert count("outbound_messages") == 1


def test_follow_up_requires_analysis(client, provider):
    assert client.post(URL, json={}, headers=A).status_code == 404  # unknown lead
    provider.script = [LLMUnavailable("down")] * 5  # lead is stored, analysis fails
    r = client.post("/api/v1/leads/analyze", json=payload("pricing?"), headers=A)
    assert r.status_code == 503 and count("leads") == 1
    r = client.post(URL, json={}, headers=A)
    assert r.status_code == 409 and r.json()["error"]["code"] == "analysis_required"


def test_follow_up_without_body_defaults_to_draft(client):
    analyze(client, "What is the pricing?")
    r = client.post(URL, headers=A)
    assert r.status_code == 200 and r.json()["sent"] is False


def test_closed_lead_gets_no_follow_up(client):
    analyze(client, "What is the pricing?", status="won")
    r = client.post(URL, json={}, headers=A)
    assert r.status_code == 409 and r.json()["error"]["code"] == "follow_up_not_applicable"


def test_opt_out_after_analysis_blocks_follow_up(client, messenger):
    analyze(client, "What is the pricing?")
    analyze(client, "STOP", lead_id="another_lead")  # same phone opts out later
    r = client.post(URL, json={"send": True}, headers=A)
    assert r.status_code == 409 and r.json()["error"]["code"] == "lead_opted_out"
    assert len(messenger.sent) == 0


def test_send_time_guard_catches_opt_out_during_generation(client, provider, messenger):
    analyze(client, "What is the pricing?")

    original = provider.generate

    def opt_out_while_generating(**kw):
        # Customer opts out while the LLM is drafting the message.
        with SessionLocal() as db:
            tenant = db.query(Tenant).filter_by(name="business_001").one()
            TenantRepo(db, tenant.id).record_opt_out("+919876543210", "STOP")
            db.commit()
        return original(**kw)

    provider.generate = opt_out_while_generating
    r = client.post(URL, json={"send": True}, headers=A)
    assert r.status_code == 409 and r.json()["error"]["code"] == "lead_opted_out"
    assert len(messenger.sent) == 0 and count("outbound_messages") == 0


def test_invalid_follow_up_output_returns_502(client, provider):
    analyze(client, "What is the pricing?")
    provider.script = ['{"message": "Hi {name}, 50% off!"}', '{"message": ""}']
    r = client.post(URL, json={}, headers=A)
    assert r.status_code == 502


def test_stop_webhook_blocks_send_before_worker_runs(client, messenger):
    analyze(client, "What is the pricing?")
    body = {"event_id": "evt_stop", "data": payload("STOP")}
    assert client.post("/api/v1/webhooks/leads", json=body, headers=A).status_code == 202
    r = client.post(URL, json={"send": True}, headers=A)  # worker has not run yet
    assert r.status_code == 409 and r.json()["error"]["code"] == "lead_opted_out"
    assert len(messenger.sent) == 0


def test_opt_out_during_analysis_llm_call_wins(client, provider):
    original = provider.generate

    def opt_out_while_analyzing(**kw):
        with SessionLocal() as db:
            tenant = db.query(Tenant).filter_by(name="business_001").one()
            TenantRepo(db, tenant.id).record_opt_out("+919876543210", "STOP")
            db.commit()
        return original(**kw)

    provider.generate = opt_out_while_analyzing
    r = client.post("/api/v1/leads/analyze", json=payload("What is the pricing?"), headers=A)
    assert r.json()["do_not_contact"] is True and r.json()["follow_up_message"] is None
