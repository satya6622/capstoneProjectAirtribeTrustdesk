import hashlib
import json
import logging
import re
from pathlib import Path

from .guardrails import injection_model
from .settings import settings
from .db import Chunk, Customer, Document, EvalCase, Order, Session, Ticket, Tool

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


def ingest_documents(session, embed=None):
    from sqlalchemy import delete

    source = DATA / "knowledge_base"
    paths = sorted(source.glob("*.md"))
    logger.info("Reading %d policy files from %s (embeddings enabled: %s)", len(paths), source, embed is not None)
    for path in paths:
        logger.info("Reading policy file %s", path.name)
        content = path.read_text()
        match = re.search(r"^Doc ID: (KB-[A-Z-]+-\d+)\s*$", content, re.M)
        if match is None:
            raise ValueError(f"Missing or invalid Doc ID in {path.name}")
        doc_id = match[1]
        checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()
        logger.info("Policy %s (%s) SHA-256: %s", path.name, doc_id, checksum)
        trusted = POLICIES.get(path.stem) == doc_id
        session.merge(Document(id=doc_id, source=path.name, text=content, trusted=trusted))
        session.flush()
        session.execute(delete(Chunk).where(Chunk.doc_id == doc_id))
        if not trusted:
            logger.info("Skipping search chunks for untrusted policy %s", doc_id)
            continue
        sections = re.split(r"(?m)(?=^## )", content)[1:]
        chunk_count = 0
        for index, section in enumerate(sections):
            if settings.local_safety_models and doc_id != "KB-SECURITY-001":
                _, valid, _ = injection_model().scan(section)
                if not valid:
                    continue
            vector = embed(section, "RETRIEVAL_DOCUMENT") if embed else None
            session.add(Chunk(id=f"{doc_id}:{index}", doc_id=doc_id, text=section.strip(), embedding=vector))
            chunk_count += 1
        logger.info("Staged %d of %d policy sections as search chunks for %s", chunk_count, len(sections), doc_id)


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
        for line in (DATA / "eval_cases.jsonl").read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                session.merge(EvalCase(id=row["case_id"], data=row))
        from .provider import embedding_provider

        model = embedding_provider()
        ingest_documents(session, model.embed if model else None)
    logger.info("Seed data and policy ingestion committed to the database")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    seed()
