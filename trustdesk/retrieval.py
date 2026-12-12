import re
from collections import defaultdict
from functools import lru_cache

from sqlalchemy import func, literal_column, select

from .db import Chunk, Document
from .settings import settings


@lru_cache
def cross_encoder():
    from sentence_transformers import CrossEncoder
    return CrossEncoder("cross-encoder/ms-marco-MiniLM-L6-v2")


def search(session, query, model=None, limit=8):
    trusted = select(Chunk).join(Document).where(Document.trusted.is_(True))
    if session.bind.dialect.name == "postgresql":
        language = literal_column("'english'")
        vector = func.to_tsvector(language, Chunk.text)
        terms = func.websearch_to_tsquery(language, query)
        keyword = session.scalars(
            trusted.where(vector.op("@@")(terms)).order_by(func.ts_rank_cd(vector, terms).desc(), Chunk.id).limit(30)
        ).all()
    else:
        words = set(re.findall(r"[a-z]{3,}", query.lower()))
        candidates = session.scalars(trusted).all()
        scored = [(len(words & set(re.findall(r"[a-z]{3,}", chunk.text.lower()))), chunk) for chunk in candidates]
        keyword = [chunk for score, chunk in sorted(scored, key=lambda row: (-row[0], row[1].id)) if score][:30]

    rankings = [keyword]
    if model and session.bind.dialect.name == "postgresql":
        embedding = model.embed(query.replace(" OR ", " "), "RETRIEVAL_QUERY")
    else:
        embedding = None
    if embedding is not None:
        rankings.append(session.scalars(
            trusted.where(Chunk.embedding.is_not(None)).order_by(Chunk.embedding.cosine_distance(embedding)).limit(30)
        ).all())

    scores = defaultdict(float)
    chunks = {}
    for ranking in rankings:
        for position, chunk in enumerate(ranking, 1):
            chunks[chunk.id] = chunk
            scores[chunk.id] += 1 / (60 + position)
    candidates = [chunks[key] for key in sorted(scores, key=lambda key: (-scores[key], key))]
    if settings.local_reranker and candidates:
        relevance = cross_encoder().predict([(query, chunk.text) for chunk in candidates])
        candidates = [chunk for _, chunk in sorted(zip(relevance, candidates), key=lambda pair: -pair[0])]
    return candidates[:limit]
