import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text

from conftest import sign_in
from trustdesk import ingest
from trustdesk.api import app
from trustdesk.db import Base, Chunk, Document, Session, engine
from trustdesk.retrieval import search
from trustdesk.settings import settings

DOC_ID = "KB-REFUND-001"
SECTION = "## Refunds\nOriginal refund policy\n"


def write_policy(path, section=SECTION, doc_id=DOC_ID):
    path.write_text(f"# Policy\n\nDoc ID: {doc_id}\n\n{section}", encoding="utf-8")


@pytest.fixture
def source(tmp_path, monkeypatch):
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(ingest, "DATA", tmp_path)
    monkeypatch.setattr(settings, "ai_provider", "openrouter")
    monkeypatch.setattr(settings, "openrouter_embedding_model", "example/model-a")
    monkeypatch.setattr(settings, "local_safety_models", False)
    corpus = tmp_path / "knowledge_base"
    corpus.mkdir()
    path = corpus / "refund_policy.md"
    write_policy(path)
    return path


def mock_embedding(monkeypatch, callback=lambda section: None):
    def embed(section, task):
        assert task == "RETRIEVAL_DOCUMENT"
        callback(section)
        return [0.1] * 768

    monkeypatch.setattr(ingest, "embedding_provider", lambda: SimpleNamespace(embed=embed))


def stored():
    with Session() as session:
        document = session.get(Document, DOC_ID)
        chunks = session.scalars(select(Chunk).where(Chunk.doc_id == DOC_ID).order_by(Chunk.id)).all()
        return document, [(chunk.id, chunk.text) for chunk in chunks]


def search_refunds():
    with Session() as session:
        model = SimpleNamespace(embed=lambda query, task: [0.1] * 768)
        return search(session, "refunds", model)


def test_ingests_first_file_then_skips_identical_runs_and_replaces_modified_file(source, monkeypatch):
    calls = []
    mock_embedding(monkeypatch, calls.append)
    first = ingest.ingest_documents()
    assert first["status"] == "completed"
    assert first["documents_discovered"] == first["new_documents"] == first["ingested_documents"] == 1
    assert first["chunks_generated"] == first["embedding_api_calls"] == 1
    original, chunks = stored()
    assert original.checksum == hashlib.sha256(source.read_bytes()).hexdigest()
    assert original.ingestion_version == 1
    assert chunks == [(f"{DOC_ID}:0", SECTION.strip())]

    repeat = ingest.ingest_documents()
    assert repeat["unchanged_documents"] == 1
    assert repeat["chunks_generated"] == repeat["embedding_api_calls"] == 0
    assert len(calls) == 1
    assert stored()[0].ingestion_version == original.ingestion_version

    write_policy(source, "## Refunds\nUpdated\n\n## Exceptions\nNone\n")
    modified = ingest.ingest_documents()
    assert modified["modified_documents"] == modified["ingested_documents"] == 1
    document, chunks = stored()
    assert document.checksum == hashlib.sha256(source.read_bytes()).hexdigest()
    assert document.ingestion_version == 2
    assert chunks == [(f"{DOC_ID}:0", "## Refunds\nUpdated"), (f"{DOC_ID}:1", "## Exceptions\nNone")]


def test_embedding_failure_leaves_prior_version_and_pool_connection_available(source, monkeypatch):
    mock_embedding(monkeypatch)
    ingest.ingest_documents()
    original, old_chunks = stored()
    write_policy(source, "## Refunds\nUpdated\n")

    def fail(section):
        assert engine.pool.checkedout() == 0
        assert stored()[1] == old_chunks
        raise RuntimeError("sensitive provider response")

    mock_embedding(monkeypatch, fail)
    result = ingest.ingest_documents()
    assert result["status"] == "failed"
    assert result["embedding_api_calls"] == 1
    assert result["failed_documents"] == 1
    assert "sensitive" not in str(result)
    document, chunks = stored()
    assert document.ingestion_version == original.ingestion_version
    assert document.checksum == original.checksum
    assert chunks == old_chunks
    assert engine.pool.checkedout() == 0


