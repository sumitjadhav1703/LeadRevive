"""Business services shared by the HTTP routes and the worker."""

import hashlib
import json
import logging
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.orm import Session

from app import rules
from app.config import get_settings
from app.db import Job, LeadAnalysis, Tenant
from app.errors import AppError
from app.llm import LLMProvider, load_prompt, run_structured
from app.messaging import MessagingProvider
from app.repositories import TenantRepo
from app.schemas import (
    AnalysisResponse,
    AnalyzeRequest,
    FollowUpRequest,
    FollowUpResponse,
    LLMAnalysis,
    LLMFollowUp,
    WebhookRequest,
)

log = logging.getLogger("app.services")


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_tenant_matches(req: AnalyzeRequest, tenant: Tenant) -> None:
    """The body tenant_id is informational only; a mismatch is rejected, never trusted."""
    if req.tenant_id is not None and req.tenant_id != tenant.name:
        raise AppError(403, "tenant_mismatch", "tenant_id does not match the API key's tenant.")


def _escape(text: str) -> str:
    # Prevent conversation text from closing our delimiter tags; JSON still decodes it.
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


def build_analysis_prompt(req: AnalyzeRequest, inactive: int | None) -> str:
    # The phone number is deliberately not sent to the LLM; first name is enough.
    header = {
        "customer_first_name": req.customer.name.split()[0],
        "lead": {"source": req.lead.source, "status": req.lead.status},
        "derived": {
            "days_since_last_contact": inactive,
            "last_speaker": rules.last_speaker(req),
        },
    }
    conversation = json.dumps([m.model_dump() for m in req.conversation], ensure_ascii=False)
    return (
        f"<lead_metadata>{_escape(json.dumps(header, ensure_ascii=False))}</lead_metadata>\n"
        f"<conversation>{_escape(conversation)}</conversation>"
    )


def _complete_job(db: Session, job_id: str | None) -> None:
    if job_id:
        db.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(status="succeeded", locked_at=None, last_error=None)
        )


def analyze_lead(
    db: Session,
    tenant_id: str,
    req: AnalyzeRequest,
    provider: LLMProvider,
    *,
    job_id: str | None = None,
    use_cache: bool = True,
    retries: int | None = None,
) -> tuple[LeadAnalysis, bool]:
    """Shared pipeline for the sync endpoint and the worker. Returns (analysis, cached).

    Order matters: opt-out is decided before cache or LLM, and no DB transaction is
    held open while the LLM is called.
    """
    settings = get_settings()
    repo = TenantRepo(db, tenant_id)
    lead = repo.upsert_lead(req)
    inactive = rules.days_inactive(req.lead.last_contacted_at, utcnow())

    # 1. deterministic opt-out (customer messages + stored opt-out for this phone)
    opt_out_message = rules.detect_opt_out(req)
    if opt_out_message:
        repo.record_opt_out(req.customer.phone, opt_out_message)
    if opt_out_message or repo.is_opted_out(req.customer.phone):
        row = repo.add_analysis(
            lead_id=lead.id,
            job_id=job_id,
            **rules.OPT_OUT_RESULT,
            days_inactive=inactive,
            input_hash=rules.input_hash(req, "opt_out"),
            prompt_version="rules",
            model="deterministic-opt-out",
        )
        _complete_job(db, job_id)
        db.commit()
        log.info("lead opted out; LLM skipped", extra={"lead_id": req.lead_id, "job_id": job_id})
        return row, False

    # 2. duplicate-analysis prevention
    ihash = rules.input_hash(req, settings.prompt_version, provider.model, inactive)
    # Reuse only the *latest* analysis, so GET /analysis always reflects the newest input.
    latest = repo.latest_analysis(lead.id)
    if use_cache and latest is not None and latest.input_hash == ihash:
        db.commit()
        return latest, True
    db.commit()  # release locks before the slow LLM call

    # 3. LLM judgment (validated + one repair), then deterministic rules
    llm, result = run_structured(
        provider,
        load_prompt(settings.prompt_version),
        build_analysis_prompt(req, inactive),
        LLMAnalysis,
        retries=settings.llm_sync_max_retries if retries is None else retries,
    )
    final = rules.apply_rules(llm, req, inactive)
    # 6. a validated model opt-out flag is persisted too (it can only make things safer)
    if final["do_not_contact"]:
        repo.record_opt_out(req.customer.phone, "llm_flag")
    # Re-check under the phone lock: a STOP may have been recorded while the LLM ran.
    repo.lock_phone(req.customer.phone)
    if repo.is_opted_out(req.customer.phone):
        final = {**rules.OPT_OUT_RESULT}
    row = repo.add_analysis(
        lead_id=lead.id,
        job_id=job_id,
        **final,
        days_inactive=inactive,
        input_hash=ihash,
        prompt_version=settings.prompt_version,
        model=result.model,
        raw_output=result.text,
        latency_ms=result.latency_ms,
    )
    _complete_job(db, job_id)
    db.commit()
    log.info(
        "lead analyzed",
        extra={"lead_id": req.lead_id, "job_id": job_id, "latency_ms": result.latency_ms},
    )
    return row, False


def to_response(row: LeadAnalysis, external_id: str, cached: bool = False) -> AnalysisResponse:
    return AnalysisResponse(
        id=row.id,
        lead_id=external_id,
        lead_score=row.lead_score,
        priority=row.priority,
        intent=row.intent,
        stage=row.stage,
        summary=row.summary,
        next_best_action=row.next_best_action,
        follow_up_channel=row.follow_up_channel,
        follow_up_message=row.follow_up_message,
        do_not_contact=row.do_not_contact,
        action_type=row.action_type,
        days_inactive=row.days_inactive,
        cached=cached,
        model=row.model,
        prompt_version=row.prompt_version,
        created_at=row.created_at,
    )


