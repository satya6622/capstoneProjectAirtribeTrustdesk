import math
import re
from collections import defaultdict
from functools import lru_cache
from time import monotonic

import httpx
from sqlalchemy import func, literal, literal_column, or_, select, tuple_, union_all

from .db import Chunk, Document
from .ingest import POLICIES, SCANNER_REVISION, SECURITY_PLAYBOOK_ID
from .settings import settings


@lru_cache
def cross_encoder():
    from sentence_transformers import CrossEncoder
    return CrossEncoder("cross-encoder/ms-marco-MiniLM-L6-v2")


def trusted_policies():
    sources = [(doc_id, f"{stem}.md") for stem, doc_id in POLICIES.items()]
    trusted = select(Document.id, Document.source).where(
        Document.trusted.is_(True), tuple_(Document.id, Document.source).in_(sources)
    )
    if settings.local_safety_models:
        trusted = trusted.where(or_(
            Document.id == SECURITY_PLAYBOOK_ID,
            Document.ingestion_metadata["safety"].as_string() == SCANNER_REVISION,
        ))
    return trusted


def policy_sections(session, document_id, sections):
    trusted = trusted_policies().where(Document.id == document_id).with_only_columns(Document.id)
    return session.scalars(select(Chunk).where(
        Chunk.doc_id.in_(trusted),
        or_(*(Chunk.text.startswith(f"## {section}\n", autoescape=True) for section in sorted(sections))),
    ).order_by(Chunk.id).execution_options(populate_existing=True)).all()


def release_reader(session):
    # Only the worker's read-only session may release its snapshot here.
    if session.info.get("reader") and session.in_transaction():
        session.commit()


def search(session, query, model=None, limit=None, *, semantic_query=None, diagnostics=None):
    started = monotonic()
    limit = limit or settings.retrieval_k
    info = diagnostics if diagnostics is not None else {}
    info.update(mode="lexical", reranker="rrf", k=limit)
    details = defaultdict(dict)
    embedding = None
    trusted = select(Chunk).where(Chunk.doc_id.in_(trusted_policies().with_only_columns(Document.id)))
    if session.bind.dialect.name == "postgresql":
        language = literal_column("'english'")
        vector = func.to_tsvector(language, Chunk.text)
        terms = func.websearch_to_tsquery(language, query)
        keyword = trusted.where(vector.op("@@")(terms))
        rank = func.ts_rank_cd(vector, terms)
        info["mode"] = "keyword"
        if model:
            release_reader(session)
            try:
                embedding = model.embed(semantic_query or query.replace(" OR ", " "), "RETRIEVAL_QUERY")
                if embedding is not None and (len(embedding) != 768 or not all(map(math.isfinite, embedding))
                                               or not any(embedding)):
                    raise ValueError("Unusable query vector")
            except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError) as exc:
                embedding = None
                info["degraded"] = type(exc).__name__
        keyword = keyword.where(rank >= settings.min_keyword_rank)
        if embedding is None:
            rankings = [[]]
            for chunk, score in session.execute(keyword.add_columns(rank).order_by(
                    rank.desc(), Chunk.id).limit(settings.candidate_limit)):
                rankings[0].append(chunk)
                details[chunk.id]["keyword_score"] = float(score)
        else:
            distance = Chunk.embedding.cosine_distance(embedding)
            # Both rankings must see the same committed document and chunk versions.
            keyword_hits = keyword.with_only_columns(
                Chunk.id, literal(0).label("ranking"), (-rank).label("score")
            ).order_by(rank.desc(), Chunk.id).limit(settings.candidate_limit)
            semantic_hits = trusted.join(Document, Document.id == Chunk.doc_id).with_only_columns(
                Chunk.id, literal(1).label("ranking"), distance.label("score")
            ).where(
                Chunk.embedding.is_not(None),
                Document.ingestion_metadata["embedding_provider"].as_string() == settings.active_provider,
                Document.ingestion_metadata["embedding_model"].as_string() == settings.openrouter_embedding_model,
            ).order_by(distance, Chunk.id).limit(settings.candidate_limit)
            hits = union_all(keyword_hits, semantic_hits).subquery()
            rows = session.execute(
                select(Chunk, hits.c.ranking, hits.c.score).join(hits, Chunk.id == hits.c.id)
                .order_by(hits.c.ranking, hits.c.score, Chunk.id)
            )
            rankings = [[], []]
            for chunk, ranking, score in rows:
                if ranking and (not math.isfinite(score) or score > settings.max_cosine_distance):
                    continue
                details[chunk.id]["cosine_distance" if ranking else "keyword_score"] = float(score if ranking else -score)
                rankings[ranking].append(chunk)
            if rankings[1]:
                info["mode"] = "hybrid" if rankings[0] else "semantic"
            else:
                info["degraded"] = "no_accepted_vectors"
    else:
        words = set(re.findall(r"[a-z]{3,}", query.lower()))
        candidates = session.scalars(trusted).all()
        scored = [(len(words & set(re.findall(r"[a-z]{3,}", chunk.text.lower()))), chunk) for chunk in candidates]
        rankings = [[chunk for score, chunk in sorted(scored, key=lambda row: (-row[0], row[1].id)) if score][:settings.candidate_limit]]

    scores = defaultdict(float)
    chunks = {}
    release_reader(session)
    info["branch_counts"] = [len(rows) for rows in rankings]
    for branch, ranking in enumerate(rankings):
        for position, chunk in enumerate(ranking, 1):
            details[chunk.id]["semantic_rank" if branch else "keyword_rank"] = position
            chunks[chunk.id] = chunk
            weight = settings.semantic_weight if branch else 1
            scores[chunk.id] += weight / (settings.rrf_constant + position)
    candidates = [chunks[key] for key in sorted(scores, key=lambda key: (-scores[key], key))]
    rerank_start = monotonic()
    if settings.local_reranker and candidates:
        info["reranker"] = "cross-encoder/ms-marco-MiniLM-L6-v2"
        relevance = cross_encoder().predict([(semantic_query or query, chunk.text) for chunk in candidates])
        for chunk, score in zip(candidates, relevance):
            details[chunk.id]["rerank_score"] = float(score)
        candidates = [chunk for _, chunk in sorted(zip(relevance, candidates), key=lambda pair: -pair[0])]
    elif semantic_query and candidates and settings.heading_bonus:
        # Blend heading matches with the fused score.
        terms = set(re.findall(r"[a-z]{3,}", query.lower()))
        def heading_score(chunk):
            heading = chunk.text.partition("\n")[0].lower()
            return len(terms.intersection(re.findall(r"[a-z]{3,}", heading)))
        info["reranker"] = "rrf_heading"
        for chunk in candidates:
            details[chunk.id]["rerank_score"] = scores[chunk.id] + min(3, heading_score(chunk)) * settings.heading_bonus
        candidates.sort(key=lambda c: details[c.id]["rerank_score"], reverse=True)
    info["rerank_ms"] = round((monotonic() - rerank_start) * 1000, 2)
    info["ranking"] = [{"chunk_id": c.id, "rrf": round(scores[c.id], 8), **details[c.id]}
                       for c in candidates[:limit]]
    info["elapsed_ms"] = round((monotonic() - started) * 1000, 2)
    return candidates[:limit]
