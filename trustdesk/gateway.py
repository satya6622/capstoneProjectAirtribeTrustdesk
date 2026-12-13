"""Per-job accounting and process-local HTTP connection and outage management."""
import json
import os
from contextvars import ContextVar
from functools import lru_cache
from threading import Lock
from time import monotonic

import httpx

from .settings import settings

calls = ContextVar("calls", default=None)
budget = ContextVar("budget", default=None)
failures = {}
lock = Lock()


class BudgetExceeded(ValueError):
    pass


def input_limit():
    window = settings.context_tokens
    if settings.openrouter_backup_model:
        window = min(window, settings.backup_context_tokens)
    return window - 512 - 256  # completion plus message framing


def size(data):
    # Conservative byte bound for byte-level tokenizers, including JSON escaping.
    return len(json.dumps(data).encode())


@lru_cache(maxsize=2)
def client(pid):
    return httpx.Client(timeout=settings.provider_timeout)


def post(url, headers, payload, transport=None, *, fallback=False):
    kind = "embedding" if "input" in payload else "chat"
    if kind == "chat" and size(payload) > input_limit():
        raise BudgetExceeded("Chat input exceeds configured context")
    if kind == "embedding" and len(payload["input"].encode()) > 8191:
        raise BudgetExceeded("Embedding input too long")
    history = calls.get()
    if history is not None and budget.get() is not None and len(history) >= budget.get():
        raise BudgetExceeded("Run request budget exhausted")
    key = (os.getpid(), url, payload["model"])
    started = monotonic()
    if transport is None:
        with lock:
            count, until = failures.get(key, (0, 0))
            if until > started:
                raise httpx.ConnectError("Model circuit open")
            if until:
                failures.pop(key, None)
    entry = {"kind": kind, "model": payload["model"], "fallback": fallback,
             "gateway": "backup" if fallback and settings.backup_chat_url else "openrouter"}
    if history is not None:
        history.append(entry)
    try:
        if transport is None:
            response = client(os.getpid()).post(url, headers=headers, json=payload)
        else:
            with httpx.Client(timeout=settings.provider_timeout, transport=transport) as mock:
                response = mock.post(url, headers=headers, json=payload)
        entry["status"] = response.status_code
        response.raise_for_status()
        body = response.json()
        if isinstance(body, dict):
            if isinstance(body.get("model"), str):
                entry["served_model"] = body["model"][:120]
            usage = body.get("usage") or {}
            if isinstance(usage, dict):
                for field in ("prompt_tokens", "completion_tokens", "total_tokens", "cost"):
                    value = usage.get(field)
                    if isinstance(value, (float, int)) and 0 <= value < float("inf"):
                        entry[field] = value
        if transport is None:
            with lock:
                failures.pop(key, None)
        return response
    except httpx.HTTPError as exc:
        entry["error"] = type(exc).__name__
        if transport is None and (isinstance(exc, httpx.TransportError) or
                                  entry.get("status") in (408, 429) or entry.get("status", 0) >= 500):
            with lock:
                count = failures.get(key, (0, 0))[0] + 1
                failures[key] = (count, monotonic() + settings.circuit_seconds
                                 if count >= settings.circuit_failures else 0)
        raise
    finally:
        entry["latency_ms"] = round((monotonic() - started) * 1000, 2)


def usage(history):
    metrics = {"calls": history, "latency_ms": round(sum(c["latency_ms"] for c in history), 2)}
    for field in ("total_tokens", "cost"):
        values = [c[field] for c in history if field in c]
        metrics[field] = sum(values) if values or not history else None
        metrics[field + "_complete"] = len(values) == len(history)
    return metrics
