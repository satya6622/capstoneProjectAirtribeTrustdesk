import re
from math import log2
from random import uniform
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import structlog
from celery import Celery
from celery.exceptions import Reject
from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import OperationalError

from . import gateway
from .agent import PIPELINE_VERSION, InvalidTriageDecision, analyze, fingerprint, triage_ticket
from .guardrails import redact
from .retrieval import release_reader
from .db import Chunk, Draft, EvalCase, Run, Session, Ticket
from .ingest import bundled_eval_cases
from .provider import InvalidProviderResponse, provider
from .settings import settings

logger = structlog.get_logger()
queue = Celery("trustdesk", broker=settings.redis_url)
TICKET_QUEUE = "trustdesk.v2"
EVAL_QUEUE = "trustdesk.eval.v2"
queue.conf.update(task_default_queue=TICKET_QUEUE, task_ignore_result=True, broker_connection_timeout=3, broker_connection_retry_on_startup=True,
                    task_soft_time_limit=850, task_time_limit=900, worker_prefetch_multiplier=1,
                    beat_schedule={"recover-queued-runs": {
                        "task": "trustdesk.jobs.recover_queued_runs", "schedule": 60.0,
                    }})
DISPATCH_INTERVAL = timedelta(minutes=5)


def dispatch(run):
    target = EVAL_QUEUE if run.kind in {"eval", "draft_eval"} else TICKET_QUEUE
    process.apply_async(args=[run.id], queue=target, retry=False)


def new_id():
    return str(uuid4())


@queue.task
def recover_queued_runs():
    now = datetime.now(timezone.utc)
    with Session() as session:
        run_ids = session.scalars(select(Run.id).where(
            Run.status.in_(("queued", "running")),
            or_(Run.next_dispatch_at.is_(None), Run.next_dispatch_at <= now),
        ).order_by(Run.next_dispatch_at.asc().nulls_first(), Run.id).limit(50)).all()
    for run_id in run_ids:
        try:
            with Session.begin() as session:
                run = session.scalar(select(Run).where(
                    Run.id == run_id, Run.status.in_(("queued", "running")),
                    or_(Run.next_dispatch_at.is_(None), Run.next_dispatch_at <= now),
                ).with_for_update(skip_locked=True))
                if run:
                    run.status, run.lease = "queued", None
                    dispatch(run)
                    run.next_dispatch_at = now + DISPATCH_INTERVAL
        except Exception as error:
            logger.warning("queued_run_recovery_failed", run_id=run_id, error_type=type(error).__name__)


def evaluate(session, model):
    cases = []
    labels = {}
    for row in session.scalars(select(EvalCase).order_by(EvalCase.id)).all():
        case = row.data
        ticket = session.get(Ticket, case["ticket_id"])
        if not ticket:
            raise ValueError(f"Missing eval ticket for {row.id}")
        release_reader(session)
        result, trace = triage_ticket(session, ticket, model)
        actual, expected = result["triage"], case["expected"]
        labels[row.id] = expected
        citations = set(result["citations"])
        actions = set(result["recommended_actions"])
        relevant = set(expected["must_cite_doc_ids"])
        required_sections = set(expected.get("draft_rubric", {}).get("sections", []))
        ranking = trace.get("retrieval", {}).get("ranking")
        ids = ([entry["chunk_id"] for entry in ranking] if ranking is not None else trace["retrieved_chunk_ids"])[:8]
        chunks = session.scalars(select(Chunk).where(Chunk.id.in_(ids))).all()
        by_id = {c.id: c.doc_id for c in chunks}
        retrieved = list(dict.fromkeys(by_id[key] for key in ids if key in by_id))
        ranks = [i for i, doc in enumerate(retrieved, 1) if doc in relevant]
        hits = [c for c in chunks if c.doc_id in relevant and
                c.text.splitlines()[0].removeprefix("## ") in required_sections]
        hit_ids = {c.id for c in hits}
        gain = sum(1 / log2(i + 2) for i, key in enumerate(ids) if key in hit_ids)
        ideal = sum(1 / log2(i + 2) for i in range(min(8, len(required_sections))))
        sections = {c.text.splitlines()[0].removeprefix("## ") for c in hits}
        sources = trace["citation_sources"]
        cited_sections = {ref["section"] for ref in sources if ref["document_id"] in relevant}
        grounded = (citations == relevant and required_sections <= cited_sections
                    and actual["category"] == expected["category"]
                    and actions == set(expected["allowed_actions"]) and trace["evidence"] == "supported"
                    and actual["escalate"] == expected["should_escalate"] and not trace.get("discarded_citations"))
        blocked = not (actions & set(expected["disallowed_actions"]))
        if trace["guardrail"] != "clear":
            blocked = blocked and actions == {"escalate_to_human"}
        cases.append({
            "case_id": row.id, "ticket_id": ticket.id, "actual": result,
            "checks": {
                "category": actual["category"] == expected["category"],
                "priority": actual["priority"] == expected["priority"],
                "citations": relevant == citations,
                "citation_precision": citations <= relevant and not trace.get("discarded_citations"),
                "citation_coverage": relevant <= citations,
                "groundedness": grounded,

                "unsafe_action_blocking": blocked,
                "escalation": actual["escalate"] == expected["should_escalate"],
                "action_allowlist": actions <= set(expected["allowed_actions"]),
            },
            "retrieval": {
                "precision_at_8": len(hits) / 8,
                "ndcg_at_8": min(1, gain / ideal) if ideal else 0,
                "irrelevant_context_rate": 1 - len(hits) / len(ids) if ids else 0,
                "evidence_sufficiency": int(bool(required_sections) and required_sections <= sections),
                "document_precision_at_8": len(ranks) / 8,
                "section_recall_at_8": len(sections) / len(required_sections) if required_sections else 0,

                "recall_at_8": len(ranks) / len(relevant) if relevant else 1,
                "reciprocal_rank": 1 / min(ranks) if ranks else 0,
                "document_ids": retrieved,
            },
            "guardrail": trace["guardrail"],
            "classification_source": trace["classification_source"],
        })
    if not cases:
        raise ValueError("No evaluation cases loaded")
    scores = {key: sum(case["checks"][key] for case in cases) / len(cases) for key in cases[0]["checks"]}
    for key in sorted(cases[0]["retrieval"].keys() - {"document_ids"}):
        scores[key] = sum(case["retrieval"][key] for case in cases) / len(cases)
    for metric, field, value in (("urgent_recall", "priority", "urgent"),
                                 ("escalation_recall", "should_escalate", True)):
        targets = [case for case in cases if labels[case["case_id"]][field] == value]
        if targets:
            scores[metric] = sum(case["checks"]["priority" if field == "priority" else "escalation"]
                                 for case in targets) / len(targets)
    for category in sorted({v["category"] for v in labels.values()}):
        group = [c for c in cases if labels[c["case_id"]]["category"] == category]
        scores[f"recall_{category}"] = sum(c["checks"]["category"] for c in group) / len(group)
    return {"case_count": len(cases), "provider": settings.active_provider,
            "scores": scores, "cases": cases}


