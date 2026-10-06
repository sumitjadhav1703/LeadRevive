"""HTTP routes. Thin: authenticate, validate, delegate to services, map errors."""

from fastapi import APIRouter, Depends, Header, Path
from sqlalchemy.orm import Session

from app import services
from app.auth import get_db, get_tenant
from app.db import Tenant
from app.errors import AppError
from app.llm import LLMBadOutput, LLMProvider, LLMUnavailable, get_provider
from app.messaging import MessagingProvider, get_messenger
from app.repositories import TenantRepo
from app.schemas import (
    AnalysisResponse,
    AnalyzeRequest,
    ErrorResponse,
    FollowUpRequest,
    FollowUpResponse,
    JobResponse,
    WebhookAccepted,
    WebhookRequest,
)

ERRORS = {code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 422, 502, 503)}
LeadId = Path(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.:-]+$")

router = APIRouter(prefix="/api/v1", responses={401: ERRORS[401], 422: ERRORS[422]})


def _llm_errors(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LLMUnavailable as e:
        if not e.retryable:
            raise AppError(
                502, "llm_provider_error", "The AI provider rejected the request."
            ) from e
        raise AppError(
            503, "llm_unavailable", "The AI provider is unavailable. Retry later.", retry_after=10
        ) from e
    except LLMBadOutput as e:
        raise AppError(
            502, "llm_invalid_output", "The AI provider returned an invalid response."
        ) from e


@router.post(
    "/leads/analyze",
    response_model=AnalysisResponse,
    tags=["leads"],
    summary="Analyze a lead and its conversation",
    responses={k: ERRORS[k] for k in (403, 502, 503)},
)
def analyze(
    req: AnalyzeRequest,
    tenant: Tenant = Depends(get_tenant),
    db: Session = Depends(get_db),
    provider: LLMProvider = Depends(get_provider),
):
    services.ensure_tenant_matches(req, tenant)
    row, cached = _llm_errors(services.analyze_lead, db, tenant.id, req, provider)
    return services.to_response(row, req.lead_id, cached)


@router.get(
    "/leads/{lead_id}/analysis",
    response_model=AnalysisResponse,
    tags=["leads"],
    summary="Latest analysis for a lead",
    responses={404: ERRORS[404]},
)
def latest_analysis(
    lead_id: str = LeadId, tenant: Tenant = Depends(get_tenant), db: Session = Depends(get_db)
):
    return services.get_latest_analysis(db, tenant.id, lead_id)


@router.post(
    "/leads/{lead_id}/follow-up",
    response_model=FollowUpResponse,
    tags=["leads"],
    summary="Generate (and optionally send) a follow-up message",
    responses={k: ERRORS[k] for k in (404, 409, 502, 503)},
)
def follow_up(
    body: FollowUpRequest | None = None,
    lead_id: str = LeadId,
    tenant: Tenant = Depends(get_tenant),
    db: Session = Depends(get_db),
    provider: LLMProvider = Depends(get_provider),
    messenger: MessagingProvider = Depends(get_messenger),
):
    return _llm_errors(
        services.generate_follow_up,
        db,
        tenant.id,
        lead_id,
        body or FollowUpRequest(),
        provider,
        messenger,
    )


@router.post(
    "/webhooks/leads",
    response_model=WebhookAccepted,
    status_code=202,
    tags=["webhooks"],
    summary="Receive a lead event; analysis runs in the background worker",
    responses={403: ERRORS[403]},
)
def lead_webhook(
    body: WebhookRequest,
    idempotency_key: str | None = Header(default=None, max_length=150),
    tenant: Tenant = Depends(get_tenant),
    db: Session = Depends(get_db),
):
    job, duplicate = services.accept_webhook(db, tenant, body, idempotency_key)
    return WebhookAccepted(job_id=job.id, duplicate=duplicate, status=job.status)


@router.get(
    "/jobs/{job_id}",
    response_model=JobResponse,
    tags=["webhooks"],
    summary="Status of a webhook processing job",
    responses={404: ERRORS[404]},
)
def get_job(
    job_id: str = Path(max_length=36),
    tenant: Tenant = Depends(get_tenant),
    db: Session = Depends(get_db),
):
    job = TenantRepo(db, tenant.id).get_job(job_id)
    if job is None:
        raise AppError(404, "job_not_found", "Job not found.")
    return JobResponse.model_validate(job, from_attributes=True)
