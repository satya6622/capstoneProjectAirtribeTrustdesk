from datetime import datetime, timedelta, timezone
from typing import Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .agent import context, refund_arguments
from .db import Action, Run, Session, Ticket, Tool
from .guardrails import redact, screen
from .ingest import ingest_documents, logger as ingest_logger
from .jobs import new_id, process
from .provider import embedding_provider
from .retrieval import search
from .settings import settings

app = FastAPI(title="TrustDesk")
limiter = Limiter(key_func=get_remote_address, storage_uri="memory://" if settings.eager_jobs else settings.redis_url)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
bearer = HTTPBearer(auto_error=False)
hasher = PasswordHasher()
passwords = {role: hasher.hash(password) for role, password in (
    ("agent", settings.agent_password), ("manager", settings.manager_password),
)}


class Login(BaseModel):
    role: Literal["agent", "manager"]
    password: str = Field(min_length=1, max_length=256)


class ActionRequest(BaseModel):
    ticket_id: str = Field(max_length=80)
    idempotency_key: str = Field(min_length=8, max_length=128)


class TicketCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=10000)


class Approval(BaseModel):
    decision: Literal["approve", "reject"]


def authenticate(auth: HTTPAuthorizationCredentials | None = Depends(bearer)):
    try:
        claims = jwt.decode(auth.credentials if auth else "", settings.jwt_secret, algorithms=["HS256"],
                            audience="trustdesk", options={"require": ["exp", "sub"]})
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Sign in required") from None
    if claims["sub"] not in passwords:
        raise HTTPException(401, "Invalid account")
    return claims["sub"]


def manager(role=Depends(authenticate)):
    if role != "manager":
        raise HTTPException(403, "Manager access required")
    return role


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/auth/login")
@limiter.limit("12/minute")
def login(request: Request, credentials: Login):
    try:
        hasher.verify(passwords[credentials.role], credentials.password)
    except VerificationError:
        raise HTTPException(401, "Invalid credentials") from None
    expires = datetime.now(timezone.utc) + timedelta(hours=4)
    return {"token": jwt.encode({"sub": credentials.role, "aud": "trustdesk", "exp": expires},
                                settings.jwt_secret, algorithm="HS256")}


def get_ticket(session, ticket_id):
    ticket = session.get(Ticket, ticket_id)
    if not ticket:
        raise HTTPException(404, "Ticket not found")
    return ticket


def ticket_data(ticket):
    return {**ticket.data, "subject": redact(ticket.data["subject"]), "body": redact(ticket.data["body"]),
            "triage": ticket.triage}


def action_data(action):
    return {key: getattr(action, key) for key in (
        "id", "ticket_id", "tool", "status", "arguments", "approval", "result",
    )}


def run_data(run):
    return {key: getattr(run, key) for key in ("id", "ticket_id", "kind", "status", "trace", "result")}


@app.get("/tickets", dependencies=[Depends(authenticate)])
def tickets():
    with Session() as session:
        return [ticket_data(ticket) for ticket in session.scalars(select(Ticket).order_by(Ticket.id))]


