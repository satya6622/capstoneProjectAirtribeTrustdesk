import structlog
from hashlib import sha256
from datetime import datetime, timedelta, timezone
from typing import Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .agent import context, fingerprint, mask_identifiers, refund_arguments
from .db import Action, Customer, Order, Run, Session, Ticket, Tool
from .guardrails import redact, screen
from .ingest import ingest_documents
from .jobs import DISPATCH_INTERVAL, dispatch, new_id, process
from .provider import provider
from .retrieval import search
from .settings import settings

app = FastAPI(title="TrustDesk")
triage_logger = structlog.get_logger()
limiter = Limiter(key_func=get_remote_address, storage_uri="memory://" if settings.eager_jobs else settings.redis_url)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
bearer = HTTPBearer(auto_error=False)
hasher = PasswordHasher()
passwords = {role: hasher.hash(password) for role, password in (
    ("agent", settings.agent_password), ("manager", settings.manager_password),
)}


class Login(BaseModel):
    username: str | None = Field(default=None, max_length=80)
    role: Literal["agent", "manager"]
    password: str = Field(min_length=1, max_length=256)


class ActionRequest(BaseModel):
    ticket_id: str = Field(max_length=80)
    idempotency_key: str = Field(min_length=8, max_length=128)


class TicketCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=10000)
    customer_id: str | None = Field(default=None, min_length=1, max_length=80)
    order_id: str | None = Field(default=None, min_length=1, max_length=80)


class Approval(BaseModel):
    decision: Literal["approve", "reject"]


def role_of(user):
    return settings.accounts.get(user, {}).get("role") if settings.accounts else user


def authenticate(request: Request, auth: HTTPAuthorizationCredentials | None = Depends(bearer)):
    try:
        claims = jwt.decode(auth.credentials if auth else "", settings.jwt_secret, algorithms=["HS256"],
                            audience="trustdesk", options={"require": ["exp", "sub"]})
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Sign in required") from None
    if role_of(claims["sub"]) not in passwords or claims.get("role", None if settings.accounts else claims["sub"]) != role_of(claims["sub"]):
        raise HTTPException(401, "Invalid account")
    request.state.actor = claims["sub"]
    return claims["sub"]


def manager(role=Depends(authenticate)):
    if role_of(role) != "manager":
        raise HTTPException(403, "Manager access required")
    return role


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/auth/login")
@limiter.limit("12/minute")
def login(request: Request, credentials: Login):
    user = credentials.username if settings.accounts else credentials.role
    digest = (settings.accounts.get(user, {}).get("password_hash") if settings.accounts else passwords[user])
    try:
        if not digest or role_of(user) != credentials.role:
            raise HTTPException(401, "Invalid credentials")
        hasher.verify(digest, credentials.password)
    except (VerificationError, ValueError):
        raise HTTPException(401, "Invalid credentials") from None
    expires = datetime.now(timezone.utc) + timedelta(hours=4)
    return {"token": jwt.encode({"sub": user, "role": credentials.role, "aud": "trustdesk", "exp": expires},
                                settings.jwt_secret, algorithm="HS256")}


def visible(actor, ticket):
    if not settings.accounts or role_of(actor) == "manager":
        return True
    customers = settings.accounts[actor].get("customer_ids", [])
    return (ticket.customer_id in customers if ticket.customer_id else ticket.owner == actor)


def get_ticket(session, ticket_id, actor):
    ticket = session.get(Ticket, ticket_id)
    if not ticket or not visible(actor, ticket):
        raise HTTPException(404, "Ticket not found")
    return ticket


def ticket_data(ticket):
    return {**ticket.data, "subject": redact(ticket.data["subject"]), "body": redact(ticket.data["body"]),
            "triage": ticket.triage, "triage_run_id": ticket.triage_run_id}


def action_data(action):
    return {key: getattr(action, key) for key in (
        "id", "ticket_id", "tool", "status", "arguments", "approval", "result",
    )}


def run_data(run):
    return {key: getattr(run, key) for key in ("id", "ticket_id", "kind", "status", "trace", "result")}


@app.get("/tickets", dependencies=[Depends(authenticate)])
def tickets(actor=Depends(authenticate)):
    query = select(Ticket).order_by(Ticket.id)
    if settings.accounts and role_of(actor) != "manager":
        query = query.where(Ticket.customer_id.in_(settings.accounts[actor].get("customer_ids", [])) |
                            (Ticket.customer_id.is_(None) & (Ticket.owner == actor)))
    with Session() as session:
        return [ticket_data(ticket) for ticket in session.scalars(query)]


