from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import httpx
import pytest

from conftest import sign_in
from test_workflow import BillingModel, run
from trustdesk import gateway, jobs
from trustdesk.api import hasher
from trustdesk.db import Document, Run, Session, Ticket
from trustdesk.guardrails import redact
from trustdesk.settings import settings


def test_named_account_scope_and_storage(client, monkeypatch):
    monkeypatch.setattr(settings, "accounts", {
        "alice": {"role": "agent", "customer_ids": ["cus_1006"], "password_hash": hasher.hash("example")},
        "bob": {"role": "agent", "customer_ids": [], "password_hash": hasher.hash("another")},
    })
    monkeypatch.setattr(settings, "minimize_ticket_storage", True)
    def auth(user, password):
        login = client.post("/auth/login", json={"role": "agent", "username": user, "password": password})
        return {"Authorization": "Bearer " + login.json()["token"]}

    alice, bob = auth("alice", "example"), auth("bob", "another")
    assert client.get("/tickets/tkt_9008", headers=alice).status_code == 200
    assert client.get("/tickets/tkt_9008", headers=bob).status_code == 404
    assert client.post("/tickets/tkt_9008/triage", headers=bob).status_code == 404
    assert client.post("/eval-runs", headers=alice).status_code == 403
    ticket = client.post("/tickets", headers=alice, json={
        "subject": "Payment", "body": "Contact user@example.com, OTP is 123456",
    }).json()["ticket_id"]
    assert client.get("/tickets/" + ticket, headers=bob).status_code == 404
    with Session() as session:
        body = session.get(Ticket, ticket).data["body"]
        assert "123456" not in body and "user@" not in body


def test_replay_conflict_and_safety_shortcut(client, monkeypatch):
    model = Mock()
    monkeypatch.setattr(jobs, "provider", lambda: model)
    auth = {**sign_in(client, "agent"), "Idempotency-Key": "replay-ticket-4"}
    first = run(client, auth, "/tickets/tkt_9004/triage")
    assert first["result"]["triage"]["priority"] == "urgent"
    assert first["trace"]["ai"]["calls"] == []
    assert model.mock_calls == []
    assert run(client, auth, "/tickets/tkt_9004/triage")["id"] == first["id"]
    assert client.post("/tickets/tkt_9008/triage", headers=auth).status_code == 409


def test_recover_running_and_fence_old_worker(client, monkeypatch):
    publish = Mock()
    monkeypatch.setattr(jobs.process, "apply_async", publish)
    now = datetime.now(timezone.utc)
    with Session.begin() as session:
        for name, offset in (("old", -10), ("active", 60)):
            session.add(Run(id=name, status="running", kind="triage", lease="original",
                            next_dispatch_at=now + timedelta(seconds=offset), trace={"attempts": 1}))
    jobs.recover_queued_runs()
    publish.assert_called_once_with(args=["old"], queue=jobs.TICKET_QUEUE, retry=False)
    assert jobs.claim("active", "wrong") is None
    assert jobs.claim("old", "new").lease == "new"
    assert jobs.claim("old", "duplicate") is None


def test_policy_change_invalidates_saved_triage_and_action(client, monkeypatch):
    auth = sign_in(client, "agent")
    monkeypatch.setattr(jobs, "provider", BillingModel)
    run(client, auth, "/tickets/tkt_9008/triage")
    with Session.begin() as session:
        session.get(Document, "KB-BILLING-001").trusted = False
    monkeypatch.setattr(jobs, "provider", lambda: None)
    draft = run(client, auth, "/tickets/tkt_9008/draft-reply")
    assert draft["trace"]["classification_source"] != "saved_triage"
    assert draft["result"]["recommended_actions"] == ["escalate_to_human"]
    response = client.post("/tool-actions", headers=auth,
                           json={"ticket_id": "tkt_9008", "idempotency_key": "approval-01"})
    assert response.status_code == 409


def test_stale_decision_cannot_overwrite_changed_ticket(client, monkeypatch):
    class ChangingModel(BillingModel):
        def decide_triage(self, case, policies):
            with Session.begin() as session:
                ticket = session.get(Ticket, "tkt_9008")
                ticket.data = {**ticket.data, "body": "Swollen battery", "subject": "Tablet"}
            return super().decide_triage(case, policies)
    monkeypatch.setattr(jobs, "provider", ChangingModel)
    result = run(client, sign_in(client, "agent"), "/tickets/tkt_9008/triage")
    assert result["trace"]["attempts"] == 2
    assert result["result"]["triage"]["category"] == "warranty"
    assert result["result"]["recommended_actions"] == ["escalate_to_human"]