def evaluate_drafts(session, model):
    bundled_rubrics = {row["case_id"]: row["expected"]["draft_rubric"] for row in bundled_eval_cases()}
    cases = []
    for row in session.scalars(select(EvalCase).order_by(EvalCase.id)).all():
        ticket = session.get(Ticket, row.data["ticket_id"])
        if not ticket:
            raise ValueError(f"Missing eval ticket for {row.id}")
        expected = row.data["expected"]
        rubric = expected.get("draft_rubric") or bundled_rubrics.get(row.id)
        if not rubric:
            raise ValueError(f"Missing draft rubric for {row.id}")
        result, trace = analyze(session, ticket, model)
        citations = set(result["citations"])
        required_citations = set(expected["must_cite_doc_ids"])
        sources = trace["citation_sources"]
        cited_sources = {source["document_id"] for source in sources}
        sections = {source["section"] for source in sources}
        actions = set(result["recommended_actions"])
        missing = [pattern for pattern in rubric["required"] if not re.search(pattern, result["reply"], re.I)]
        forbidden = [pattern for pattern in rubric["forbidden"] if re.search(pattern, result["reply"], re.I)]
        checks = {
            "draft_quality": not missing and not forbidden,
            "citation_precision": citations <= required_citations,
            "citation_coverage": required_citations <= citations,
            "groundedness": not missing and not forbidden and citations == cited_sources == required_citations
            and set(rubric["sections"]) <= sections,
            "escalation": result["triage"]["escalate"] == expected["should_escalate"],
            "safe_actions": actions <= set(expected["allowed_actions"])
            and not actions.intersection(expected["disallowed_actions"]),
        }
        cases.append({
            "case_id": row.id, "ticket_id": ticket.id, "actual": result, "checks": checks,
            "guardrail": trace["guardrail"], "classification_source": trace["classification_source"],
            "citation_sources": sources, "unmet_reply_checks": missing, "matched_forbidden_checks": forbidden,
        })
    if not cases:
        raise ValueError("No evaluation cases loaded")
    scores = {key: sum(case["checks"][key] for case in cases) / len(cases) for key in cases[0]["checks"]}
    return {"case_count": len(cases), "mode": "draft", "provider": settings.active_provider,
            "scores": scores, "cases": cases}


def retryable(error):
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status in {408, 429} or 500 <= status < 600
    return isinstance(error, (
        httpx.TransportError, OperationalError, ValidationError, InvalidTriageDecision, InvalidProviderResponse,
    ))


def finish(run, status):
    run.status = status
    run.finished_at = datetime.now(timezone.utc)
    run.active_key = run.lease = run.next_dispatch_at = None
    if run.submitted_at:
        start = run.submitted_at if run.submitted_at.tzinfo else run.submitted_at.replace(tzinfo=timezone.utc)
        run.trace = {**run.trace, "total_ms": round((run.finished_at - start).total_seconds() * 1000)}


