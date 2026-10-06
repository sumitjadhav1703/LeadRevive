"""PostgreSQL-backed job worker.

claim (short txn, FOR UPDATE SKIP LOCKED) -> commit -> run analysis (LLM outside any txn)
-> analysis row + job 'succeeded' committed together. Failures are retried with
exponential backoff + jitter up to max_attempts; non-retryable failures fail immediately.
A job left 'running' past the visibility timeout (crashed worker) is reclaimed by the
same claim query.
"""

import logging
import random
import signal
import threading
from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError, OperationalError

from app.config import get_settings
from app.db import Job, SessionLocal
from app.errors import AppError
from app.llm import LLMError, LLMProvider, get_provider
from app.repositories import TenantRepo
from app.schemas import WebhookRequest
from app.services import analyze_lead, utcnow

log = logging.getLogger("app.worker")


def backoff_seconds(attempts: int) -> float:
    s = get_settings()
    delay = min(s.queue_backoff_cap_seconds, s.queue_backoff_base_seconds * 2**attempts)
    return delay + random.uniform(0, delay * 0.1)


def claim_job() -> Job | None:
    s = get_settings()
    now = utcnow()
    stale = now - timedelta(seconds=s.job_visibility_timeout_seconds)
    with SessionLocal() as db:
        job = db.scalar(
            select(Job)
            .where(
                or_(
                    (Job.status == "queued") & (Job.run_at <= now),
                    (Job.status == "running") & (Job.locked_at < stale),
                )
            )
            .order_by(Job.run_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if job is None:
            return None
        if job.attempts >= job.max_attempts:  # reclaimed after its last attempt crashed
            job.status, job.locked_at = "failed", None
            job.last_error = "visibility timeout exceeded after final attempt"
            db.commit()
            return None
        job.status, job.attempts, job.locked_at = "running", job.attempts + 1, now
        db.commit()
        return job


def _fail_or_retry(job_id: str, error: str, retryable: bool) -> None:
    with SessionLocal() as db:
        job = db.get(Job, job_id, with_for_update=True)
        if job is None or job.status != "running":
            return
        job.last_error, job.locked_at = error[:1000], None
        if retryable and job.attempts < job.max_attempts:
            job.status = "queued"
            job.run_at = utcnow() + timedelta(seconds=backoff_seconds(job.attempts))
        else:
            job.status = "failed"
        db.commit()
    log.warning("job %s %s: %s", job_id, "retrying" if retryable else "failed", error[:200])


def run_job(job: Job, provider: LLMProvider) -> None:
    try:
        with SessionLocal() as db:
            event = TenantRepo(db, job.tenant_id).get_event(job.event_id)
            body = WebhookRequest.model_validate(event.payload)
            db.commit()
            analyze_lead(
                db, job.tenant_id, body.data, provider, job_id=job.id, use_cache=False, retries=0
            )  # job-level retries replace inner retries
    except LLMError as e:
        _fail_or_retry(job.id, f"{type(e).__name__}: {e}", e.retryable)
    except (ValidationError, AppError) as e:
        _fail_or_retry(job.id, f"invalid job payload: {e}", retryable=False)
    except IntegrityError:
        # Expected case: another worker already stored this job's analysis (job_id UNIQUE).
        with SessionLocal() as db:
            done = db.scalar(select(Job.status).where(Job.id == job.id)) == "succeeded"
        if done:
            log.info("job %s already completed by another worker", job.id)
        else:
            _fail_or_retry(job.id, "integrity error while saving analysis", retryable=False)
    except OperationalError as e:
        _fail_or_retry(job.id, f"database error: {type(e).__name__}", retryable=True)
    except Exception as e:  # unexpected bug: retry a bounded number of times, then fail
        log.exception("job %s crashed", job.id)
        _fail_or_retry(job.id, f"unexpected error: {type(e).__name__}", retryable=True)


def run_once(provider: LLMProvider | None = None) -> bool:
    """Claim and process one job. Returns False when the queue is empty."""
    job = claim_job()
    if job is None:
        return False
    run_job(job, provider or get_provider())
    return True


def run_forever(stop: threading.Event, provider: LLMProvider | None = None) -> None:
    poll = get_settings().worker_poll_seconds
    log.info("worker started")
    while not stop.is_set():
        try:
            if not run_once(provider):
                stop.wait(poll)
        except Exception:
            log.exception("worker loop error")  # e.g. DB down while claiming; keep polling
            stop.wait(poll * 5)
    log.info("worker stopped")


if __name__ == "__main__":
    from app.main import configure_logging

    configure_logging()
    stop_event = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    run_forever(stop_event)