@app.post("/tickets", status_code=201, dependencies=[Depends(authenticate)])
def create_ticket(payload: TicketCreate):
    ticket_id = f"tkt_{new_id()}"
    ticket = Ticket(id=ticket_id, data={
        **payload.model_dump(),
        "ticket_id": ticket_id,
        "channel": "manual",
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    with Session.begin() as session:
        session.add(ticket)
        result = ticket_data(ticket)
    return result


@app.get("/tickets/{ticket_id}", dependencies=[Depends(authenticate)])
def ticket_detail(ticket_id: str):
    with Session() as session:
        ticket = get_ticket(session, ticket_id)
        customer, order = context(session, ticket)
        runs = session.scalars(select(Run).where(Run.ticket_id == ticket_id)).all()
        actions = session.scalars(select(Action).where(Action.ticket_id == ticket_id)).all()
        return {**ticket_data(ticket),
                "customer": {key: customer[key] for key in ("customer_id", "tier", "verified") if key in customer},
                "order": {key: value for key, value in order.items() if key != "tracking_number"},
                "runs": [run_data(run) for run in runs], "actions": [action_data(action) for action in actions]}


def submit(kind, ticket_id=None):
    with Session.begin() as session:
        if ticket_id:
            get_ticket(session, ticket_id)
        run = Run(id=new_id(), ticket_id=ticket_id, kind=kind, status="queued", trace={})
        session.add(run)
    try:
        if settings.eager_jobs:
            process(run.id)
        else:
            process.apply_async(args=[run.id], retry=False)
    except Exception:
        with Session.begin() as session:
            stored = session.get(Run, run.id, with_for_update=True)
            if stored.status == "queued":
                stored.status = "failed"
                stored.trace = {"error": "Job queue unavailable"}
        raise HTTPException(503, "Job queue unavailable") from None
    return run_data(run)


@app.post("/tickets/{ticket_id}/triage", status_code=202, dependencies=[Depends(authenticate)])
@limiter.limit("30/minute")
def triage(request: Request, ticket_id: str):
    return submit("triage", ticket_id)


@app.post("/tickets/{ticket_id}/draft-reply", status_code=202, dependencies=[Depends(authenticate)])
@limiter.limit("30/minute")
def draft(request: Request, ticket_id: str):
    return submit("draft", ticket_id)


@app.post("/eval-runs", status_code=202, dependencies=[Depends(authenticate)])
@limiter.limit("5/minute")
def eval_run(request: Request):
    return submit("eval")


@app.get("/eval-runs/{run_id}", dependencies=[Depends(authenticate)])
@app.get("/agent-runs/{run_id}", dependencies=[Depends(authenticate)])
def get_run(run_id: str):
    with Session() as session:
        run = session.get(Run, run_id)
        if not run:
            raise HTTPException(404, "Run not found")
        return run_data(run)


@app.get("/documents/search", dependencies=[Depends(authenticate)])
def search_documents(q: str = Query(min_length=2, max_length=200)):
    if screen(q) != "clear":
        return []
    with Session() as session:
        chunks = search(session, redact(q), embedding_provider())
        return [{"id": chunk.doc_id, "chunk_id": chunk.id} for chunk in chunks]


@app.post("/documents/ingest", dependencies=[Depends(manager)])
@limiter.limit("3/minute")
def ingest(request: Request):
    ingest_logger.info("Policy ingestion requested (provider: %s)", settings.active_provider)
    try:
        model = embedding_provider()
        print("model", model)
        print("model embed", model.embed)
        with Session.begin() as session:
            ingest_documents(session, model.embed if model else None)
    except Exception as exc:
        ingest_logger.error("Policy ingestion did not complete (%s)", type(exc).__name__)
        raise
    ingest_logger.info("Policy ingestion committed to the database")
    return {"status": "completed"}


@app.post("/tool-actions", status_code=201, dependencies=[Depends(authenticate)])
def create_action(body: ActionRequest):
    try:
        with Session.begin() as session:
            existing = session.scalar(select(Action).where(Action.idempotency_key == body.idempotency_key))
            if existing:
                if existing.ticket_id != body.ticket_id:
                    raise HTTPException(409, "Idempotency key already used")
                return action_data(existing)
            ticket = get_ticket(session, body.ticket_id)
            _, order = context(session, ticket)
            arguments = refund_arguments(ticket, order)
            tool = "start_refund_review"
            if not arguments or not session.get(Tool, tool):
                raise HTTPException(422, "Linked order and ticket are ineligible for refund review")
            action = Action(id=new_id(), idempotency_key=body.idempotency_key, ticket_id=ticket.id,
                            order_id=ticket.order_id, tool=tool, arguments=arguments, status="pending")
            session.add(action)
            return action_data(action)
    except IntegrityError:
        with Session() as session:
            existing = session.scalar(select(Action).where(Action.idempotency_key == body.idempotency_key))
            if existing and existing.ticket_id == body.ticket_id:
                return action_data(existing)
        raise HTTPException(409, "An action already exists for the order or key") from None


def locked_action(session, action_id):
    action = session.get(Action, action_id, with_for_update=True)
    if not action:
        raise HTTPException(404, "Action not found")
    return action


@app.post("/tool-actions/{action_id}/approve")
def approve(action_id: str, body: Approval, role=Depends(manager)):
    with Session.begin() as session:
        action = locked_action(session, action_id)
        if action.approval and action.approval["decision"] == body.decision:
            return action_data(action)
        if action.status != "pending":
            raise HTTPException(409, "Approval decision already recorded")
        action.status = "approved" if body.decision == "approve" else "rejected"
        action.approval = {"decision": body.decision, "by": role, "at": datetime.now(timezone.utc).isoformat()}
        return action_data(action)


@app.post("/tool-actions/{action_id}/execute", dependencies=[Depends(manager)])
def execute(action_id: str):
    with Session.begin() as session:
        action = locked_action(session, action_id)
        if action.status == "executed":
            return action_data(action)
        if action.status != "approved" or action.approval["decision"] != "approve":
            raise HTTPException(409, "Explicit approval required")
        ticket = get_ticket(session, action.ticket_id)
        _, order = context(session, ticket)
        if action.tool != "start_refund_review" or refund_arguments(ticket, order) != action.arguments:
            raise HTTPException(409, "Action is no longer eligible")
        action.result = {"review_id": f"review_{action.id}", "status": "awaiting_payment_operations",
                         "order_id": action.order_id, "payment_changed": False}
        action.status = "executed"
        return action_data(action)
