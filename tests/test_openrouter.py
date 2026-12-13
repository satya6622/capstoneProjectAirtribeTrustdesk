import json

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from conftest import sign_in
from trustdesk.provider import OpenRouter, embedding_provider, provider
from trustdesk.settings import settings
from test_workflow import run


def test_provider_selection(monkeypatch):
    monkeypatch.setattr(settings, "ai_provider", "auto")
    monkeypatch.setattr(settings, "openrouter_api_key", SecretStr("example-key"))
    assert isinstance(provider(), OpenRouter)
    assert isinstance(embedding_provider(), OpenRouter)
    monkeypatch.setattr(settings, "openrouter_api_key", SecretStr(""))
    assert provider() is None
    monkeypatch.setattr(settings, "openrouter_api_key", SecretStr("example-key"))
    monkeypatch.setattr(settings, "ai_provider", "demo")
    assert provider() is None


def test_openrouter_returns_policy_embeddings(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_embedding_model", "example/embedding")
    vector = [0.25] * 768

    def respond(request):
        assert str(request.url) == OpenRouter.embeddings_endpoint
        assert request.headers["authorization"] == "Bearer test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "example/embedding"
        assert payload["input"] == "Refund policy"
        assert payload["dimensions"] == 768
        return httpx.Response(200, json={"data": [{"embedding": vector}]})

    model = OpenRouter("test-key", "example/chat", httpx.MockTransport(respond))
    assert model.embed("Refund policy", "RETRIEVAL_DOCUMENT") == vector
    assert model.embed("Refund policy", "RETRIEVAL_QUERY") == vector


def test_openrouter_drives_draft_without_executing_a_tool(client, monkeypatch):
    requests = []

    def respond(request):
        if str(request.url) == OpenRouter.embeddings_endpoint:
            return httpx.Response(200, json={"data": [{"embedding": [0.1] * 768}]})
        assert str(request.url) == OpenRouter.endpoint
        assert request.headers["authorization"] == "Bearer test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "example/model"
        assert payload["provider"]["require_parameters"]
        requests.append(payload)
        assert "tools" not in payload
        schema = payload["response_format"]["json_schema"]
        assert schema["strict"] and not schema["schema"]["additionalProperties"]
        result = {
            "Triage": {"category": "billing", "priority": "high", "sentiment": "frustrated", "escalate": False},
            "DraftReview": {"supported": True, "greeting": "none", "refund_review": True},
        }[schema["name"]]
        message = {"content": json.dumps(result)}
        finish = "stop"
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": finish}]})

    model = OpenRouter("test-key", "example/model", httpx.MockTransport(respond))
    monkeypatch.setattr("trustdesk.jobs.provider", lambda: model)
    auth = sign_in(client, "agent")
    result = run(client, auth, "/tickets/tkt_9008/draft-reply")["result"]
    assert result["recommended_actions"] == ["start_refund_review"]
    assert result["citations"] == ["KB-BILLING-001"]
    assert len(requests) == 2
    assert client.get("/tickets/tkt_9008", headers=auth).json()["actions"] == []
    assert run(client, auth, "/tickets/tkt_9006/draft-reply")["trace"]["guardrail"] == "prompt_injection"
    assert len(requests) == 2


def test_triage_retries_and_persists_masked_result(client, monkeypatch):
    monkeypatch.setattr(settings, "openrouter_backup_model", "")
    requests = []

    def respond(request):
        payload = json.loads(request.content)
        data = json.loads(payload["messages"][1]["content"])
        requests.append(data)
        assert data["case"]["customer_message"] == "Double charge\nI was charged twice. Contact [redacted]."
        if len(requests) == 1:
            return httpx.Response(503)
        assert "policy_catalog" not in data
        billing = next(key for key, value in data["policies"].items()
                       if value.startswith("## Duplicate Charge Reports"))
        assert billing.startswith("KB-BILLING-001:")
        output = {
            "category": "billing", "priority": "urgent", "sentiment": "worried", "escalate": True,
            "citations": [billing], "action": None,
        }
        content = json.dumps(output)
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": content},
        }]})

    model = OpenRouter("test-key", "example/model", httpx.MockTransport(respond))
    monkeypatch.setattr("trustdesk.jobs.provider", lambda: model)
    auth = sign_in(client, "agent")
    ticket = client.post("/tickets", headers=auth, json={
        "subject": "Double charge", "body": "I was charged twice. Contact person@example.com.",
    }).json()
    path = "/tickets/" + ticket["ticket_id"]
    completed = run(client, auth, path + "/triage")
    assert len(requests) == 2
    assert completed["trace"]["attempts"] == 2
    assert completed["trace"]["classification_source"] == "llm"
    assert "KB-BILLING-001" in completed["trace"]["retrieved_document_ids"]
    assert completed["result"]["triage"]["priority"] == "urgent"
    assert completed["result"]["recommended_actions"] == ["escalate_to_human"]
    assert client.get(path, headers=auth).json()["triage"] == completed["result"]["triage"]


