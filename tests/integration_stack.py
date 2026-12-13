"""Run directly with Python. Both stores are disposable and bound to loopback."""
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@contextmanager
def service(image, port, *args):
    def docker(*command):
        return subprocess.check_output(["docker", *command], text=True).strip()

    container = docker("run", "--rm", "-d", "-p", f"127.0.0.1::{port}", *args, image)
    try:
        yield docker("port", container, str(port)).split(":")[-1]
    finally:
        docker("stop", "-t", "1", container)


def verify():
    from alembic import command
    from alembic.config import Config
    from celery.contrib.testing.worker import start_worker
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    import httpx
    from trustdesk import ingest, jobs
    from trustdesk.api import app
    from trustdesk.db import engine, Session
    from trustdesk.retrieval import search
    from trustdesk.provider import OpenRouter

    for _ in range(60):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            break
        except Exception:
            time.sleep(.5)
    command.upgrade(Config("alembic.ini"), "head")
    history = []

    def stub(request):
        payload = json.loads(request.content)
        if "input" in payload:
            billing = "charge" in payload["input"].lower()
            return httpx.Response(200, json={"data": [{"embedding": (
                [1., 0.] if billing else [0., 1.]) + [0.] * 766}], "usage": {"total_tokens": 5, "cost": .001}})
        with engine.connect() as conn:
            assert not conn.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                                        "AND state='idle in transaction'"))
        data = json.loads(payload["messages"][1]["content"])
        assert "policy_catalog" not in data
        cid = next(key for key, value in data["policies"].items() if value.startswith("## Duplicate Charge"))
        history.append(cid)
        answer = dict(category="billing", priority="high", sentiment="neutral", escalate=False,
                      citations=[cid], action="start_refund_review")
        return httpx.Response(200, json={"choices": [{
            "message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 15, "cost": .002}})

    def model():
        return OpenRouter("stub", "local", httpx.MockTransport(stub))

    jobs.provider = ingest.embedding_provider = model
    ingest.seed()
    # Exercise the additive upgrade against a database that already contains policies.
    command.downgrade(Config("alembic.ini"), "0004")
    command.upgrade(Config("alembic.ini"), "head")
    def unavailable(request):
        return httpx.Response(503)

    with Session(info={"reader": True}) as session:
        diagnostics = {}
        fallback = OpenRouter("stub", "local", httpx.MockTransport(unavailable))
        hits = search(session, "duplicate OR billing", fallback, diagnostics=diagnostics)
        assert hits and diagnostics["mode"] == "keyword" and diagnostics["degraded"] == "HTTPStatusError"
        assert all("keyword_score" in c for c in diagnostics["ranking"])
        assert search(session, "xyzzy", fallback) == []
        assert search(session, "xyzzy", model(), semantic_query="charge", diagnostics=diagnostics)
        assert diagnostics["mode"] == "semantic"
    with TestClient(app) as client:
        login = client.post("/auth/login", json={"role": "agent", "password": "integration"})
        auth = {"Authorization": "Bearer " + login.json()["token"], "Idempotency-Key": "integration-1"}

        def submit(_):
            response = client.post("/tickets/tkt_9008/triage", headers=auth)
            assert response.status_code == 202, response.text
            return response.json()["id"]

        with ThreadPoolExecutor(max_workers=3) as pool:
            runs = set(pool.map(submit, range(3)))
        assert len(runs) == 1
        run_id = runs.pop()
        with start_worker(jobs.queue, pool="solo", perform_ping_check=False, shutdown_timeout=20):
            for _ in range(80):
                data = client.get("/agent-runs/" + run_id, headers=auth).json()
                if data["status"] in {"completed", "failed"}:
                    break
                time.sleep(.25)
            assert data["status"] == "completed", data
            assert submit(0) == run_id
            assert len(history) == 1
            assert data["result"]["recommended_actions"] == ["start_refund_review"]
            trace = data["trace"]
            assert trace["retrieval"]["mode"] == "hybrid"
            assert all(trace["retrieval"]["branch_counts"])
            assert any("semantic_rank" in c and "keyword_rank" in c for c in trace["retrieval"]["ranking"])
            assert trace["ai"]["total_tokens"] == 20 and trace["ai"]["cost"] == .003
            print("Concurrent submission, broker delivery, hybrid ranking, usage, persistence and replay passed")


if __name__ == "__main__":
    os.chdir(ROOT)
    password = token_hex(12)
    with service("pgvector/pgvector:0.8.1-pg16", 5432, "-e", "POSTGRES_PASSWORD=" + password) as db, \
            service("redis:7-alpine", 6379) as redis:
        os.environ.update(DATABASE_URL=f"postgresql+psycopg://postgres:{password}@127.0.0.1:{db}/postgres",
                          REDIS_URL=f"redis://127.0.0.1:{redis}/0", EAGER_JOBS="false", AI_PROVIDER="openrouter",
                          OPENROUTER_API_KEY="stub", AGENT_PASSWORD="integration", MANAGER_PASSWORD=token_hex(),
                          ACCOUNTS="{}", JWT_SECRET=token_hex(32), LOCAL_RERANKER="false", LOCAL_SAFETY_MODELS="false")
        verify()
