"""Compare rankings on the same candidates with no generative model calls."""
import json
from statistics import mean
from time import monotonic

from .agent import safety_triage, triage_query
from .guardrails import redact, screen
from .ingest import DATA
from .retrieval import search


def benchmark(session, model):
    cases = []
    for line in (DATA / "retrieval_eval.jsonl").read_text().splitlines():
        case = json.loads(line)
        text = redact(case["query"])
        diagnostics = {}
        guarded = safety_triage(text, screen(text))
        start = monotonic()
        rows = search(session, triage_query(text, {}), None if guarded else model,
                      semantic_query=text, diagnostics=diagnostics, limit=8)
        target = next((i for i, chunk in enumerate(rows, 1)
                       if chunk.doc_id == case.get("document")
                       and chunk.text.startswith(f"## {case['section']}\n")), None)
        cases.append({"section": case["section"], "rank": target, "accepted": len(rows),
                      "latency_ms": round((monotonic() - start) * 1000, 2), "retrieval": diagnostics})
    positive = [c for c in cases if c["section"]]
    negative = [c for c in cases if not c["section"]]
    return {"cases": cases, "scores": {
        "section_recall_at_8": mean(bool(c["rank"]) for c in positive),
        "reciprocal_rank": mean(1 / c["rank"] if c["rank"] else 0 for c in positive),
        "unrelated_rejection": mean(not c["accepted"] for c in negative),
        "mean_latency_ms": mean(c["latency_ms"] for c in cases),
    }}