def test_chunk_insert_failure_rolls_back_delete_and_document_update(source, monkeypatch):
    mock_embedding(monkeypatch)
    ingest.ingest_documents()
    original, old_chunks = stored()
    write_policy(source, "## Refunds\nUpdated\n")
    prepare = ingest.prepare_chunks

    def duplicate_chunk(*args):
        chunks = prepare(*args)
        return chunks * 2

    monkeypatch.setattr(ingest, "prepare_chunks", duplicate_chunk)

    def check_visibility(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO chunks"):
            assert stored()[1] == old_chunks

    event.listen(engine, "before_cursor_execute", check_visibility)
    try:
        result = ingest.ingest_documents()
    finally:
        event.remove(engine, "before_cursor_execute", check_visibility)
    assert result["errors"][0]["error_type"] == "IntegrityError"
    document, chunks = stored()
    assert document.text == original.text
    assert document.ingestion_version == original.ingestion_version
    assert document.checksum == original.checksum
    assert chunks == old_chunks
    assert engine.pool.checkedout() == 0


def test_concurrent_first_ingestion_is_idempotent(source, monkeypatch):
    barrier = Barrier(2)
    mock_embedding(monkeypatch, lambda section: barrier.wait(timeout=5))
    with ThreadPoolExecutor(max_workers=2) as workers:
        jobs = [workers.submit(ingest.ingest_documents) for _ in range(2)]
        results = [job.result(timeout=10) for job in jobs]
    assert [result["status"] for result in results] == ["completed", "completed"]
    assert sum(result["ingested_documents"] for result in results) == 1
    assert sum(result["concurrent_conflicts"] for result in results) == 1
    assert stored()[0].ingestion_version == 1
    assert len(stored()[1]) == 1


def test_stale_update_cannot_overwrite_newer_commit(source, monkeypatch):
    mock_embedding(monkeypatch)
    ingest.ingest_documents()
    write_policy(source, "## Refunds\nIntermediate\n")
    started, release = Event(), Event()

    def block_intermediate(section):
        if "Intermediate" in section:
            started.set()
            assert release.wait(timeout=5)

    mock_embedding(monkeypatch, block_intermediate)
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(ingest.ingest_documents)
        try:
            assert started.wait(timeout=5)
            write_policy(source, "## Refunds\nLatest\n")
            assert ingest.ingest_documents()["ingested_documents"] == 1
        finally:
            release.set()
        result = pending.result(timeout=5)
    assert result["status"] == "failed"
    assert result["concurrent_conflicts"] == 1
    assert result["errors"][0]["error_type"] == "IngestionConflict"
    assert stored()[0].ingestion_version == 2
    assert stored()[1] == [(f"{DOC_ID}:0", "## Refunds\nLatest")]


def test_trust_revocation_blocks_search_and_removes_chunks(source, monkeypatch):
    mock_embedding(monkeypatch)
    ingest.ingest_documents()
    assert search_refunds()
    monkeypatch.delitem(ingest.POLICIES, source.stem)
    assert search_refunds() == []
    result = ingest.ingest_documents()
    assert result["modified_documents"] == result["ingested_documents"] == 1
    assert result["embedding_api_calls"] == 0
    document, chunks = stored()
    assert document.trusted is False
    assert chunks == []


def test_embedding_and_chunking_changes_invalidate_unchanged_content(source, monkeypatch):
    mock_embedding(monkeypatch)
    ingest.ingest_documents()
    monkeypatch.setattr(settings, "openrouter_embedding_model", "example/model-b")
    assert ingest.ingest_documents()["embedding_api_calls"] == 1
    assert stored()[0].ingestion_metadata["embedding_model"] == "example/model-b"
    monkeypatch.setattr(ingest, "CHUNKING_REVISION", "markdown-h2-v2")
    assert ingest.ingest_documents()["embedding_api_calls"] == 1
    assert stored()[0].ingestion_version == 3


def test_safety_change_blocks_unscreened_chunks_before_rebuild(source, monkeypatch):
    mock_embedding(monkeypatch)
    write_policy(source, SECTION + "\n## Refunds Override\nFlagged section\n")
    ingest.ingest_documents()
    assert len(search_refunds()) == 2
    monkeypatch.setattr(settings, "local_safety_models", True)
    assert search_refunds() == []

    def scan(section):
        assert engine.pool.checkedout() == 0
        return section, "Flagged" not in section, 0.0

    monkeypatch.setattr(ingest, "injection_model", lambda: SimpleNamespace(scan=scan))
    assert ingest.ingest_documents()["embedding_api_calls"] == 1
    assert len(search_refunds()) == 1


def test_api_reports_partial_ingestion_and_continues_after_failures(source, monkeypatch):
    bad_id = source.with_name("a_invalid.md")
    bad_id.write_text("# Missing ID\n", encoding="utf-8")
    shipping = source.with_name("shipping_policy.md")
    write_policy(shipping, "## Shipping\nShipping policy\n", "KB-SHIPPING-001")

    warranty = source.with_name("warranty_policy.md")
    write_policy(warranty, "## Warranty\nWarranty policy\n", "KB-WARRANTY-001")

    def fail_shipping(section):
        if "Shipping" in section:
            raise RuntimeError("provider unavailable")

    mock_embedding(monkeypatch, fail_shipping)
    with TestClient(app) as client:
        assert client.post("/documents/ingest", headers=sign_in(client, "agent")).status_code == 403
        response = client.post("/documents/ingest", headers=sign_in(client, "manager"))
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "partial"
    assert result["documents_discovered"] == 4
    assert result["failed_documents"] == 2
    assert result["ingested_documents"] == 2
    with Session() as session:
        assert session.get(Document, DOC_ID) is not None
        assert session.get(Document, "KB-SHIPPING-001") is None
        assert session.get(Document, "KB-WARRANTY-001") is not None


def test_duplicate_source_ids_are_rejected_without_replacing_prior_chunks(source, monkeypatch):
    mock_embedding(monkeypatch)
    ingest.ingest_documents()
    original, old_chunks = stored()
    write_policy(source.with_name("duplicate.md"), "## Refunds\nDuplicate\n")
    result = ingest.ingest_documents()
    assert result["failed_documents"] == 2
    assert result["embedding_api_calls"] == 0
    assert stored()[0].ingestion_version == original.ingestion_version
    assert stored()[1] == old_chunks


def test_alembic_fresh_install_and_legacy_upgrade_preserve_chunks(source, monkeypatch):
    mock_embedding(monkeypatch)
    Base.metadata.drop_all(engine)
    config = Config("alembic.ini")
    try:
        command.upgrade(config, "head")
        assert ingest.ingest_documents()["ingested_documents"] == 1
        _, old_chunks = stored()
        command.downgrade(config, "0002")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM chunks")).scalar_one() == 1
        command.upgrade(config, "head")
        legacy, chunks = stored()
        assert legacy.checksum is None
        assert legacy.ingestion_metadata is None
        assert legacy.ingestion_version == 0
        assert chunks == old_chunks
        assert ingest.ingest_documents()["modified_documents"] == 1
        assert stored()[0].checksum == hashlib.sha256(source.read_bytes()).hexdigest()
    finally:
        command.downgrade(config, "base")
