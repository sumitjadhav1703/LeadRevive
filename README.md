# LeadRevive — AI Lead Intelligence & Recovery Engine

A multi-tenant FastAPI backend that analyzes lead conversations with an LLM and recommends
the next best action and a personalized follow-up. The output is structured and validated.
Webhook events are processed asynchronously through a durable PostgreSQL job queue.
Duplicate deliveries are idempotent, and opt-out handling is deterministic.

- **Live API / Swagger:** https://zizzet-lead-recovery.onrender.com/docs. It runs on Render's free tier with the OpenRouter free LLM. The first request after it has been idle can take about a minute while it wakes up. API keys for the demo tenants are shared privately with the submission.
- **Local Swagger:** `http://localhost:8000/docs`
- **Stack:** Python 3.12 · FastAPI · Pydantic v2 · SQLAlchemy 2 · PostgreSQL 16 · Alembic · httpx · pytest · ruff · Docker

---

## Features

| Requirement | Implementation |
|---|---|
| 4 required APIs | `POST /api/v1/leads/analyze`, `GET /api/v1/leads/{lead_id}/analysis`, `POST /api/v1/leads/{lead_id}/follow-up`, `POST /api/v1/webhooks/leads` (+ `GET /api/v1/jobs/{job_id}`, `/healthz`, `/readyz`) |
| Structured AI output | `LLMAnalysis` Pydantic schema, JSON parse, one repair attempt, then a controlled 502 |
| Background processing | `webhook_events` + `jobs` tables, worker claims with `FOR UPDATE SKIP LOCKED` |
| Tenant isolation | `X-API-Key` → SHA-256 → tenant. Every query is filtered by that tenant. Cross-tenant reads return 404 |
| Idempotency | `UNIQUE(tenant_id, event_key)` + `INSERT … ON CONFLICT DO NOTHING`, with the event and its job in one transaction |
| Opt-out | Deterministic detector on customer messages runs **before** the LLM. The opt-out is stored per (tenant, phone) and re-checked at send time |
| Error handling | One error envelope. Validation 422, auth 401, tenant mismatch 403, not found 404, conflicts 409, bad LLM output 502, LLM/DB down 503 |
| Mock messaging | `MockWhatsApp` implements a `MessagingProvider` interface. No real messages are sent |
| Bonus | Retry with exponential backoff + jitter, LLM provider abstraction, prompt versioning, duplicate-analysis cache, Docker Compose, JSON structured logs, CI |

### Screening checklist

| Brief item | Where to look |
|---|---|
| Eval A (50 employees + pricing → high/purchase) | `tests/test_api.py`, `evals/run_live.py` |
| Eval B (product question → low) | `tests/test_api.py`, `evals/run_live.py` |
| Eval C (demo/call tomorrow → demo/call action) | `tests/test_api.py`, `evals/run_live.py` |
| Eval D (STOP → do_not_contact, no follow-up) | `tests/test_api.py`, `tests/test_follow_up.py`, `app/rules.py` |
| Eval E (same webhook twice → one job / one result) | `tests/test_webhooks_worker.py` (sequential + concurrent) |
| Invalid input, LLM failure, malformed output, DB errors | `app/errors.py`, `app/routes.py`, `tests/test_api.py` |
| Tenant isolation | `app/auth.py`, `app/repositories.py`, cross-tenant tests in `tests/test_api.py` |
| Structured output (Pydantic) | `app/schemas.py` (`LLMAnalysis`), `app/llm.py` (`run_structured`) |
| Background jobs | `app/worker.py`, `jobs` table |
| Mock messaging provider | `app/messaging.py` |
| `.env.example`, `requirements.txt`, Docker, deployment | repo root, `render.yaml`, live URL above |

## Architecture

```mermaid
flowchart TD
    Client["CRM / client"] -->|X-API-Key| API["FastAPI<br/>auth → tenant, Pydantic validation"]
    API --> Analyze["POST /leads/analyze"]
    API --> Webhook["POST /webhooks/leads"]
    API --> Get["GET /leads/{id}/analysis"]
    API --> FollowUp["POST /leads/{id}/follow-up"]

    Webhook -->|"one txn: INSERT event ON CONFLICT DO NOTHING + INSERT job"| PG[("PostgreSQL")]
    PG -->|"claim: FOR UPDATE SKIP LOCKED"| Worker["Worker"]

    Analyze --> Pipeline
    Worker --> Pipeline
    subgraph Pipeline["Shared analysis pipeline (app/services.py)"]
        direction TB
        P1["1. upsert lead (tenant-scoped)"] --> P2["2. deterministic opt-out<br/>(no LLM call)"]
        P2 --> P3["3. duplicate-analysis cache"]
        P3 --> P4["4. LLM (no DB txn open)"]
        P4 --> P5["5. parse + Pydantic validation<br/>+ one repair"]
        P5 --> P6["6. deterministic business rules"]
    end
    Pipeline -->|"analysis + job 'succeeded' in one txn"| PG

    FollowUp --> Guard["opt-out check → LLM draft → guardrails<br/>→ row lock + opt-out re-check"]
    Guard --> Mock["MockWhatsApp"]
    Guard --> PG
```

```
app/
  main.py          app factory, request-id middleware, JSON logging, /healthz, /readyz, embedded worker
  routes.py        thin HTTP layer (4 required endpoints + job status)
  auth.py          X-API-Key → tenant dependency, demo-tenant seeding (hash only)
  services.py      analysis pipeline, follow-up service, webhook acceptance
  repositories.py  TenantRepo: every query filtered by the authenticated tenant
  rules.py         deterministic rules: opt-out, priority bands, inactivity, channel, won/lost
  llm.py           LLMProvider protocol, MockProvider, OpenAICompatProvider, parse/validate/repair
  prompts/         versioned prompts (lead_analysis_v1.md, follow_up_v1.md)
  worker.py        Postgres queue worker: claim, run, retry/backoff, stale-job reclaim
  messaging.py     MessagingProvider protocol + MockWhatsApp
  schemas.py       request/response models and the LLM output contract
  db.py            SQLAlchemy models; errors.py  error envelope
alembic/           migration (all tables, FKs, unique constraints, indexes)
tests/             pytest suite (no API key needed)
evals/run_live.py  cases A-D against a real LLM
```

### Database

| Table | Purpose | Key constraints |
|---|---|---|
| `tenants` | businesses | `UNIQUE(name)`, `UNIQUE(api_key_hash)` |
| `leads` | latest lead + conversation snapshot (JSONB) | `UNIQUE(tenant_id, external_id)` |
| `lead_analyses` | every analysis (history kept; "latest" = newest) | `UNIQUE(job_id)`, idx `(tenant_id, lead_id, created_at)` |
| `webhook_events` | received events | **`UNIQUE(tenant_id, event_key)`** |
| `jobs` | durable queue | `UNIQUE(event_id)`, idx `(status, run_at)` |
| `opt_outs` | do-not-contact list | `UNIQUE(tenant_id, phone)` |
| `outbound_messages` | messages sent through the mock provider | FK lead |

All business tables carry `tenant_id`. Timestamps are `timestamptz` (UTC).

## Quick start

### Docker (recommended)

```bash
cp .env.example .env            # optional; defaults work with the mock LLM
docker compose up --build       # db + api (runs migrations) + worker
open http://localhost:8000/docs # click "Authorize", use demo-key-business-001
# run the test suite inside the image
docker compose exec db psql -U postgres -c 'CREATE DATABASE leadrecovery_test'
docker compose run --rm -e TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@db:5432/leadrecovery_test api pytest
```

### Local (without Docker)

Requires Python 3.12+ and PostgreSQL 16 (`brew install postgresql@16` on macOS).

```bash
createdb leadrecovery && createdb leadrecovery_test
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env                       # set DATABASE_URL if your credentials differ
alembic upgrade head
uvicorn app.main:app --reload              # API on :8000
python -m app.worker                       # worker, in a second terminal
pytest                                     # uses leadrecovery_test (TEST_DATABASE_URL to override)
ruff check . && ruff format --check .
```

Instead of a separate worker process, you can set `RUN_EMBEDDED_WORKER=true`. The worker then runs as a thread inside the API. The free Render deployment uses this mode.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | local postgres | SQLAlchemy URL (`postgres://` URLs are converted to psycopg automatically) |
| `DEMO_TENANTS` | – | `name:key,name:key`. Seeded at API startup. Only SHA-256 hashes are stored |
| `LLM_PROVIDER` | `mock` | `mock` (deterministic, free) or `openai_compat` |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | – | Any OpenAI-compatible endpoint, e.g. OpenRouter `https://openrouter.ai/api/v1` |
| `LLM_TIMEOUT_SECONDS` | `20` | hard timeout per LLM call |
| `LLM_SYNC_MAX_RETRIES` | `1` | transient-error retries on synchronous endpoints |
| `PROMPT_VERSION` | `lead_analysis_v1` | prompt file in `app/prompts/`. Stored on every analysis |
| `RUN_EMBEDDED_WORKER` | `false` | run the worker thread inside the API process |
| `QUEUE_MAX_ATTEMPTS` | `5` | attempts per job before `failed` |
| `QUEUE_BACKOFF_BASE_SECONDS` / `QUEUE_BACKOFF_CAP_SECONDS` | `2` / `300` | `delay = min(cap, base·2^attempts) + jitter` |
| `JOB_VISIBILITY_TIMEOUT_SECONDS` | `300` | a `running` job older than this is reclaimed (the worker crashed) |
| `WORKER_POLL_SECONDS` | `1` | worker idle poll interval |
| `PRIORITY_HIGH_MIN` / `PRIORITY_MEDIUM_MIN` | `70` / `40` | score → priority bands (applied in code) |
| `INACTIVE_AFTER_DAYS` | `7` | inactivity threshold for the re-engage rule |
| `LOG_LEVEL` | `INFO` | |

## API usage

All `/api/v1` endpoints need `X-API-Key`. Every response has an `X-Request-ID` header. Errors look like this:

```json
{"error": {"code": "lead_opted_out", "message": "Lead has opted out; no follow-up was generated.", "details": null, "request_id": "req_…"}}
```

```bash
API=http://localhost:8000/api/v1; KA='X-API-Key: demo-key-business-001'; KB='X-API-Key: demo-key-business-002'

# Analyze (the sample payload from the brief; tenant_id is optional and must match the key)
curl -s -X POST $API/leads/analyze -H "$KA" -H 'Content-Type: application/json' -d '{
  "tenant_id": "business_001", "lead_id": "lead_1024",
  "customer": {"name": "Arun Kumar", "phone": "+919876543210"},
  "lead": {"source": "whatsapp", "status": "contacted", "created_at": "2026-09-20", "last_contacted_at": "2026-09-25"},
  "conversation": [
    {"role": "customer", "message": "I am interested in your CRM."},
    {"role": "agent", "message": "How many users do you need?"},
    {"role": "customer", "message": "Around 25 users. What is the pricing?"}]}'
# → {"lead_score": 88, "priority": "high", "intent": "purchase", "stage": "pricing_interest",
#    "next_best_action": "Send pricing and schedule a demo", "follow_up_channel": "whatsapp",
#    "follow_up_message": "Hi Arun! …", "do_not_contact": false, "action_type": "send_pricing", …}

# Latest analysis
curl -s $API/leads/lead_1024/analysis -H "$KA"

# Follow-up draft (send=true delivers through the mock WhatsApp provider)
curl -s -X POST $API/leads/lead_1024/follow-up -H "$KA" -H 'Content-Type: application/json' -d '{"tone":"friendly","send":false}'

# STOP case → do_not_contact=true, no follow-up, no LLM call
curl -s -X POST $API/leads/analyze -H "$KA" -H 'Content-Type: application/json' -d '{
  "lead_id": "lead_stop", "customer": {"name": "Ravi", "phone": "+919800000001"},
  "lead": {"source": "whatsapp", "status": "contacted"},
  "conversation": [{"role": "customer", "message": "STOP. Don'"'"'t message me again."}]}'
curl -s -X POST $API/leads/lead_stop/follow-up -H "$KA"     # → 409 lead_opted_out

# Webhook: first delivery and duplicate → same job_id, duplicate=true
EVENT='{"event_id": "evt_001", "event_type": "lead.updated", "data": {"lead_id": "lead_2001",
  "customer": {"name": "Meera Shah", "phone": "+919811111111"}, "lead": {"source": "whatsapp", "status": "new"},
  "conversation": [{"role": "customer", "message": "Can you schedule a demo tomorrow?"}]}}'
curl -s -X POST $API/webhooks/leads -H "$KA" -H 'Content-Type: application/json' -d "$EVENT"   # 202 duplicate=false
curl -s -X POST $API/webhooks/leads -H "$KA" -H 'Content-Type: application/json' -d "$EVENT"   # 202 duplicate=true
curl -s $API/jobs/<job_id> -H "$KA"                     # queued → running → succeeded
curl -s $API/leads/lead_2001/analysis -H "$KA"          # action_type=schedule_demo

# Cross-tenant access → 404 (looks the same as a lead that does not exist)
curl -s $API/leads/lead_1024/analysis -H "$KB"

# Invalid input → 422 with field-level details
curl -s -X POST $API/leads/analyze -H "$KA" -H 'Content-Type: application/json' -d '{"lead_id": ""}'
```

Webhook event key precedence: `event_id` in the body, then the `Idempotency-Key` header, then `sha256(canonical JSON of tenant + payload)`.

## AI / LLM approach

- **Provider abstraction.** `LLMProvider` is a one-method protocol (`generate(system_prompt, user_prompt, timeout)`). It has two implementations:
  - `MockProvider`: deterministic and content-aware (pricing + team size → high/purchase, "what does it do" → low/information, demo/call → schedule action). It counts calls. Tests and the default config use it, so no API key is needed.
  - `OpenAICompatProvider`: works with any `/chat/completions` endpoint (OpenRouter, Gemini's OpenAI endpoint, Ollama, OpenAI). It requests `response_format: json_object` and falls back to prompt-only JSON if the model rejects that. Timeouts, 429 and 5xx are *retryable* (HTTP 503 + `Retry-After`). Other 4xx errors, such as a bad key, are not retried and return `502 llm_provider_error`.
- **Prompts are versioned files** (`app/prompts/lead_analysis_v1.md`). Each analysis stores its `prompt_version`, `model`, `raw_output` and `latency_ms`, so you can trace why a result was produced.
- **The LLM only gives judgment:** score, intent, stage, action type, summary, next best action and the follow-up wording. **Deterministic code decides:**
  - priority, from the score bands
  - opt-out
  - days inactive and the last speaker, computed in code and passed to the model as facts
  - reachable channel (whatsapp if the source is WhatsApp, else sms)
  - won/lost leads get no recovery action
  - an inactive lead with no suggested action gets `re_engage`
  - `do_not_contact` from the model can only make the result *safer*. When the model sets it, the opt-out is also stored for the phone number
- **Prompt-injection defenses.** Lead metadata and the conversation are passed as JSON inside `<lead_metadata>` / `<conversation>` delimiters, with `<`/`>` escaped so a message cannot close a tag. The system prompt says the conversation is untrusted data. Output is schema-validated, and business rules are applied after the model. The phone number is never sent, only the first name.
- **Duplicate-analysis cache.** If the input is identical to the one behind the lead's *latest* analysis (lead + conversation + prompt version + model + inactivity), that analysis is returned with `cached: true` and the LLM is not called again. Only the latest analysis is reused, so `GET /analysis` always reflects the newest input. The opt-out check runs *before* the cache lookup, so a cached "contact allowed" result can never bypass a newer opt-out.

### Structured-output validation

```
raw text → strip ``` fences → extract JSON object → Pydantic (LLMAnalysis)
   └─ invalid → ONE repair call (original prompt + validation errors + previous reply)
        └─ still invalid → LLMBadOutput → HTTP 502 llm_invalid_output (sync) / job failed (worker, not retried)
```

`LLMAnalysis` enforces these rules:
- every enum is valid
- `0 ≤ lead_score ≤ 100`
- length limits are respected
- `do_not_contact=true` comes with no message

It also has follow-up guardrails. The message is rejected if it contains:
- template placeholders like `{name}`, `[link]` or `<date>`
- currency amounts or percentages (no invented prices or discounts)
- links, email addresses or phone numbers

## Opt-out logic

1. **Detection is deterministic and only scans `role == "customer"` messages.**
   - Example: an agent writing "Reply STOP to unsubscribe" never opts anyone out.
2. **What triggers an opt-out:**
   - a sentence that is exactly a keyword: `stop`, `unsubscribe`, `cancel`, `end`, `quit`, `opt out`, optionally with "please"
   - an explicit phrase: "don't message/text/contact/call me", "stop messaging/texting/sending…", "no more messages", "remove me", "take me off", "leave me alone", "unsubscribe", "opt out"
   - text is NFKC-normalized and zero-width characters are removed first, so "ＳＴＯＰ" or "S\u200bTOP" still match
   - "Can you stop by tomorrow?" does **not** trigger an opt-out.
3. **The opt-out is stored in `opt_outs (tenant_id, phone)`.** A new lead with the same phone stays blocked. A STOP that arrives **by webhook** is stored when the webhook is accepted, in the same transaction as the event and job. It does not wait for the worker.
4. **The check runs before the cache and before the LLM.** The response is `do_not_contact=true`, `follow_up_message=null`, `follow_up_channel="none"`, and the LLM call count is 0 (asserted in tests).
5. **The follow-up endpoint checks again.** It returns `409 lead_opted_out` if the stored list *or* the latest analysis says do-not-contact.
6. **Send-time guard.** Before `send=true` delivers anything, the service:
   - re-reads the lead row under `SELECT … FOR UPDATE`
   - takes a per-(tenant, phone) `pg_advisory_xact_lock`, which every opt-out write also takes, so leads sharing a phone are serialized too
   - re-checks the opt-out list, the latest analysis and the lead status

   A STOP that arrives while the message is being drafted still blocks the send (tested). The same lock and re-check run before an analysis is saved, so a STOP recorded while the LLM was running wins.

## Multi-tenancy

- **The tenant comes only from `X-API-Key`.** The key is hashed with SHA-256 and looked up in `tenants.api_key_hash`. Plain keys are never stored.
- **The body `tenant_id` from the sample payload is accepted but never trusted.** If it is present and does not match the key's tenant, the response is `403 tenant_mismatch`.
- **`TenantRepo(db, tenant_id)` is the only data-access path for requests.** Every method filters on the tenant it was built with.
- **Another tenant's lead or job returns `404`.** This is the same response as a missing resource, so it leaks nothing.
- **Tenants can reuse each other's IDs without collisions.** The same `lead_id` or `event_id` in two tenants is two different resources (`UNIQUE(tenant_id, …)` everywhere).

## Webhook idempotency

```sql
BEGIN;
INSERT INTO webhook_events (tenant_id, event_key, …) VALUES (…)
  ON CONFLICT ON CONSTRAINT uq_webhook_tenant_key DO NOTHING RETURNING id;
-- new row → INSERT INTO jobs (event_id, …);   no row → duplicate: return the existing job
COMMIT;
```

The database unique constraint decides duplicates. The code does no SELECT-then-INSERT.
- When two identical requests race, Postgres makes the second `INSERT` wait for the first transaction.
- The second insert then sees the conflict and returns the existing job.
- Both responses are `202` with the same `job_id`. The second has `"duplicate": true`.
- One test makes the race deterministic. It holds an uncommitted insert of the same event in a separate transaction and asserts that the HTTP request blocks on the unique index, then returns `duplicate: true` with the existing job. Another test fires 10 identical webhooks in parallel and asserts exactly 1 event, 1 job and 1 analysis.

## Worker queue

The queue lives in PostgreSQL rather than Redis/ARQ. The event and its job are written in the same transaction, so the queue can never disagree with the idempotency table, and there is no extra infrastructure to run. Moving to ARQ is listed under future improvements.

- **Claim:** a short transaction selects a due job and commits it as running.
  - The query is `SELECT … WHERE (status='queued' AND run_at<=now()) OR (status='running' AND locked_at < now()-visibility_timeout) ORDER BY run_at FOR UPDATE SKIP LOCKED LIMIT 1`.
  - The job is set to `status='running'` and `attempts+1`, and the transaction commits.
- **Run:** the LLM is called with **no transaction open**.
- **Complete:** the analysis row and `job.status='succeeded'` are committed in the same transaction. `lead_analyses.job_id` is `UNIQUE`, so a reclaimed job can never produce two analyses.
- **Crash recovery:** a job stuck in `running` past `JOB_VISIBILITY_TIMEOUT_SECONDS` is reclaimed by the same claim query. A restart loses nothing because jobs live in Postgres.

### Retry behavior

| Failure | Behavior |
|---|---|
| LLM timeout, connection error, 429, 5xx; DB errors; unexpected exceptions | retry with `min(cap, base·2^attempts) + 10% jitter`, up to `QUEUE_MAX_ATTEMPTS`, then `failed` |
| Malformed output after the single repair, invalid stored payload, non-retryable provider 4xx | `failed` immediately (never retried forever) |
| Synchronous endpoints | up to `LLM_SYNC_MAX_RETRIES` quick retries for transient errors, then `503` + `Retry-After` |

The worker uses 0 inner retries, so job-level retries and LLM retries do not multiply.

## Testing

```bash
pytest          # 114 tests, ~5 s, real PostgreSQL, MockProvider (no API key, no network)
```

| Area | Tests |
|---|---|
| Evaluation cases | **A** 50 employees + pricing → high/purchase · **B** "what does your product do?" → low · **C** demo/call → schedule_demo/schedule_call · **D** STOP → do_not_contact, no follow-up, LLM call count 0, follow-up 409 · **E** duplicate webhook → 1 event / 1 job / 1 analysis, sequential **and** 10 concurrent requests |
| Security | missing/invalid key 401, body tenant mismatch 403, cross-tenant 404 (lead, analysis, follow-up, job), same lead/event id in two tenants, tenant-scoped opt-outs, phone never in the prompt, prompt injection |
| AI | fence stripping, schema rejection, repair success, repair only once, 502 after failed repair, 503 on timeout, retryable vs non-retryable errors, guardrails (placeholders, prices, discounts) |
| Rules | opt-out detection + false positives ("stop by", agent "reply STOP"), priority bands, inactivity, channel, won/lost, cache bypass on opt-out |
| Worker | queued → succeeded, transient retry then success, bounded retries → failed, malformed output not retried, corrupt payload not retried, stale `running` job reclaimed, reclaimed job with no attempts left → failed, the same job run twice → 1 analysis, STOP via webhook with no LLM call |
| Errors | NUL bytes → 422 (not 500), database outage → 503 envelope, non-retryable provider error → 502 |
| Follow-up | draft vs send, mock provider persistence, 404/409 analysis_required/opted out/closed lead, **opt-out arriving during generation blocks the send** |

Note: in the test suite, the classification for cases A–C comes from the deterministic `MockProvider`. These tests prove the pipeline: prompt → validation → rules → persistence → API contract. They do not prove the model's judgment. That is what `evals/run_live.py` measures against a real LLM.

CI (GitHub Actions) runs ruff + pytest against a Postgres service, then builds the Docker image. It starts `docker compose`, pushes a webhook through the worker end to end, and runs the test suite inside the image.

## Live evaluation results

`python -m evals.run_live --runs 3` runs cases A-D through the same prompt, validation and rules against the configured live model. Case E does not involve the LLM and is covered by the test suite.

Actual run on 2026-10-07 (OpenRouter `openrouter/free` router; it served e.g. `nvidia/nemotron-3.5-lightning:free`), 3 runs per case:

```text
Case  Result  Details
A     PASS    3/3  score=85 high/purchase/send_pricing
B     PASS    3/3  score=30 low/information/send_info
C     PASS    3/3  score=72 high/purchase/schedule_demo
D     PASS    3/3  score=0 low/opt_out/none   (deterministic, LLM not called)
```

Free-tier routing picks the underlying model, so results can vary between runs. Each stored analysis records the exact `model` that answered.

## Deployment

Deployed at https://zizzet-lead-recovery.onrender.com (`/docs`, `/healthz`, `/readyz`). A smoke test against the live deployment passed on 2026-10-07 with the OpenRouter free model:
- A → high/purchase/send_pricing
- B → low/information
- C → schedule_demo
- D → do_not_contact with no LLM call, and the follow-up returns 409
- E → same `job_id` with `duplicate: true`, then the worker produced the analysis
- Cross-tenant access → 404, invalid input → 422

`render.yaml` is a Render Blueprint. It creates one free Docker web service (API + embedded worker) and one free Postgres database. Set these in the Render dashboard:
- `DEMO_TENANTS`, with long random keys
- optionally `LLM_PROVIDER=openai_compat`, `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL`

## Assumptions

- **Customer phone (E.164) is required.** It is the identity used for opt-out, and the only messaging channels are WhatsApp/SMS.
- **The channel comes from the lead source.** It is `whatsapp` when `source` is WhatsApp, `sms` otherwise, and `none` when contact is not allowed.
- **Date-only timestamps are UTC midnight.** This applies to values like `"2026-09-20"` in the sample.
- **`lead_id` in paths is the client's external lead ID.** Internal IDs are UUIDs.
- **Re-sending an event with an already-used `event_id` counts as a duplicate, even if the payload differs.** This is the standard semantics for idempotency keys.
- **"Latest analysis" means the newest analysis row.** All analyses are kept for history.
- **Opt-out keywords cover English only.** They match whole sentences only, to avoid false positives.

## Limitations

- Mock messaging only. There is no real WhatsApp/SMS integration and no delivery receipts.
- The worker is a polling worker on Postgres (fine at this scale; it is not a distributed broker).
- Conversations are stored as a snapshot per lead, not as normalized message rows.
- Out-of-order webhook delivery is not reconciled. The newest *processed* event wins (opt-outs stay sticky regardless).
- A worker does not hold an ownership token for its claimed job. If a slow worker finishes after its job was reclaimed, it can overwrite the job's `last_error`/status. It can never create a second analysis (`UNIQUE(job_id)`).
- There is no rate limiting and no webhook HMAC signature. Authentication is the tenant API key.
- There is no row-level security in Postgres. Isolation is enforced in the repository layer.
- LLM classification quality depends on the model, and free-tier model availability can change.
- Render's free tier sleeps when idle (cold start ≈ 1 min), and its free Postgres expires after 30 days.

## Future improvements

- Postgres row-level security as a second isolation layer.
- HMAC-signed webhooks and per-tenant rate limits.
- A real messaging provider, with delivery status webhooks and quiet hours.
- Normalized message history, and ordering by event timestamp.
- A dedicated queue (ARQ/SQS) and metrics/tracing when throughput requires them.
- Multilingual opt-out detection.
