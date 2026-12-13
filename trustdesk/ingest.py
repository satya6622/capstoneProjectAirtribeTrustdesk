import hashlib
import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .db import Chunk, Customer, Document, EvalCase, Order, Session, Ticket, Tool
from .guardrails import injection_model
from .provider import provider as embedding_provider
from .settings import settings

DATA = Path(__file__).resolve().parents[1] / "data"
logger = logging.getLogger("uvicorn.error.policy_ingest")
POLICIES = {
    "refund_policy": "KB-REFUND-001",
    "shipping_policy": "KB-SHIPPING-001",
    "billing_policy": "KB-BILLING-001",
    "warranty_policy": "KB-WARRANTY-001",
    "account_security_policy": "KB-ACCOUNT-001",
    "coupon_policy": "KB-COUPON-001",
    "support_security_playbook": "KB-SECURITY-001",
}
SECURITY_PLAYBOOK_ID = "KB-SECURITY-001"
# Bump these revisions when changing section boundaries or the scanner configuration.
CHUNKING_REVISION = "markdown-h2-v1"
SCANNER_REVISION = "llm-guard-prompt-injection-v1"
EMBEDDING_DIMENSIONS = 768
DOCUMENT_ID = re.compile(r"^Doc ID: (KB-[A-Z-]+-[0-9]+)[ \t]*$", re.M)
DOCUMENT_METADATA = select(
    Document.id, Document.source, Document.trusted, Document.checksum,
    Document.ingestion_metadata, Document.ingestion_version,
)


@dataclass(frozen=True)
class SourceDocument:
    path: Path
    doc_id: str
    content: str
    checksum: str

    @classmethod
    def read(cls, path):
        raw = path.read_bytes()
        content = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        ids = DOCUMENT_ID.findall(content)
        if len(ids) != 1 or len(ids[0]) > 80:
            raise ValueError("Expected exactly one valid document ID")
        return cls(path, ids[0], content, hashlib.sha256(raw).hexdigest())


class IngestionConflict(Exception):
    pass


def matches(existing, values):
    return existing is not None and all(
        getattr(existing, key) == values[key]
        for key in ("source", "trusted", "checksum", "ingestion_metadata")
    )


def prepare_chunks(document, values, embed):
    if not values["trusted"]:
        return []
    chunks = []
    metadata = values["ingestion_metadata"]
    for index, section in enumerate(re.split(r"(?m)(?=^## )", document.content)[1:]):
        if metadata["safety"] == SCANNER_REVISION:
            _, valid, _ = injection_model().scan(section)
            if not valid:
                continue
        vector = embed(section) if metadata["embedding_model"] else None
        chunks.append(dict(id=f"{document.doc_id}:{index}", doc_id=document.doc_id,
                           text=section.strip(), embedding=vector))
    return chunks


def persist_document(doc_id, baseline, values, chunks):
    with Session.begin() as session:
        current = session.execute(
            DOCUMENT_METADATA.where(Document.id == doc_id).with_for_update()
        ).one_or_none()
        if current != baseline:
            if matches(current, values):
                return False
            raise IngestionConflict
        if baseline is None:
            # An absent row cannot be locked. Let the primary key arbitrate concurrent inserts.
            insert_document = sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert
            inserted = session.execute(
                insert_document(Document).values(id=doc_id, ingestion_version=1, **values)
                .on_conflict_do_nothing(index_elements=[Document.id])
                .returning(Document.id)
            ).scalar_one_or_none()
            if inserted is None:
                current = session.execute(DOCUMENT_METADATA.where(Document.id == doc_id)).one()
                if matches(current, values):
                    return False
                raise IngestionConflict
        else:
            updated = session.execute(
                update(Document)
                .where(Document.id == doc_id, Document.ingestion_version == baseline.ingestion_version)
                .values(**values, ingestion_version=baseline.ingestion_version + 1)
                .returning(Document.id)
            ).scalar_one_or_none()
            if updated is None:
                raise IngestionConflict
            session.execute(delete(Chunk).where(Chunk.doc_id == doc_id))
        if chunks:
            session.execute(insert(Chunk), chunks)
    return True


