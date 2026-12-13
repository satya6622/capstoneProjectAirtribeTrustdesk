from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.types import JSON
from pgvector.sqlalchemy import Vector

from .settings import settings

Payload = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    pass


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    data: Mapped[dict] = mapped_column(Payload)


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"))
    data: Mapped[dict] = mapped_column(Payload)


class Ticket(Base):
    __tablename__ = "tickets"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"))
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"))
    data: Mapped[dict] = mapped_column(Payload)
    owner: Mapped[str | None] = mapped_column(String(80))
    triage_run_id: Mapped[str | None] = mapped_column(String(36))
    triage: Mapped[dict | None] = mapped_column(Payload)


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    source: Mapped[str]
    trusted: Mapped[bool]
    text: Mapped[str] = mapped_column(Text)
    checksum: Mapped[str | None] = mapped_column(String(64))
    ingestion_metadata: Mapped[dict | None] = mapped_column(Payload)
    ingestion_version: Mapped[int] = mapped_column(server_default="0")


class Chunk(Base):
    __tablename__ = "chunks"
    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    doc_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list | None] = mapped_column(Vector(768))


class Tool(Base):
    __tablename__ = "tool_catalog"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    data: Mapped[dict] = mapped_column(Payload)


class EvalCase(Base):
    __tablename__ = "eval_cases"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    data: Mapped[dict] = mapped_column(Payload)


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    ticket_id: Mapped[str | None] = mapped_column(ForeignKey("tickets.id"), index=True)
    kind: Mapped[str]
    status: Mapped[str]
    trace: Mapped[dict] = mapped_column(Payload, default=dict)
    result: Mapped[dict | None] = mapped_column(Payload)
    request_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    active_key: Mapped[str | None] = mapped_column(String(120), unique=True)
    lease: Mapped[str | None] = mapped_column(String(36))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_dispatch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Draft(Base):
    __tablename__ = "drafts"
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(ForeignKey("tickets.id"), index=True)
    data: Mapped[dict] = mapped_column(Payload)


class Action(Base):
    __tablename__ = "actions"
    __table_args__ = (UniqueConstraint("ticket_id", "tool"), UniqueConstraint("order_id", "tool"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    ticket_id: Mapped[str] = mapped_column(ForeignKey("tickets.id"))
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"))
    tool: Mapped[str]
    status: Mapped[str]
    arguments: Mapped[dict] = mapped_column(Payload)
    approval: Mapped[dict | None] = mapped_column(Payload)
    result: Mapped[dict | None] = mapped_column(Payload)


engine = create_engine(settings.database_url, pool_pre_ping=True)
Session = sessionmaker(engine, expire_on_commit=False)


if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(connection, _):
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()
