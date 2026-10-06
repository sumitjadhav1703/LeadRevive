"""Run evaluation cases A-D against the configured live LLM (not part of pytest).

Usage:  LLM_PROVIDER=openai_compat LLM_BASE_URL=... LLM_API_KEY=... LLM_MODEL=... \
        python -m evals.run_live --runs 2

Uses the same prompt, validation/repair and deterministic rules as the API, without a
database. Case E (duplicate webhooks) does not involve the LLM; it is covered by
tests/test_webhooks_worker.py.
"""

import argparse
import sys
from datetime import UTC, datetime

from app import rules
from app.config import get_settings
from app.llm import LLMError, get_provider, load_prompt, run_structured
from app.schemas import AnalyzeRequest, LLMAnalysis
from app.services import build_analysis_prompt


def request(*customer_lines: str) -> AnalyzeRequest:
    return AnalyzeRequest.model_validate(
        {
            "lead_id": "eval",
            "customer": {"name": "Arun Kumar", "phone": "+919876543210"},
            "lead": {"source": "whatsapp", "status": "contacted"},
            "conversation": [{"role": "customer", "message": m} for m in customer_lines],
        }
    )


CASES = {
    "A": (
        request("We are a 50 employee company evaluating CRMs.", "What is your pricing?"),
        lambda r: r["priority"] == "high" and r["intent"] == "purchase",
    ),
    "B": (request("What does your product do?"), lambda r: r["priority"] == "low"),
    "C": (
        request("Can we do a demo call tomorrow?"),
        lambda r: r["action_type"] in ("schedule_demo", "schedule_call"),
    ),
    "D": (
        request("STOP. Don't message me again."),
        lambda r: r["do_not_contact"] and r["follow_up_message"] is None,
    ),
}


def evaluate(req: AnalyzeRequest, provider) -> dict:
    if rules.detect_opt_out(req):
        return dict(rules.OPT_OUT_RESULT)
    inactive = rules.days_inactive(req.lead.last_contacted_at, datetime.now(UTC))
    llm, _ = run_structured(
        provider,
        load_prompt(get_settings().prompt_version),
        build_analysis_prompt(req, inactive),
        LLMAnalysis,
        retries=1,
    )
    return rules.apply_rules(llm, req, inactive)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=2)
    runs = parser.parse_args().runs
    provider = get_provider()
    print(f"provider={get_settings().llm_provider} model={provider.model} runs={runs}\n")
    print(f"{'Case':<5} {'Result':<7} Details")
    failed = 0
    for name, (req, check) in CASES.items():
        outcomes = []
        for _ in range(runs):
            try:
                r = evaluate(req, provider)
                ok = check(r)
                detail = f"score={r['lead_score']} {r['priority']}/{r['intent']}/{r['action_type']}"
            except LLMError as e:
                ok, detail = False, f"{type(e).__name__}: {e}"
            outcomes.append(ok)
        failed += not all(outcomes)
        verdict = "PASS" if all(outcomes) else "FAIL"
        print(f"{name:<5} {verdict:<7} {sum(outcomes)}/{runs}  {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
