"""Unit tests for deterministic rules and the structured-output parser."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app import rules
from app.llm import LLMBadOutput, LLMUnavailable, MockProvider, parse_and_validate, run_structured
from app.schemas import AnalyzeRequest, LLMAnalysis
from tests.conftest import payload


def req(*messages, **kw) -> AnalyzeRequest:
    return AnalyzeRequest.model_validate(payload(*messages, **kw))


@pytest.mark.parametrize(
    "text",
    [
        "STOP. Don't message me again.",
        "stop",
        "Please stop!",
        "UNSUBSCRIBE",
        "Do not contact me anymore",
        "don’t text me",
        "Leave me alone.",
        "Ok thanks. STOP",
        "Remove me from your list",
    ],
)
def test_opt_out_detected(text):
    assert rules.detect_opt_out(req(text)) == text


@pytest.mark.parametrize(
    "text",
    [
        "Can you stop by tomorrow for a demo?",
        "What is the pricing?",
        "I can't stop thinking about your product",
        "Does it stop spam calls?",
        "At the end of the month we decide",
    ],
)
def test_opt_out_false_positives(text):
    assert rules.detect_opt_out(req(text)) is None


def test_agent_stop_instruction_is_not_customer_opt_out():
    r = req(("agent", "Reply STOP to unsubscribe."), ("customer", "What does it cost?"))
    assert rules.detect_opt_out(r) is None


@pytest.mark.parametrize(
    "score,expected",
    [(100, "high"), (70, "high"), (69, "medium"), (40, "medium"), (39, "low"), (0, "low")],
)
def test_priority_bands(score, expected):
    assert rules.priority_for(score) == expected


def test_days_inactive():
    now = datetime(2026, 10, 7, tzinfo=UTC)
    assert rules.days_inactive(datetime(2026, 9, 25, tzinfo=UTC), now) == 12
    assert rules.days_inactive(None, now) is None
    assert rules.days_inactive(datetime(2026, 10, 8, tzinfo=UTC), now) == 0


def test_channel_and_last_speaker():
    assert rules.reachable_channel("whatsapp") == "whatsapp"
    assert rules.reachable_channel("website") == "sms"
    assert rules.last_speaker(req(("agent", "hi"), ("customer", "hello"))) == "customer"


def llm(**overrides) -> LLMAnalysis:
    base = dict(
        lead_score=90,
        intent="purchase",
        stage="pricing_interest",
        action_type="send_pricing",
        summary="s",
        next_best_action="n",
        follow_up_message="Hi Arun!",
        do_not_contact=False,
    )
    return LLMAnalysis(**{**base, **overrides})


def test_priority_comes_from_code_not_model():
    out = rules.apply_rules(llm(lead_score=30), req("pricing?"), 1)
    assert out["priority"] == "low"


@pytest.mark.parametrize("status", ["won", "lost"])
def test_closed_leads_get_no_recovery_action(status):
    out = rules.apply_rules(llm(), req("pricing?", status=status), 1)
    assert out["action_type"] == "none"
    assert out["follow_up_message"] is None and out["follow_up_channel"] == "none"


def test_model_do_not_contact_only_makes_things_safer():
    out = rules.apply_rules(llm(do_not_contact=True, follow_up_message=None), req("hm"), 1)
    assert out["do_not_contact"] is True and out["follow_up_message"] is None
    assert out["follow_up_channel"] == "none"


def test_inactive_lead_with_no_action_is_re_engaged():
    out = rules.apply_rules(llm(action_type="none"), req("hm"), 30)
    assert out["action_type"] == "re_engage"


def test_validation_rejects_bad_dates():
    with pytest.raises(ValidationError):
        req(
            "hi",
            lead={
                "source": "x",
                "status": "new",
                "created_at": "2026-09-25",
                "last_contacted_at": "2026-09-20",
            },
        )


# ----- structured output -----

VALID = (
    '{"lead_score": 80, "intent": "purchase", "stage": "pricing_interest", '
    '"action_type": "send_pricing", "summary": "s", "next_best_action": "n", '
    '"follow_up_message": "Hi!", "do_not_contact": false}'
)


def test_parse_strips_markdown_fences():
    assert parse_and_validate(f"```json\n{VALID}\n```", LLMAnalysis).lead_score == 80


@pytest.mark.parametrize(
    "bad", ["not json", '{"lead_score": 500}', VALID.replace("purchase", "buy")]
)
def test_parse_rejects_invalid(bad):
    with pytest.raises((ValueError, ValidationError)):
        parse_and_validate(bad, LLMAnalysis)


def test_repair_succeeds_on_second_attempt():
    p = MockProvider(script=["garbage", VALID])
    parsed, _ = run_structured(p, "sys", "user", LLMAnalysis, retries=0)
    assert parsed.intent == "purchase" and p.call_count == 2


def test_repair_happens_only_once():
    p = MockProvider(script=["garbage", "still garbage", VALID])
    with pytest.raises(LLMBadOutput):
        run_structured(p, "sys", "user", LLMAnalysis, retries=0)
    assert p.call_count == 2


def test_transient_errors_are_retried_then_raised():
    p = MockProvider(script=[LLMUnavailable("timeout"), VALID])
    parsed, _ = run_structured(p, "sys", "user", LLMAnalysis, retries=1)
    assert parsed.lead_score == 80 and p.call_count == 2

    p = MockProvider(script=[LLMUnavailable("timeout")] * 2)
    with pytest.raises(LLMUnavailable):
        run_structured(p, "sys", "user", LLMAnalysis, retries=1)
    assert p.call_count == 2


def test_non_retryable_provider_error_is_not_retried():
    p = MockProvider(script=[LLMUnavailable("401", retryable=False), VALID])
    with pytest.raises(LLMUnavailable):
        run_structured(p, "sys", "user", LLMAnalysis, retries=3)
    assert p.call_count == 1


@pytest.mark.parametrize(
    "text",
    [
        "Stop, I'm not interested.",
        "no thanks, stop",
        "stop please",
        "Stop it",
        "stop texting",
        "stop sending me messages",
        "I want to opt out",
        "remove me",
        "take me off your list",
        "quit messaging me",
        "STOP STOP",
        "stop pls",
        "No more messages please",
        "Not interested, stop messaging",
        "S​TOP",
        "ＳＴＯＰ",
    ],
)
def test_opt_out_variants_detected(text):
    assert rules.detect_opt_out(req(text)) == text


@pytest.mark.parametrize(
    "bad", ["Visit https://x.io", "Mail me at a@b.com", "Call +91 98765 43210 now"]
)
def test_follow_up_rejects_links_emails_phones(bad):
    from app.schemas import LLMFollowUp

    with pytest.raises(ValidationError):
        LLMFollowUp(message=bad)
