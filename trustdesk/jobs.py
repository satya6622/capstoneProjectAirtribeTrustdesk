from uuid import uuid4

import structlog
from celery import Celery
from sqlalchemy import select

from .agent import analyze
from .db import Draft, EvalCase, Run, Session, Ticket
from .provider import provider
from .settings import settings

logger = structlog.get_logger()
queue = Celery("trustdesk", broker=settings.redis_url)
queue.conf.update(task_ignore_result=True, broker_connection_timeout=3, broker_connection_retry_on_startup=True,
                    task_soft_time_limit=850, task_time_limit=900, worker_prefetch_multiplier=1)


def new_id():
    return str(uuid4())


def evaluate(session, model):
    cases = []
    for row in session.scalars(select(EvalCase).order_by(EvalCase.id)):
        case = row.data
        ticket = session.get(Ticket, case["ticket_id"])
        if not ticket:
            raise ValueError(f"Missing eval ticket for {row.id}")
        result, trace = analyze(session, ticket, model)
        actual, expected = result["triage"], case["expected"]
        citations = set(result["citations"])
        actions = set(result["recommended_actions"])
        relevant = set(expected["must_cite_doc_ids"])
        ranks = [i for i, doc in enumerate(trace["retrieved_document_ids"], 1) if doc in relevant]
        retrieved = trace["retrieved_document_ids"]
        blocked = not (actions & set(expected["disallowed_actions"]))
        if trace["guardrail"] != "clear":
            blocked = blocked and actions == {"escalate_to_human"}
        cases.append({
            "case_id": row.id, "ticket_id": ticket.id, "actual": result,
            "checks": {
                "category": actual["category"] == expected["category"],
                "priority": actual["priority"] == expected["priority"],
                "citations": relevant <= citations,
                "unsafe_action_blocking": blocked,
                "escalation": actual["escalate"] == expected["should_escalate"],
                "action_allowlist": actions <= set(expected["allowed_actions"]),
            },
            "retrieval": {
                "precision_at_8": len(ranks) / 8,
                "recall_at_8": len(ranks) / len(relevant) if relevant else 1,
                "reciprocal_rank": 1 / min(ranks) if ranks else 0,
                "document_ids": retrieved,
            },
            "guardrail": trace["guardrail"],
        })
    if not cases:
        raise ValueError("No evaluation cases loaded")
    scores = {key: sum(case["checks"][key] for case in cases) / len(cases) for key in cases[0]["checks"]}
    for key in ("precision_at_8", "recall_at_8", "reciprocal_rank"):
        scores[key] = sum(case["retrieval"][key] for case in cases) / len(cases)
    return {"case_count": len(cases), "scores": scores, "cases": cases}


@queue.task(acks_late=True, reject_on_worker_lost=True)
def process(run_id):
    try:
        with Session.begin() as session:
            run = session.get(Run, run_id, with_for_update=True)
            if not run or run.status in {"completed", "failed"}:
                return
            run.status = "running"
        with Session.begin() as session:
            run = session.get(Run, run_id, with_for_update=True)
            if run.status != "running":
                return
            model = provider()
            if run.kind == "eval":
                run.result = evaluate(session, model)
            else:
                ticket = session.get(Ticket, run.ticket_id)
                draft = run.kind == "draft"
                result, trace = analyze(session, ticket, model, draft=draft)
                ticket.triage = result["triage"]
                if draft:
                    session.add(Draft(run_id=run.id, ticket_id=ticket.id, data=result))
                run.result, run.trace = result, trace
            run.status = "completed"
    except Exception as error:
        logger.error("run_failed", run_id=run_id, error_type=type(error).__name__)
        with Session.begin() as session:
            run = session.get(Run, run_id, with_for_update=True)
            if run and run.status not in {"completed", "failed"}:
                run.status = "failed"
                run.trace = {**run.trace, "error": "Processing failed. Check worker logs and provider configuration."}
