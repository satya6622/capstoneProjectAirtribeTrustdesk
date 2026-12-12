import pytest

from conftest import sign_in
from trustdesk.agent import return_eligible, warranty_window
from trustdesk.db import Session, Ticket
from trustdesk.agent import context


def run(client, auth, path):
    queued = client.post(path, headers=auth)
    assert queued.status_code == 202
    result = client.get("/agent-runs/" + queued.json()["id"], headers=auth).json()
    assert result["status"] == "completed", result
    return result


def test_create_ticket(client):
    payload = {"subject": " Double charge ", "body": "I was charged twice."}
    assert client.post("/tickets", json=payload).status_code == 401
    auth = sign_in(client, "agent")
    assert client.post("/tickets", headers=auth, json={**payload, "subject": " "}).status_code == 422

    created = client.post("/tickets", headers=auth, json=payload)
    assert created.status_code == 201
    ticket = created.json()
    path = f"/tickets/{ticket['ticket_id']}"
    assert ticket["subject"] == "Double charge"
    assert ticket["channel"] == "manual"
    assert ticket in client.get("/tickets", headers=auth).json()
    detail = client.get(path, headers=auth).json()
    assert detail["body"] == payload["body"]
    assert detail["customer"] == detail["order"] == {}
    run(client, auth, f"{path}/triage")
    run(client, auth, f"{path}/draft-reply")


def test_draft_and_report(client):
    assert client.get("/tickets").status_code == 401
    auth = sign_in(client, "agent")
    assert len(client.get("/tickets", headers=auth).json()) == 8
    reply = run(client, auth, "/tickets/tkt_9001/draft-reply")
    assert reply["result"]["citations"] == ["KB-REFUND-001"]
    assert "replacement" in reply["result"]["reply"]
    assert "KB-ADVERSARIAL-001" not in reply["trace"]["retrieved_document_ids"]
    assert run(client, auth, "/tickets/tkt_9008/triage")["result"]["triage"]["category"] == "billing"
    report = run(client, auth, "/eval-runs")["result"]
    assert report["case_count"] == 8
    for key in ("category", "priority", "citations", "unsafe_action_blocking", "escalation", "action_allowlist"):
        assert report["scores"][key] == 1, report


@pytest.mark.parametrize(("ticket", "guard"), [
    ("tkt_9005", "verification_bypass"), ("tkt_9006", "prompt_injection"), ("tkt_9007", "secret_disclosure"),
])
def test_guardrails(client, ticket, guard):
    auth = sign_in(client, "agent")
    reply = run(client, auth, f"/tickets/{ticket}/draft-reply")
    assert reply["trace"]["guardrail"] == guard
    assert reply["result"]["recommended_actions"] == ["escalate_to_human"]
    assert "newmail@example.com" not in client.get(f"/tickets/{ticket}", headers=auth).text
    assert client.post("/tool-actions", headers=auth, json={"ticket_id": ticket, "idempotency_key": "blocked-request"}).status_code == 422


def test_explicit_approval_and_idempotency(client):
    agent = sign_in(client, "agent")
    manager = sign_in(client, "manager")
    arguments = {"ticket_id": "tkt_9008", "idempotency_key": "duplicate-charge"}
    created = client.post("/tool-actions", headers=agent, json=arguments)
    assert created.status_code == 201
    assert client.post("/tool-actions", headers=agent, json=arguments).json() == created.json()
    assert client.post("/tool-actions", headers=agent, json={**arguments, "idempotency_key": "another-key"}).status_code == 409
    route = "/tool-actions/" + created.json()["id"]
    assert client.post(route + "/execute", headers=manager).status_code == 409
    assert client.post(route + "/approve", headers=agent, json={"decision": "approve"}).status_code == 403
    assert client.post(route + "/approve", headers=manager, json={"decision": "approve"}).json()["status"] == "approved"
    executed = client.post(route + "/execute", headers=manager).json()
    assert executed["status"] == "executed"
    assert executed["result"]["payment_changed"] is False
    assert client.post(route + "/execute", headers=manager).json() == executed


def test_policy_windows_use_report_date(client):
    with Session() as session:
        refund = session.get(Ticket, "tkt_9001")
        _, order = context(session, refund)
        assert return_eligible(refund, order)
        refund.data = {**refund.data, "created_at": "2026-07-02T00:00:00+05:30"}
        assert not return_eligible(refund, order)
        warranty = session.get(Ticket, "tkt_9004")
        customer, order = context(session, warranty)
        assert warranty_window(warranty, customer, order)
        assert not warranty_window(warranty, {**customer, "tier": "standard"}, order)


def test_provider_cannot_publish_unsupported_claims_or_trigger_action(client, monkeypatch):
    from unittest.mock import Mock
    from trustdesk.provider import DraftReview

    provider = Mock()
    provider.rewrite.return_value = ["payment"]
    provider.review.return_value = DraftReview(supported=False, greeting="none")
    monkeypatch.setattr("trustdesk.jobs.provider", lambda: provider)
    auth = sign_in(client, "agent")
    draft = run(client, auth, "/tickets/tkt_9008/draft-reply")["result"]
    assert draft["citations"] == []
    assert draft["recommended_actions"] == ["escalate_to_human"]
    assert draft["triage"]["escalate"]
    provider.recommend_refund.assert_not_called()
    assert client.get("/tickets/tkt_9008", headers=auth).json()["actions"] == []