def ingest_documents():
    started = perf_counter()
    paths = sorted((DATA / "knowledge_base").glob("*.md"))
    summary = dict(documents_discovered=len(paths), new_documents=0, modified_documents=0,
                   unchanged_documents=0, ingested_documents=0, failed_documents=0,
                   chunks_generated=0, embedding_api_calls=0, embedding_seconds=0.0,
                   persistence_seconds=0.0, concurrent_conflicts=0, errors=[])
    provider_name = settings.active_provider
    embedding_model = settings.openrouter_embedding_model if provider_name == "openrouter" else None
    safety_enabled = settings.local_safety_models
    model = None

    def embed(section):
        nonlocal model
        if model is None:
            model = embedding_provider()
        started_embedding = perf_counter()
        summary["embedding_api_calls"] += 1
        try:
            vector = model.embed(section, "RETRIEVAL_DOCUMENT")
            if vector is None or len(vector) != EMBEDDING_DIMENSIONS or not all(
                math.isfinite(value) for value in vector
            ):
                raise ValueError("Invalid document embedding")
            return vector
        finally:
            summary["embedding_seconds"] += perf_counter() - started_embedding

    def failed(path, stage, error_type):
        summary["failed_documents"] += 1
        summary["errors"].append(dict(source=path.name, stage=stage, error_type=error_type))
        logger.error("Policy ingestion failed source=%s stage=%s error_type=%s", path.name, stage, error_type)

    documents = []
    for path in paths:
        try:
            documents.append(SourceDocument.read(path))
        except (OSError, ValueError) as exc:
            failed(path, "read", type(exc).__name__)
    id_counts = Counter(document.doc_id for document in documents)
    candidates = []
    for document in documents:
        if id_counts[document.doc_id] > 1:
            failed(document.path, "read", "DuplicateDocumentID")
        else:
            candidates.append(document)

    for document in candidates:
        doc_id = document.doc_id
        trusted = POLICIES.get(document.path.stem) == doc_id
        values = dict(
            source=document.path.name, text=document.content, trusted=trusted, checksum=document.checksum,
            ingestion_metadata=dict(
                embedding_provider=provider_name, embedding_model=embedding_model,
                embedding_dimensions=EMBEDDING_DIMENSIONS, chunking=CHUNKING_REVISION,
                safety=SCANNER_REVISION if safety_enabled and doc_id != SECURITY_PLAYBOOK_ID else "disabled",
            ),
        )
        stage = "change_detection"
        try:
            with Session() as session:
                baseline = session.execute(DOCUMENT_METADATA.where(Document.id == doc_id)).one_or_none()
            if matches(baseline, values):
                summary["unchanged_documents"] += 1
                continue
            summary["new_documents" if baseline is None else "modified_documents"] += 1
            # Check that the initial read did not predate a file replacement and a newer database commit.
            if hashlib.sha256(document.path.read_bytes()).hexdigest() != document.checksum:
                failed(document.path, stage, "SourceChanged")
                continue

            stage = "preparation"
            chunks = prepare_chunks(document, values, embed)
            summary["chunks_generated"] += len(chunks)
            stage = "persistence"
            started_persistence = perf_counter()
            try:
                persisted = persist_document(doc_id, baseline, values, chunks)
            finally:
                summary["persistence_seconds"] += perf_counter() - started_persistence
            if persisted:
                summary["ingested_documents"] += 1
            else:
                summary["concurrent_conflicts"] += 1
                summary["unchanged_documents"] += 1
        except IngestionConflict as exc:
            summary["concurrent_conflicts"] += 1
            failed(document.path, stage, type(exc).__name__)
        except Exception as exc:
            failed(document.path, stage, type(exc).__name__)

    if summary["failed_documents"]:
        summary["status"] = "partial" if summary["failed_documents"] < len(paths) else "failed"
    else:
        summary["status"] = "completed"
    summary["duration_seconds"] = perf_counter() - started
    logger.info("Policy ingestion summary %s", {key: value for key, value in summary.items() if key != "errors"})
    return summary


def bundled_eval_cases():
    for line in (DATA / "eval_cases.jsonl").read_text().splitlines():
        if line.strip():
            yield json.loads(line)


def seed():
    with Session.begin() as session:
        for filename, model, key in (
            ("customers", Customer, "customer_id"),
            ("orders", Order, "order_id"),
            ("tickets", Ticket, "ticket_id"),
            ("tool_actions", Tool, "tool_name"),
        ):
            for row in json.loads((DATA / f"{filename}.json").read_text()):
                data = {k: v for k, v in row.items() if not k.startswith("expected_")}
                fields = {}
                if model in (Order, Ticket):
                    fields["customer_id"] = row["customer_id"]
                if model is Ticket:
                    fields["order_id"] = row.get("order_id")
                session.merge(model(id=row[key], data=data, **fields))
            session.flush()
        for row in bundled_eval_cases():
            session.merge(EvalCase(id=row["case_id"], data=row))
    summary = ingest_documents()
    if summary["status"] != "completed":
        raise RuntimeError("Policy ingestion did not complete. Check ingestion logs for per-document failures.")
    logger.info("Seed data and policy ingestion committed to the database")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    seed()
