"""LLM provider abstraction + structured-output pipeline.

raw text -> strip fences -> JSON parse -> Pydantic validation
         -> on failure: exactly one repair call -> validation -> LLMBadOutput
"""

import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx
from pydantic import BaseModel, ValidationError

from app.config import get_settings

log = logging.getLogger("app.llm")
PROMPTS = Path(__file__).parent / "prompts"


@dataclass
class LLMResult:
    text: str
    model: str
    latency_ms: int


class LLMError(Exception):
    retryable = False


class LLMUnavailable(LLMError):
    """Timeout, rate limit, connection error or provider 5xx."""

    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


class LLMBadOutput(LLMError):
    """Output still invalid after the single repair attempt. Not retryable."""

    def __init__(self, message: str, raw: str):
        super().__init__(message)
        self.raw = raw


class LLMProvider(Protocol):
    model: str

    def generate(self, *, system_prompt: str, user_prompt: str, timeout: float) -> LLMResult: ...


def load_prompt(name: str) -> str:
    return (PROMPTS / f"{name}.md").read_text()


# ---------- providers ----------


class OpenAICompatProvider:
    """Any OpenAI-compatible /chat/completions endpoint (OpenRouter, Gemini, Ollama, OpenAI)."""

    def __init__(self, base_url: str, api_key: str, model: str):
        if not (base_url and model):
            raise ValueError("LLM_BASE_URL and LLM_MODEL are required for openai_compat")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.model = model
        self.json_mode = True

    def generate(self, *, system_prompt: str, user_prompt: str, timeout: float) -> LLMResult:
        body = {
            "model": self.model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        start = time.monotonic()
        try:
            resp = httpx.post(self.url, json=body, headers=self.headers, timeout=timeout)
        except httpx.TimeoutException as e:
            raise LLMUnavailable("LLM request timed out") from e
        except httpx.HTTPError as e:
            raise LLMUnavailable(f"LLM connection error: {type(e).__name__}") from e

        if resp.status_code == 400 and self.json_mode:
            # Some models reject response_format; fall back to prompt-only JSON once.
            self.json_mode = False
            return self.generate(
                system_prompt=system_prompt, user_prompt=user_prompt, timeout=timeout
            )
        if resp.status_code == 429 or resp.status_code >= 500:
            raise LLMUnavailable(f"LLM provider returned {resp.status_code}")
        if resp.status_code >= 400:
            raise LLMUnavailable(
                f"LLM provider rejected request ({resp.status_code})", retryable=False
            )
        try:
            data = resp.json()
            text = data["choices"][0]["message"]["content"] or ""
            model = data.get("model") or self.model
        except (ValueError, KeyError, IndexError, TypeError):
            text, model = "", self.model  # treated as malformed output -> repair path
        return LLMResult(text=text, model=model, latency_ms=int((time.monotonic() - start) * 1000))


class MockProvider:
    """Deterministic, content-aware stand-in for a real LLM. Used by tests and the default demo.

    `script` lets tests inject raw outputs or exceptions in order; when the script is
    exhausted the heuristic answer is returned.
    """

    model = "mock-llm-v1"

    def __init__(self, script: list | None = None):
        self.script = list(script or [])
        self.call_count = 0

    def generate(self, *, system_prompt: str, user_prompt: str, timeout: float) -> LLMResult:
        self.call_count += 1
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            return LLMResult(text=item, model=self.model, latency_ms=1)
        if system_prompt.startswith("# follow_up"):
            return LLMResult(
                text=json.dumps(self._follow_up(user_prompt)), model=self.model, latency_ms=1
            )
        return LLMResult(
            text=json.dumps(self._analysis(user_prompt)), model=self.model, latency_ms=1
        )

    @staticmethod
    def _first_name(prompt: str) -> str:
        m = re.search(r'"customer_first_name":\s*"([^"]*)"', prompt)
        return m.group(1) if m else "there"

    @staticmethod
    def _customer_text(prompt: str) -> str:
        block = prompt.split("<conversation>")[-1].split("</conversation>")[0]
        try:
            msgs = json.loads(block)
        except ValueError:
            return ""
        return " ".join(m["message"] for m in msgs if m.get("role") == "customer").lower()

    def _analysis(self, prompt: str) -> dict:
        text, name = self._customer_text(prompt), self._first_name(prompt)
        team = re.search(r"\b(\d+)\s*(users?|employees?|people|seats?|members?|staff)\b", text)
        pricing = re.search(r"\b(price|pricing|cost|quote|budget|plans?)\b", text)
        if re.search(r"\bdemo\b", text):
            out = (
                "purchase",
                "demo_requested",
                "schedule_demo",
                82,
                "Customer asked for a product demo.",
                "Schedule the requested demo",
            )
            msg = (
                f"Hi {name}! Happy to set up the demo you asked for. What time works best for you?"
            )
        elif re.search(r"\b(call me|a call|phone call|callback)\b", text):
            out = (
                "purchase",
                "demo_requested",
                "schedule_call",
                78,
                "Customer asked for a call.",
                "Schedule the requested call",
            )
            msg = f"Hi {name}! Happy to arrange the call you asked for. What time suits you?"
        elif pricing and team:
            out = (
                "purchase",
                "pricing_interest",
                "send_pricing",
                88,
                f"Customer is evaluating the product for a team of {team.group(1)} and asked "
                "about pricing.",
                "Send pricing and schedule a demo",
            )
            msg = (
                f"Hi {name}! Following up on pricing for your team of {team.group(1)}. "
                "Shall I share the plan details and book a quick demo?"
            )
        elif pricing:
            out = (
                "purchase",
                "pricing_interest",
                "send_pricing",
                72,
                "Customer asked about pricing.",
                "Send pricing details",
            )
            msg = (
                f"Hi {name}! Following up on your pricing question. Shall I send the plan details?"
            )
        elif re.search(r"what (does|do|is)|tell me (more|about)|how does", text):
            out = (
                "information",
                "info_seeking",
                "send_info",
                25,
                "Customer asked a general question about what the product does.",
                "Send a short product overview",
            )
            msg = f"Hi {name}! Here is a quick overview of what we do. Any questions I can answer?"
        else:
            out = (
                "other",
                "new_inquiry",
                "nurture",
                35,
                "Customer made a general inquiry.",
                "Nurture with helpful information",
            )
            msg = f"Hi {name}! Just checking in. Is there anything I can help you with?"
        intent, stage, action, score, summary, nba = out
        return {
            "lead_score": score,
            "intent": intent,
            "stage": stage,
            "action_type": action,
            "summary": summary,
            "next_best_action": nba,
            "follow_up_message": msg,
            "do_not_contact": False,
        }

    def _follow_up(self, prompt: str) -> dict:
        name = self._first_name(prompt)
        m = re.search(r'"next_best_action":\s*"([^"]*)"', prompt)
        nba = (m.group(1) if m else "follow up").rstrip(".").lower()
        return {
            "message": f"Hi {name}! Following up on our conversation. Next step: {nba}. "
            "Does that work for you?"
        }


def get_provider() -> LLMProvider:
    s = get_settings()
    if s.llm_provider == "mock":
        return _mock_singleton
    if s.llm_provider == "openai_compat":
        return OpenAICompatProvider(s.llm_base_url, s.llm_api_key, s.llm_model)
    raise ValueError(f"Unknown LLM_PROVIDER {s.llm_provider!r}")


_mock_singleton = MockProvider()


# ---------- structured output ----------


def parse_and_validate[T: BaseModel](text: str, schema: type[T]) -> T:
    """Raises ValueError/ValidationError if text is not a valid `schema` JSON object."""
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end < start:
        raise ValueError("no JSON object found in model output")
    return schema.model_validate(json.loads(cleaned[start : end + 1]))


def _call_with_retries(provider: LLMProvider, system: str, user: str, retries: int) -> LLMResult:
    timeout = get_settings().llm_timeout_seconds
    for attempt in range(retries + 1):
        try:
            return provider.generate(system_prompt=system, user_prompt=user, timeout=timeout)
        except LLMUnavailable as e:
            if not e.retryable or attempt == retries:
                raise
            time.sleep(min(4.0, 0.5 * 2**attempt))
    raise AssertionError("unreachable")


def run_structured[T: BaseModel](
    provider: LLMProvider, system: str, user: str, schema: type[T], retries: int
) -> tuple[T, LLMResult]:
    result = _call_with_retries(provider, system, user, retries)
    try:
        return parse_and_validate(result.text, schema), result
    except (ValueError, ValidationError) as first_error:
        log.warning("llm output invalid, attempting one repair: %s", str(first_error)[:300])
        repair_prompt = (
            f"{user}\n\nYour previous reply was invalid.\n"
            f"Validation errors:\n{str(first_error)[:1500]}\n"
            f"Previous reply:\n{result.text[:3000]}\n\n"
            "Return ONLY the corrected JSON object."
        )
        repaired = _call_with_retries(provider, system, repair_prompt, retries)
        try:
            return parse_and_validate(repaired.text, schema), repaired
        except (ValueError, ValidationError) as second_error:
            raise LLMBadOutput(
                f"LLM output invalid after repair: {str(second_error)[:300]}", repaired.text
            ) from second_error