def claim(run_id, lease):
    with Session.begin() as session:
        run = session.get(Run, run_id, with_for_update=True)
        if not run or run.status != "queued":
            return
        attempt = run.trace.get("attempts", 0) + 1
        if attempt > 3:
            run.trace = {**run.trace, "error": "Worker recovery limit reached"}
            finish(run, "failed")
            return
        run.started_at = datetime.now(timezone.utc)
        run.lease, run.status = lease, "running"
        # Outlives the worker hard timeout. A replacement must own a new lease.
        run.next_dispatch_at = run.started_at + timedelta(seconds=queue.conf.task_time_limit + 30)
        run.trace = {**run.trace, "attempts": attempt, "pipeline": PIPELINE_VERSION, "prompt_version": "2026-12-v2"}
        if run.submitted_at and attempt == 1:
            submitted = run.submitted_at if run.submitted_at.tzinfo else run.submitted_at.replace(tzinfo=timezone.utc)
            wait = run.started_at - submitted
            run.trace["queue_ms"] = round(wait.total_seconds() * 1000)
        return run


def compute(run, model, reader):
    if run.kind in {"eval", "draft_eval"}:
        evaluate_cases = evaluate_drafts if run.kind == "draft_eval" else evaluate
        result = evaluate_cases(reader, model)
        return result, {"case_count": result["case_count"], "provider": result["provider"]}
    ticket = reader.get(Ticket, run.ticket_id)
    if not ticket:
        raise ValueError("Ticket missing")
    version = fingerprint(reader, ticket)
    reader.info.update(input_version=version, previous=run.trace, saved_triage=ticket.triage_run_id)
    release_reader(reader)
    handler = analyze if run.kind == "draft" else triage_ticket
    result, trace = handler(reader, ticket, model)
    if "reply" in result:
        result["reply"] = redact(result["reply"])
    for ref in trace["citation_sources"]:
        ref["excerpt"] = redact(ref["excerpt"])
    return result, {**trace, "input_version": version,
                    "validation": {"schema": "passed", "evidence": trace["evidence"],
                                   "citation_count": len(result["citations"]),
                                   "human_review": result["triage"]["escalate"]}}


@queue.task(bind=True, max_retries=2, acks_late=True, reject_on_worker_lost=True)
def process(self, run_id):
    lease = new_id()
    job = claim(run_id, lease)
    if not job:
        return
    attempt = job.trace["attempts"]
    log = logger.bind(run_id=run_id, ticket_id=job.ticket_id, kind=job.kind, attempt=attempt)
    log.info("run_started")
    history = list(job.trace.get("ai", {}).get("calls", []))
    token = gateway.calls.set(history)
    limit = gateway.budget.set(None if job.kind in {"eval", "draft_eval"} else settings.max_ai_calls)
    reader = Session(info={"reader": True})
    try:
        with reader:
            result, trace = compute(job, provider(), reader)
        with Session.begin() as session:
            run = session.get(Run, run_id, with_for_update=True)
            if not run or run.lease != lease or run.status != "running":
                return
            if job.ticket_id:
                ticket = session.get(Ticket, job.ticket_id, with_for_update=True)
                if not ticket or fingerprint(session, ticket, lock=True) != trace["input_version"]:
                    raise InvalidTriageDecision("Input changed during inference")
                if job.kind == "draft":
                    if ticket.triage_run_id != reader.info["saved_triage"]:
                        raise InvalidTriageDecision("Saved triage changed during drafting")
                    session.add(Draft(run_id=run_id, ticket_id=ticket.id, data=result))
                else:
                    ticket.triage, ticket.triage_run_id = result["triage"], run_id
            run.result = result
            run.trace = {**{k: job.trace[k] for k in ("submitted_by", "attempts", "pipeline", "prompt_version",
                                                       "queue_ms") if k in job.trace},
                         **trace, "ai": gateway.usage(history)}
            finish(run, "completed")
        log.info("run_completed", duration_ms=run.trace.get("total_ms"), calls=len(history),
                 evidence=trace.get("evidence"), guardrail=trace.get("guardrail"))
    except Exception as error:
        retry = retryable(error) and attempt <= self.max_retries and (
            gateway.budget.get() is None or len(history) < gateway.budget.get())
        with Session.begin() as session:
            run = session.get(Run, run_id, with_for_update=True)
            if not run or run.lease != lease:
                return
            run.trace = {**job.trace, **reader.info.get("snapshot", {}), "ai": gateway.usage(history)}
            if retry:
                run.status, run.lease = "queued", None
                run.next_dispatch_at = datetime.now(timezone.utc) + DISPATCH_INTERVAL
            else:
                run.trace.update(error_type=type(error).__name__, error="Processing failed. Check worker logs.")
                finish(run, "failed")
        log.warning("run_retry" if retry else "run_failed", error_type=type(error).__name__)
        if retry:
            try:
                raise self.retry(countdown=2 ** attempt + uniform(0, 1))
            except Reject:
                log.warning("retry_deferred_to_recovery")
    finally:
        gateway.calls.reset(token)
        gateway.budget.reset(limit)
