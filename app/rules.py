"""Deterministic business rules. The LLM never decides anything in this file."""

import hashlib
import json
import re
from datetime import datetime

from app.config import get_settings
from app.schemas import AnalyzeRequest, LLMAnalysis

# ---------- opt-out ----------

# A sentence that is exactly one of these (after removing punctuation/"please") is an opt-out.
OPT_OUT_KEYWORDS = {"stop", "stop all", "unsubscribe", "cancel", "end", "quit", "opt out", "optout"}
# Explicit phrases anywhere in a customer message.
OPT_OUT_PHRASES = re.compile(
    r"\b("
    r"(do not|don'?t|dont|never) (message|text|contact|call|email|whatsapp) me"
    r"|stop (messaging|texting|contacting|calling|emailing) me"
    r"|remove me from"
    r"|leave me alone"
    r"|unsubscribe"
    r"|opt me out"
    r")\b"
)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower().replace("’", "'")).strip()


def detect_opt_out(req: AnalyzeRequest) -> str | None:
    """Return the matching customer message if the customer opted out, else None.

    Only customer messages are scanned: an agent saying "reply STOP to unsubscribe"
    must never opt the customer out. Whole-sentence keywords avoid false positives
    like "can you stop by tomorrow?".
    """
    for msg in req.conversation:
        if msg.role != "customer":
            continue
        text = _normalize(msg.message)
        if OPT_OUT_PHRASES.search(text):
            return msg.message
        for sentence in re.split(r"[.!?\n;]+", text):
            words = re.sub(r"[^a-z' ]", " ", sentence).split()
            if words and words[0] == "please":
                words = words[1:]
            if " ".join(words) in OPT_OUT_KEYWORDS:
                return msg.message
    return None


# ---------- derived features ----------


def priority_for(score: int) -> str:
    s = get_settings()
    if score >= s.priority_high_min:
        return "high"
    if score >= s.priority_medium_min:
        return "medium"
    return "low"


def days_inactive(last_contacted_at: datetime | None, now: datetime) -> int | None:
    if last_contacted_at is None:
        return None
    return max(0, (now - last_contacted_at).days)


def last_speaker(req: AnalyzeRequest) -> str:
    return req.conversation[-1].role


def reachable_channel(source: str) -> str:
    # A phone number is mandatory, so SMS is always reachable; WhatsApp when that is the source.
    return "whatsapp" if source.strip().lower() == "whatsapp" else "sms"


def input_hash(req: AnalyzeRequest, *context: object) -> str:
    """Stable hash of everything that influences an analysis (input + prompt/model/derived)."""
    data = req.model_dump(mode="json", exclude={"tenant_id"})
    canonical = json.dumps([data, *context], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


# ---------- final decision ----------

OPT_OUT_RESULT = {
    "lead_score": 0,
    "priority": "low",
    "intent": "opt_out",
    "stage": "opted_out",
    "action_type": "none",
    "summary": "Customer has opted out of further contact.",
    "next_best_action": "Do not contact",
    "follow_up_channel": "none",
    "follow_up_message": None,
    "do_not_contact": True,
}


def apply_rules(llm: LLMAnalysis, req: AnalyzeRequest, inactive_days: int | None) -> dict:
    """Combine the validated LLM judgment with deterministic rules into the final result."""
    result = llm.model_dump()
    result["priority"] = priority_for(llm.lead_score)
    result["follow_up_channel"] = reachable_channel(req.lead.source)

    if llm.do_not_contact:
        # The model may only make things *safer*, never less safe.
        return {**OPT_OUT_RESULT, "lead_score": llm.lead_score, "summary": llm.summary}

    if req.lead.status in ("won", "lost"):
        result.update(
            stage="closed",
            action_type="none",
            next_best_action=f"No recovery action: lead is already {req.lead.status}.",
            follow_up_channel="none",
            follow_up_message=None,
        )
        return result

    if (
        inactive_days is not None
        and inactive_days >= get_settings().inactive_after_days
        and llm.action_type == "none"
    ):
        result.update(action_type="re_engage", next_best_action="Re-engage the inactive lead")

    if result["action_type"] == "none":
        result["follow_up_message"] = None
    return result