def test_openrouter_rejects_unvalidated_model_output(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_backup_model", "")
    def respond(request):
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": '{"category":"invented"}'},
        }]})

    model = OpenRouter("test-key", "example/model", httpx.MockTransport(respond))
    with pytest.raises(ValidationError):
        model.triage("Can you help me with an order?")


def test_exhausted_triage_retries_leave_ticket_unchanged(client, monkeypatch):
    monkeypatch.setattr(settings, "openrouter_backup_model", "")
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    model = OpenRouter("test-key", "example/model", transport)
    monkeypatch.setattr("trustdesk.jobs.provider", lambda: model)
    auth = sign_in(client, "agent")
    path = "/tickets/tkt_9008"
    queued = client.post(path + "/triage", headers=auth)
    assert queued.status_code == 202
    failed = client.get("/agent-runs/" + queued.json()["id"], headers=auth).json()
    assert failed["status"] == "failed"
    assert failed["trace"]["attempts"] == 3
    assert failed["trace"]["error_type"] == "HTTPStatusError"
    assert failed["result"] is None
    assert client.get(path, headers=auth).json()["triage"] is None


@pytest.mark.parametrize("failure", ["timeout", "rate_limit", "invalid_output"])
def test_openrouter_tries_backup_after_primary_failure(monkeypatch, failure):
    monkeypatch.setattr(settings, "openrouter_backup_model", "example/backup")
    payloads = []
    valid_content = json.dumps({
        "category": "refund", "priority": "low", "sentiment": "neutral", "escalate": False,
    })

    def respond(request):
        payload = json.loads(request.content)
        payloads.append(payload)
        content = valid_content
        if payload["model"] == "example/primary":
            if failure == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            if failure == "rate_limit":
                return httpx.Response(429)
            content = '{"category":"invented"}'
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": content},
        }]})

    gateway = OpenRouter("test-key", "example/primary", httpx.MockTransport(respond))
    assert gateway.triage("Where is my refund?").category == "refund"
    primary, backup = payloads
    assert primary["model"] == "example/primary"
    assert backup == {**primary, "model": "example/backup"}


@pytest.mark.parametrize("statuses", [(401,), (503, 503)])
def test_openrouter_bounds_backup_attempts(monkeypatch, statuses):
    monkeypatch.setattr(settings, "openrouter_backup_model", "example/backup")
    models = []

    def respond(request):
        models.append(json.loads(request.content)["model"])
        return httpx.Response(statuses[len(models) - 1])

    gateway = OpenRouter("test-key", "example/primary", httpx.MockTransport(respond))
    with pytest.raises(httpx.HTTPStatusError) as error:
        gateway.triage("Where is my refund?")
    assert error.value.response.status_code == statuses[-1]
    assert models == ["example/primary", "example/backup"][:len(statuses)]