@app.post("/tickets", status_code=201, dependencies=[Depends(authenticate)])
def create_ticket(payload: TicketCreate, actor=Depends(authenticate)):
    if (settings.accounts and role_of(actor) != "manager" and payload.customer_id
            and payload.customer_id not in settings.accounts[actor].get("customer_ids", [])):
        raise HTTPException(403, "Customer access required")
    ticket_id = f"tkt_{new_id()}"
    with Session.begin() as session:
        if payload.customer_id and not session.get(Customer, payload.customer_id):
            raise HTTPException(422, "Unknown customer")
        if payload.order_id:
            order = session.get(Order, payload.order_id)
            if not order or order.customer_id != payload.customer_id:
                raise HTTPException(422, "Order must belong to the linked customer")
        ticket = Ticket(id=ticket_id, owner=actor, customer_id=payload.customer_id, order_id=payload.order_id, data={
            **payload.model_dump(exclude_none=True),
            "ticket_id": ticket_id,
            "channel": "manual",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        if settings.minimize_ticket_storage:
            customer, order = context(session, ticket)
            for field in ("subject", "body"):
                ticket.data[field] = mask_identifiers(ticket.data[field], ticket, customer, order)
        session.add(ticket)
        result = ticket_data(ticket)
    return result


@app.get("/tickets/{ticket_id}", dependencies=[Depends(authenticate)])
def ticket_detail(ticket_id: str, actor=Depends(authenticate)):
    with Session() as session:
        ticket = get_ticket(session, ticket_id, actor)
        customer, order = context(session, ticket)
        runs = session.scalars(select(Run).where(Run.ticket_id == ticket_id)).all()
        actions = session.scalars(select(Action).where(Action.ticket_id == ticket_id)).all()
        return {**ticket_data(ticket),
                "customer": {key: customer[key] for key in ("customer_id", "tier", "verified") if key in customer},
                "order": {key: value for key, value in order.items() if key != "tracking_number"},
                "runs": [run_data(run) for run in runs], "actions": [action_data(action) for action in actions]}


def submit(kind, actor, ticket_id=None, key=None):
    request_key = sha256(f"{actor}\0{kind}\0{key}".encode()).hexdigest() if key else None
    active = f"{kind}:{ticket_id}" if ticket_id else None
    now = datetime.now(timezone.utc)
    with Session.begin() as session:
        if ticket_id:
            get_ticket(session, ticket_id, actor)
        run = Run(id=new_id(), ticket_id=ticket_id, kind=kind, status="queued",
                  trace={"submitted_by": actor}, request_key=request_key, active_key=active,
                  submitted_at=now, next_dispatch_at=now + DISPATCH_INTERVAL)
        try:
            with session.begin_nested():
                session.add(run)
                session.flush()
        except IntegrityError:
            existing = session.scalar(select(Run).where(Run.request_key == request_key)) if key else None
            if existing and existing.ticket_id != ticket_id:
                raise HTTPException(409, "Idempotency key already used") from None
            if not existing and active:
                existing = session.scalar(select(Run).where(Run.active_key == active))
                if existing and key and request_key != existing.request_key:
                    raise HTTPException(409, "Another request is active for this ticket") from None
            if existing:
                return run_data(existing)
            raise
    triage_logger.info("run_submitted", kind=kind, ticket_id=ticket_id, run_id=run.id)
    try:
        if settings.eager_jobs:
            process.apply(args=[run.id])
        else:
            dispatch(run)
    except Exception:
        if kind == "triage":
            triage_logger.error("dispatch_failed", ticket_id=ticket_id, run_id=run.id)
        with Session.begin() as session:
            stored = session.get(Run, run.id, with_for_update=True)
            if stored.status == "queued":
                stored.status = "failed"
                stored.active_key = None
                stored.finished_at = datetime.now(timezone.utc)
                stored.trace = {"error": "Job queue unavailable"}
        raise HTTPException(503, "Job queue unavailable") from None
    return run_data(run)


class RunResponse(BaseModel):
    id: str
    ticket_id: str | None
    kind: Literal["triage", "draft", "eval", "draft_eval"]
    status: Literal["queued", "running", "failed", "completed"]
    trace: dict
    result: dict | None


def actor_key(request: Request):
    return getattr(request.state, "actor", get_remote_address(request))


@app.post("/tickets/{ticket_id}/triage", response_model=RunResponse, status_code=202, dependencies=[Depends(authenticate)])
@limiter.limit("30/minute")
@limiter.limit("20/minute", key_func=actor_key)
def triage(request: Request, ticket_id: str = Path(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$"),
          key: str | None = Header(default=None, alias="Idempotency-Key", min_length=8, max_length=128)):
    return submit("triage", request.state.actor, ticket_id, key)


@app.post("/tickets/{ticket_id}/draft-reply", status_code=202, dependencies=[Depends(authenticate)])
@limiter.limit("30/minute")
@limiter.limit("20/minute", key_func=actor_key)
def draft(request: Request, ticket_id: str = Path(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$"),
          key: str | None = Header(default=None, alias="Idempotency-Key", min_length=8, max_length=128)):
    return submit("draft", request.state.actor, ticket_id, key)


@app.post("/eval-runs", status_code=202, dependencies=[Depends(authenticate)])
@limiter.limit("5/minute")
def eval_run(request: Request, mode: Literal["triage", "draft"] = "triage"):
    if settings.accounts and role_of(request.state.actor) != "manager":
        raise HTTPException(403, "Manager access required")
    return submit("draft_eval" if mode == "draft" else "eval", request.state.actor)


@app.get("/eval-runs/{run_id}", dependencies=[Depends(authenticate)])
@app.get("/agent-runs/{run_id}", dependencies=[Depends(authenticate)])
def get_run(run_id: str, actor=Depends(authenticate)):
    with Session() as session:
        run = session.get(Run, run_id)
        if not run:
            raise HTTPException(404, "Run not found")
        if run.ticket_id:
            get_ticket(session, run.ticket_id, actor)
        elif settings.accounts and role_of(actor) != "manager":
            raise HTTPException(403, "Manager access required")
        return run_data(run)


@app.get("/documents/search", dependencies=[Depends(authenticate)])
def search_documents(q: str = Query(min_length=2, max_length=200)):
    if screen(q) != "clear":
        return []
    with Session() as session:
        chunks = search(session, redact(q), provider())
        return [{"id": chunk.doc_id, "chunk_id": chunk.id} for chunk in chunks]


@app.post("/documents/ingest", dependencies=[Depends(manager)])
@limiter.limit("3/minute")
def ingest(request: Request):
    summary = ingest_documents()
    return JSONResponse(summary, status_code=500 if summary["status"] == "failed" else 200)


@app.post("/tool-actions", status_code=201, dependencies=[Depends(authenticate)])
def create_action(body: ActionRequest, actor=Depends(authenticate)):
    try:
        with Session.begin() as session:
            ticket = get_ticket(session, body.ticket_id, actor)
            existing = session.scalar(select(Action).where(Action.idempotency_key == body.idempotency_key))
            if existing:
                if existing.ticket_id != body.ticket_id:
                    raise HTTPException(409, "Idempotency key already used")
                return action_data(existing)
            _, order = context(session, ticket)
            arguments = refund_arguments(ticket, order)
            tool = "start_refund_review"
            if not arguments or not session.get(Tool, tool):
                raise HTTPException(422, "Linked order and ticket are ineligible for refund review")
            if ticket.triage_run_id:
                origin = session.get(Run, ticket.triage_run_id)
                if (not origin or origin.trace.get("input_version") != fingerprint(session, ticket)
                        or origin.result["recommended_actions"] != [tool]):
                    raise HTTPException(409, "A current eligible triage recommendation is required")
                arguments["triage_run_id"] = origin.id
            action = Action(id=new_id(), idempotency_key=body.idempotency_key, ticket_id=ticket.id,
                            order_id=ticket.order_id, tool=tool, arguments=arguments, status="pending")
            session.add(action)
            return action_data(action)
    except IntegrityError:
        with Session() as session:
            ticket = get_ticket(session, body.ticket_id, actor)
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
def execute(action_id: str, actor=Depends(manager)):
    with Session.begin() as session:
        action = locked_action(session, action_id)
        if action.status == "executed":
            return action_data(action)
        if action.status != "approved" or action.approval["decision"] != "approve":
            raise HTTPException(409, "Explicit approval required")
        ticket = session.get(Ticket, action.ticket_id, with_for_update=True)
        version = fingerprint(session, ticket, lock=True)
        _, order = context(session, ticket)
        arguments = refund_arguments(ticket, order)
        if ticket.triage_run_id and arguments:
            for run_id in {ticket.triage_run_id, action.arguments.get("triage_run_id")} - {None}:
                origin = session.get(Run, run_id)
                if (not origin or origin.ticket_id != ticket.id or origin.trace.get("input_version") != version
                        or origin.result["recommended_actions"] != [action.tool]):
                    raise HTTPException(409, "Recommendation is no longer current")
            if "triage_run_id" in action.arguments:
                arguments["triage_run_id"] = action.arguments["triage_run_id"]
        if action.tool != "start_refund_review" or arguments != action.arguments:
            raise HTTPException(409, "Action is no longer eligible")
        action.result = {"review_id": f"review_{action.id}", "status": "awaiting_payment_operations",
                         "order_id": action.order_id, "payment_changed": False}
        action.status = "executed"
        return action_data(action)