def get_latest_analysis(db: Session, tenant_id: str, external_id: str) -> AnalysisResponse:
    repo = TenantRepo(db, tenant_id)
    lead = repo.get_lead(external_id)
    if lead is None:  # also the answer for another tenant's lead: no existence leak
        raise AppError(404, "lead_not_found", "Lead not found.")
    row = repo.latest_analysis(lead.id)
    if row is None:
        raise AppError(404, "analysis_not_found", "No analysis exists for this lead yet.")
    return to_response(row, external_id)


def _opted_out_error() -> AppError:
    return AppError(409, "lead_opted_out", "Lead has opted out; no follow-up was generated.")


def generate_follow_up(
    db: Session,
    tenant_id: str,
    external_id: str,
    body: FollowUpRequest,
    provider: LLMProvider,
    messenger: MessagingProvider,
) -> FollowUpResponse:
    repo = TenantRepo(db, tenant_id)
    lead = repo.get_lead(external_id)
    if lead is None:
        raise AppError(404, "lead_not_found", "Lead not found.")
    analysis = repo.latest_analysis(lead.id)
    if analysis is None:
        raise AppError(409, "analysis_required", "Analyze the lead before requesting a follow-up.")
    # Live opt-out check: the stored opt-out list wins over any older analysis.
    if analysis.do_not_contact or repo.is_opted_out(lead.phone):
        raise _opted_out_error()
    if analysis.follow_up_channel == "none" or analysis.action_type == "none":
        raise AppError(
            409, "follow_up_not_applicable", f"No follow-up for a lead in status {lead.status}."
        )
    db.commit()  # no transaction held during the LLM call

    customer_msgs = [m["message"] for m in lead.conversation if m["role"] == "customer"][-3:]
    context = {
        "customer_first_name": lead.name.split()[0],
        "tone": body.tone,
        "channel": analysis.follow_up_channel,
        "summary": analysis.summary,
        "next_best_action": analysis.next_best_action,
        "recent_customer_messages": customer_msgs,
    }
    user_prompt = f"<context>{_escape(json.dumps(context, ensure_ascii=False))}</context>"
    draft, _ = run_structured(
        provider,
        load_prompt("follow_up_v1"),
        user_prompt,
        LLMFollowUp,
        retries=get_settings().llm_sync_max_retries,
    )
    response = FollowUpResponse(
        lead_id=external_id, channel=analysis.follow_up_channel, message=draft.message, sent=False
    )
    if not body.send:
        return response

    # Send-time guard: lock the lead row and the per-phone opt-out lock, then re-check
    # against the *current* state, not the state read before the LLM call.
    lead = repo.lock_lead(lead.id)
    repo.lock_phone(lead.phone)
    latest = repo.latest_analysis(lead.id)
    if repo.is_opted_out(lead.phone) or (latest is not None and latest.do_not_contact):
        db.rollback()
        raise _opted_out_error()
    if lead.status in ("won", "lost") or latest is None or latest.id != analysis.id:
        db.rollback()
        raise AppError(
            409, "lead_changed", "The lead changed while drafting; request the follow-up again."
        )
    provider_msg_id = messenger.send(
        channel=analysis.follow_up_channel, destination=lead.phone, body=draft.message
    )
    out = repo.add_outbound(
        lead_id=lead.id,
        channel=analysis.follow_up_channel,
        body=draft.message,
        status="sent",
        provider_msg_id=provider_msg_id,
    )
    db.commit()
    return response.model_copy(
        update={"sent": True, "outbound_message_id": out.id, "provider_msg_id": provider_msg_id}
    )


def webhook_event_key(tenant: Tenant, body: WebhookRequest, idempotency_key: str | None) -> str:
    """event_id > Idempotency-Key header > SHA-256 of the canonical payload (+ tenant)."""
    if body.event_id:
        return body.event_id
    if idempotency_key:
        return idempotency_key
    canonical = json.dumps(
        {"tenant": tenant.id, "payload": body.model_dump(mode="json")},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def accept_webhook(
    db: Session, tenant: Tenant, body: WebhookRequest, idempotency_key: str | None
) -> tuple[Job, bool]:
    """Insert the event and its job in ONE transaction. The unique constraint decides
    duplicates, so concurrent deliveries of the same event still create exactly one job."""
    ensure_tenant_matches(body.data, tenant)
    repo = TenantRepo(db, tenant.id)
    key = webhook_event_key(tenant, body, idempotency_key)
    event_id = repo.insert_event_once(key, body.event_type, body.model_dump(mode="json"))
    if event_id is None:
        db.rollback()
        job = repo.job_for_event_key(key)
        if job is None:  # cannot happen: event and job are committed together
            raise AppError(409, "conflict", "Event exists without a job.")
        return job, True
    job = repo.add_job(event_id, get_settings().queue_max_attempts)
    # Record a STOP immediately, in the same transaction, so a send cannot slip through
    # while the job waits in the queue.
    if opt_out_message := rules.detect_opt_out(body.data):
        repo.record_opt_out(body.data.customer.phone, opt_out_message)
    db.commit()
    log.info("webhook accepted", extra={"job_id": job.id, "event_key": key[:80]})
    return job, False
