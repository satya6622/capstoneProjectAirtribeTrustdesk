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
        assert str(request.url) == OpenRouter.endpoint
        assert request.headers["authorization"] == "Bearer test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "example/model"
        assert payload["provider"]["require_parameters"]
        requests.append(payload)
        if "tools" in payload:
            assert [tool["function"]["name"] for tool in payload["tools"]] == ["start_refund_review"]
            message = {"tool_calls": [{"type": "function", "function": {
                "name": "start_refund_review", "arguments": "{}",
            }}]}
            finish = "tool_calls"
        else:
            schema = payload["response_format"]["json_schema"]
            assert schema["strict"]
            assert schema["schema"]["additionalProperties"] is False
            result = {
                "SearchTerms": {"terms": ["charge"]},
                "DraftReview": {"supported": True, "greeting": "none"},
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
    assert len(requests) == 3
    assert client.get("/tickets/tkt_9008", headers=auth).json()["actions"] == []
    assert run(client, auth, "/tickets/tkt_9006/draft-reply")["trace"]["guardrail"] == "prompt_injection"
    assert len(requests) == 3


def test_openrouter_rejects_unvalidated_model_output():
    def respond(request):
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": '{"category":"invented"}'},
        }]})

    model = OpenRouter("test-key", "example/model", httpx.MockTransport(respond))
    with pytest.raises(ValidationError):
        model.triage("Can you help me with an order?")
