"""API contracts and the internal LLM output contract."""

import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_MESSAGES = 100
MAX_MESSAGE_CHARS = 2000
MAX_FOLLOW_UP_CHARS = 700

LeadStatus = Literal["new", "contacted", "qualified", "won", "lost"]
Intent = Literal["purchase", "information", "support", "complaint", "opt_out", "other"]
Stage = Literal[
    "new_inquiry",
    "info_seeking",
    "pricing_interest",
    "demo_requested",
    "negotiation",
    "stalled",
    "closed",
    "opted_out",
]
ActionType = Literal[
    "send_pricing",
    "schedule_demo",
    "schedule_call",
    "send_info",
    "re_engage",
    "nurture",
    "none",
]
Channel = Literal["whatsapp", "sms", "none"]


# ---------- requests ----------


def _no_nul(v: str) -> str:
    if "\x00" in v:
        raise ValueError("NUL characters are not allowed")
    return v


class Customer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    phone: str = Field(pattern=r"^\+[1-9]\d{7,14}$", description="E.164, e.g. +919876543210")

    _check_name = field_validator("name")(_no_nul)


class LeadInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(min_length=1, max_length=50)
    status: LeadStatus
    created_at: datetime | None = None
    last_contacted_at: datetime | None = None

    _check_source = field_validator("source")(_no_nul)

    @field_validator("created_at", "last_contacted_at")
    @classmethod
    def assume_utc(cls, v: datetime | None) -> datetime | None:
        # Date-only / naive timestamps (as in the sample payload) are treated as UTC.
        if v is not None and v.tzinfo is None:
            return v.replace(tzinfo=UTC)
        return v

    @model_validator(mode="after")
    def contacted_after_created(self):
        if self.created_at and self.last_contacted_at and self.last_contacted_at < self.created_at:
            raise ValueError("last_contacted_at must not be earlier than created_at")
        return self


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["customer", "agent", "system"]
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)

    _check_message = field_validator("message")(_no_nul)


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "tenant_id": "business_001",
                "lead_id": "lead_1024",
                "customer": {"name": "Arun Kumar", "phone": "+919876543210"},
                "lead": {
                    "source": "whatsapp",
                    "status": "contacted",
                    "created_at": "2026-09-20",
                    "last_contacted_at": "2026-09-25",
                },
                "conversation": [
                    {"role": "customer", "message": "I am interested in your CRM."},
                    {"role": "agent", "message": "How many users do you need?"},
                    {"role": "customer", "message": "Around 25 users. What is the pricing?"},
                ],
            }
        },
    )
    tenant_id: str | None = Field(
        default=None,
        description="Optional. Tenant is taken from X-API-Key; if sent, it must match.",
    )
    lead_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.:-]+$")
    customer: Customer
    lead: LeadInfo
    conversation: list[Message] = Field(min_length=1, max_length=MAX_MESSAGES)


class FollowUpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tone: Literal["friendly", "professional"] = "friendly"
    send: bool = Field(default=False, description="true = deliver via the mock messaging provider")


class WebhookRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=150,
        description="Sender's unique event id. Falls back to Idempotency-Key header, "
        "then to a SHA-256 of the payload.",
    )
    event_type: Literal["lead.updated"] = "lead.updated"
    data: AnalyzeRequest


# ---------- LLM contract (untrusted until validated) ----------

_PLACEHOLDER = re.compile(r"\{[^}]*\}|\[[^\]]*\]|<[^>]*>")
_CONTACT = re.compile(r"https?://|www\.|\S+@\S+\.\w+|\+?\d[\d\s-]{7,}\d", re.IGNORECASE)
_MONEY = re.compile(r"[$€£₹]|\b(rs\.?|inr|usd|eur)\s*\d|\d+\s*%", re.IGNORECASE)


def check_follow_up_text(text: str | None) -> str | None:
    """Deterministic guardrails for customer-facing text produced by the model."""
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    if _PLACEHOLDER.search(text):
        raise ValueError("follow-up message contains a template placeholder")
    if _CONTACT.search(text):
        raise ValueError("follow-up message must not contain links, emails or phone numbers")
    if _MONEY.search(text):
        raise ValueError("follow-up message must not quote prices or discounts")
    return text


class LLMAnalysis(BaseModel):
    model_config = ConfigDict(extra="ignore")
    lead_score: int = Field(ge=0, le=100)
    intent: Intent
    stage: Stage
    action_type: ActionType
    summary: str = Field(min_length=1, max_length=400)
    next_best_action: str = Field(min_length=1, max_length=200)
    follow_up_message: str | None = Field(default=None, max_length=MAX_FOLLOW_UP_CHARS)
    do_not_contact: bool = False

    @field_validator("follow_up_message")
    @classmethod
    def guard(cls, v: str | None) -> str | None:
        return check_follow_up_text(v)

    @model_validator(mode="after")
    def optout_consistency(self):
        if self.do_not_contact and self.follow_up_message:
            raise ValueError("do_not_contact=true must not include a follow_up_message")
        return self


class LLMFollowUp(BaseModel):
    model_config = ConfigDict(extra="ignore")
    message: str = Field(min_length=1, max_length=MAX_FOLLOW_UP_CHARS)

    @field_validator("message")
    @classmethod
    def guard(cls, v: str) -> str:
        checked = check_follow_up_text(v)
        if not checked:
            raise ValueError("message must not be empty")
        return checked


# ---------- responses ----------


class AnalysisResponse(BaseModel):
    id: str
    lead_id: str
    lead_score: int
    priority: Literal["high", "medium", "low"]
    intent: Intent
    stage: Stage
    summary: str
    next_best_action: str
    follow_up_channel: Channel
    follow_up_message: str | None
    do_not_contact: bool
    action_type: ActionType
    days_inactive: int | None
    cached: bool = False
    model: str
    prompt_version: str
    created_at: datetime


class FollowUpResponse(BaseModel):
    lead_id: str
    channel: Channel
    message: str
    sent: bool
    outbound_message_id: str | None = None
    provider_msg_id: str | None = None


class WebhookAccepted(BaseModel):
    job_id: str
    duplicate: bool
    status: str


class JobResponse(BaseModel):
    id: str
    status: Literal["queued", "running", "succeeded", "failed"]
    attempts: int
    max_attempts: int
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class ErrorBody(BaseModel):
    code: str
    message: str
    details: object | None = None
    request_id: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody
