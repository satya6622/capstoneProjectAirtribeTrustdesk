# TrustDesk execution and operations

## Request and job lifecycle

1. Sign in and submit a ticket ID to `POST /tickets/{ticket_id}/triage`. Authentication, ticket scope and both address and actor quotas apply. The API persists a queued run before dispatching its ID to Redis. The HTTP response is 202. Poll `GET /agent-runs/{run_id}` for the result.
2. Reuse the same `Idempotency-Key` header (8–128 characters) on retries of a logical request. The key is scoped to actor and operation. Replaying it returns its existing run. Reusing it on another ticket returns 409. Without a key, overlapping submissions of the same kind for the same ticket share the active run. A conflicting explicit key returns 409. Use a new key for a deliberate fresh run after completion.
3. Celery claims a lease, loads the case and fingerprints the ticket, customer, linked order, policy metadata and retrieval configuration. No row lock is held across model calls. The final transaction checks the lease and fingerprint again before publishing. Drafts also verify the saved triage run ID. Stale results are discarded and retried within the run budget.
4. Beat checks every minute for overdue queued jobs and expired running leases. The fixed running lease lasts 930 seconds, just beyond the worker hard timeout. Recovery replaces the lease, fencing out the previous worker. Delivery and provider execution can repeat after a crash. The database guards result publication. Run only one Beat scheduler when scaling workers. Compose consumes both versioned queues. Use separate workers with `-Q trustdesk.v2` and `-Q trustdesk.eval.v2` to reserve capacity for ticket requests. Standalone workers that should consume both queues need `-Q trustdesk.v2,trustdesk.eval.v2`.
5. Every completed run stores the result, validation summary, provenance and provider call history. The dashboard shows timing, retrieval mode, model, tokens, reported cost and reason for human review. Missing provider usage remains unknown. Costs and token totals can be partial on failures. The complete flags distinguish partial totals.

## Triage

The worker screens normalized input, masks known identifiers and detected private fields and selects allowed case facts. Injection, verification bypass, secret disclosure and recognized safety scenarios use local rules and trusted keyword evidence. They bypass external AI calls.

For routine requests the masked message supplies the semantic query. Local domain hints supply disjunctive English full-text terms. PostgreSQL retrieves trusted allowlisted sections using cosine distance and full-text rank. It filters incompatible vectors. Embedding failure falls back to keyword search and records the reason. SQLite is a lexical test fallback.

The default cutoffs are 0.65 maximum cosine distance and 0.01 minimum keyword rank. These are provisional starting values. Each branch can supply 30 candidates. Reciprocal rank fusion uses constant 60. A bounded heading bonus reranks the fused results by default. Set the bonus to zero for plain fusion. Optional MiniLM reranking replaces the heading bonus.

Up to eight whole sections fit into a conservative serialized byte budget for byte-based tokenizers. Configure the primary and fallback context limits to match deployment. The gateway reserves 512 completion tokens plus framing overhead and checks the serialized chat request. This estimate can reject inputs that would fit with an exact tokenizer.

A single structured decision call receives the bounded evidence keyed by chunk ID. Strict Pydantic validation, citation membership, expected document and section checks, required clauses, linked facts, action allowlisting and escalation rules constrain the published result. Unsupported cases, refusals, oversized cases and insufficient evidence route to human review. Invalid provider output can retry and ultimately fail. A refusal does not trigger an alternate chat model. Grounding is a rule-based check for the supported scenarios.

## Draft and approval

The draft endpoint reuses the saved triage only when its input fingerprint matches. It verifies trusted chunk IDs, text hashes and required clauses. Missing evidence triggers fresh retrieval. Without valid triage, the worker classifies through the configured model or demo rules. Business logic renders the reply. One conditional structured review covers evidence support, greeting and the manual refund recommendation. The draft never sends a customer message.

A refund review is a separate pending action. The backend checks eligibility, associates the current triage recommendation when available, requires manager approval and revalidates before execution. A manual review remains possible on eligible tickets without saved triage. Execution records a review case for payment operations. It never changes a payment. Carrier and replacement recommendations do not execute tools.

## Configuration and deployment

Keep the default demo roles only for a shared demo. To replace them, supply `ACCOUNTS` as a JSON object keyed by username in a protected environment file. Each value needs `role` (agent or manager), `password_hash` (Argon2) and, for agents, a `customer_ids` array. Generate a hash locally with `python -c 'from argon2 import PasswordHasher; import getpass; print(PasswordHasher().hash(getpass.getpass()))'`. Use literal single quotes around the JSON in a Compose env file. Configure at least one manager. Named agents see assigned customers and their own unlinked tickets. Managers can access all tickets and evaluations. Restart services when changing account configuration.

Set `MINIMIZE_TICKET_STORAGE=true` to mask new manually entered ticket subjects and bodies before storage. This does not rewrite historical tickets, seeded records, backups or linked customer/order data. Restrict database access and apply storage encryption and retention controls at deployment.

The process-local circuit breaker opens after five transient failures per endpoint/model for 30 seconds. The normal fallback is another OpenRouter model. An independent OpenAI-compatible chat endpoint requires an approved HTTPS `BACKUP_CHAT_URL`, separate `BACKUP_CHAT_KEY` and compatible `OPENROUTER_BACKUP_MODEL`. Enabling this sends masked case data to that endpoint on eligible failures. No independent endpoint is configured by default. The normal ticket run budget is seven outbound requests across persisted attempts. Evaluation batches are exempt.

For an existing Compose installation, drain active work before upgrading. Revision 0005 adds nullable run and ticket fields and unique indexes. Build the images, apply the migration once and restart application services without reseeding the database.

```sh
docker compose build api worker frontend init
docker compose run --rm --no-deps api alembic upgrade head
docker compose up -d --no-deps api worker frontend
```

For a fresh installation use the README Compose setup. Existing historical runs remain available. Legacy triage results without a verifiable fingerprint require fresh classification for drafting.

## Verification

- `python -m pytest -q` exercises the SQLite and mocked-provider suite.
- `python tests/integration_stack.py` starts disposable PostgreSQL/pgvector and Redis containers with a real Celery test worker and a stubbed provider. It verifies migrations, concurrent submissions, replay, hybrid ranking, keyword degradation, usage and persistence.
- See [evaluation metrics](EVALUATION_REPORT.md) for retrieval, draft and triage benchmarks.
