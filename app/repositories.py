"""Tenant-scoped data access.

TenantRepo is constructed with the *authenticated* tenant id and every query it runs
filters on that id, so callers cannot forget the tenant filter.
"""

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db import Job, Lead, LeadAnalysis, OptOut, OutboundMessage, WebhookEvent
from app.schemas import AnalyzeRequest


class TenantRepo:
    def __init__(self, db: Session, tenant_id: str):
        self.db = db
        self.tenant_id = tenant_id

    # ----- leads -----

    def upsert_lead(self, req: AnalyzeRequest) -> Lead:
        values = {
            "name": req.customer.name,
            "phone": req.customer.phone,
            "source": req.lead.source,
            "status": req.lead.status,
            "lead_created_at": req.lead.created_at,
            "last_contacted_at": req.lead.last_contacted_at,
            "conversation": [m.model_dump() for m in req.conversation],
        }
        stmt = (
            insert(Lead)
            .values(tenant_id=self.tenant_id, external_id=req.lead_id, **values)
            .on_conflict_do_update(index_elements=["tenant_id", "external_id"], set_=values)
            .returning(Lead.id)
        )
        lead_id = self.db.execute(stmt).scalar_one()
        return self.db.get(Lead, lead_id, populate_existing=True)

    def get_lead(self, external_id: str) -> Lead | None:
        return self.db.scalar(
            select(Lead).where(Lead.tenant_id == self.tenant_id, Lead.external_id == external_id)
        )

    # ----- analyses -----

    def latest_analysis(self, lead_pk: str) -> LeadAnalysis | None:
        return self.db.scalar(
            select(LeadAnalysis)
            .where(LeadAnalysis.tenant_id == self.tenant_id, LeadAnalysis.lead_id == lead_pk)
            .order_by(LeadAnalysis.created_at.desc(), LeadAnalysis.id.desc())
            .limit(1)
        )

    def add_analysis(self, **fields) -> LeadAnalysis:
        row = LeadAnalysis(tenant_id=self.tenant_id, **fields)
        self.db.add(row)
        return row

    # ----- opt-outs -----

    def is_opted_out(self, phone: str) -> bool:
        return (
            self.db.scalar(
                select(OptOut.id).where(OptOut.tenant_id == self.tenant_id, OptOut.phone == phone)
            )
            is not None
        )

    def lock_phone(self, phone: str) -> None:
        """Transaction-scoped advisory lock per (tenant, phone).

        Taken by every opt-out write and by every re-check that must not race with one,
        so leads sharing a phone number are serialized too. Released at commit/rollback.
        """
        self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"{self.tenant_id}:{phone}"},
        )

    def record_opt_out(self, phone: str, reason: str) -> None:
        self.lock_phone(phone)
        self.db.execute(
            insert(OptOut)
            .values(tenant_id=self.tenant_id, phone=phone, reason=reason[:200])
            .on_conflict_do_nothing(constraint="uq_optout_tenant_phone")
        )

    # ----- webhooks / jobs -----

    def insert_event_once(self, event_key: str, event_type: str, payload: dict) -> str | None:
        """INSERT ... ON CONFLICT DO NOTHING. Returns the new event id, or None if duplicate."""
        return self.db.execute(
            insert(WebhookEvent)
            .values(
                tenant_id=self.tenant_id,
                event_key=event_key,
                event_type=event_type,
                payload=payload,
            )
            .on_conflict_do_nothing(constraint="uq_webhook_tenant_key")
            .returning(WebhookEvent.id)
        ).scalar_one_or_none()

    def job_for_event_key(self, event_key: str) -> Job | None:
        return self.db.scalar(
            select(Job)
            .join(WebhookEvent, WebhookEvent.id == Job.event_id)
            .where(WebhookEvent.tenant_id == self.tenant_id, WebhookEvent.event_key == event_key)
        )

    def add_job(self, event_id: str, max_attempts: int) -> Job:
        job = Job(tenant_id=self.tenant_id, event_id=event_id, max_attempts=max_attempts)
        self.db.add(job)
        return job

    def get_job(self, job_id: str) -> Job | None:
        return self.db.scalar(select(Job).where(Job.tenant_id == self.tenant_id, Job.id == job_id))

    def get_event(self, event_id: str) -> WebhookEvent | None:
        return self.db.scalar(
            select(WebhookEvent).where(
                WebhookEvent.tenant_id == self.tenant_id, WebhookEvent.id == event_id
            )
        )

    # ----- outbound -----

    def add_outbound(self, **fields) -> OutboundMessage:
        row = OutboundMessage(tenant_id=self.tenant_id, **fields)
        self.db.add(row)
        return row

    def lock_lead(self, lead_pk: str) -> Lead | None:
        """Row lock + fresh read of the lead (status/phone may have changed meanwhile)."""
        return self.db.scalar(
            select(Lead)
            .where(Lead.tenant_id == self.tenant_id, Lead.id == lead_pk)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