def test_context_overflow_and_no_evidence_bypass_generation(client, monkeypatch):
    auth = sign_in(client, "agent")
    model = Mock()
    monkeypatch.setattr(jobs, "provider", lambda: model)
    for message, reason in (("x" * 10000, "case_too_large"), ("xyzzy", "no_relevant_evidence")):
        monkeypatch.setattr(settings, "context_tokens", 4800)
        ticket = client.post("/tickets", headers=auth, json={"subject": "xyzzy", "body": message}).json()
        completed = run(client, auth, "/tickets/" + ticket["ticket_id"] + "/triage")
        assert completed["trace"]["escalation_reason"] == reason
        assert completed["result"]["recommended_actions"] == ["escalate_to_human"]
    model.decide_triage.assert_not_called()


def test_gateway_circuit_and_usage(monkeypatch):
    monkeypatch.setattr(settings, "circuit_failures", 1)
    monkeypatch.setattr(gateway, "failures", {})
    client = Mock()
    client.post.side_effect = httpx.ReadTimeout("unavailable")
    monkeypatch.setattr(gateway, "client", lambda pid: client)
    with pytest.raises(httpx.ReadTimeout):
        gateway.post("stub", {}, {"model": "test"})
    with pytest.raises(httpx.ConnectError):
        gateway.post("stub", {}, {"model": "test"})
    client.post.assert_called_once()
    metrics = gateway.usage([{"latency_ms": 10}])
    assert metrics["cost"] is None and not metrics["cost_complete"]


@pytest.mark.parametrize("secret", ["otp is 246810", "123.23.42.7", "person@company.org",
                                    "CVV: 123", "bearer example-access-token"])
def test_redaction(secret):
    assert redact(secret) == "[redacted]"


def test_independent_backup_never_receives_primary_credentials(monkeypatch):
    from pydantic import HttpUrl, SecretStr
    from trustdesk.provider import OpenRouter
    monkeypatch.setattr(settings, "backup_chat_url", HttpUrl("https://backup.example/v1/chat/completions"))
    monkeypatch.setattr(settings, "backup_chat_key", SecretStr("backup-key"))
    monkeypatch.setattr(settings, "openrouter_backup_model", "backup")
    def respond(request):
        if request.url.host == "openrouter.ai":
            assert request.headers["Authorization"] == "Bearer primary-key"
            return httpx.Response(503)
        assert request.url.host == "backup.example"
        assert request.headers["Authorization"] == "Bearer backup-key"
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": '{"category":"billing","priority":"high","sentiment":"neutral","escalate":false}'}}]})
    model = OpenRouter("primary-key", "primary", httpx.MockTransport(respond))
    assert model.triage("Double charge").category == "billing"


def test_benchmark_and_evidence_metrics(client, monkeypatch):
    from trustdesk.benchmark import benchmark
    with Session() as session:
        report = benchmark(session, None)
    assert len(report["cases"]) == 13
    assert report["scores"]["section_recall_at_8"] >= .9
    assert report["scores"]["unrelated_rejection"] >= .66
    monkeypatch.setattr(jobs, "provider", BillingModel)
    scores = run(client, sign_in(client, "agent"), "/eval-runs")["result"]["scores"]
    assert scores["urgent_recall"] == 1
    assert scores["groundedness"] == 5 / 8
    assert scores["section_recall_at_8"] == 1


def test_approval_provenance_survives_equivalent_retriage(client, monkeypatch):
    agent = sign_in(client, "agent")
    manager = sign_in(client, "manager")
    monkeypatch.setattr(jobs, "provider", BillingModel)
    origin = run(client, agent, "/tickets/tkt_9008/triage")
    action = client.post("/tool-actions", headers=agent, json={
        "ticket_id": "tkt_9008", "idempotency_key": "current-review",
    }).json()
    assert action["arguments"]["triage_run_id"] == origin["id"]
    path = "/tool-actions/" + action["id"]
    assert client.post(path + "/approve", headers=manager, json={"decision": "approve"}).status_code == 200
    run(client, agent, "/tickets/tkt_9008/triage")
    executed = client.post(path + "/execute", headers=manager)
    assert executed.status_code == 200
    assert not executed.json()["result"]["payment_changed"]


def test_cached_draft_requires_only_one_review(client, monkeypatch):
    from trustdesk.provider import DraftReview
    auth = sign_in(client, "agent")
    monkeypatch.setattr(jobs, "provider", BillingModel)
    run(client, auth, "/tickets/tkt_9008/triage")
    model = Mock()
    model.review.return_value = DraftReview(supported=True, greeting="none", refund_review=True)
    monkeypatch.setattr(jobs, "provider", lambda: model)
    draft = run(client, auth, "/tickets/tkt_9008/draft-reply")
    assert draft["trace"]["retrieval"]["mode"] == "triage_cache"
    assert draft["result"]["recommended_actions"] == ["start_refund_review"]
    assert len(model.mock_calls) == 1
    model.review.assert_called_once()
