from __future__ import annotations

import time
import hashlib
from typing import Any

from data_platform.embeddings.providers import EmbeddingProvider
from data_platform.embeddings.repository import EmbeddingRepository
from data_platform.retrieval.contracts import RetrievalRequest
from data_platform.retrieval.repository import RetrievalRepository


RETRIEVAL_CONFIG_VERSION = "rrf-v1-k60"
RRF_K = 60


class RetrievalService:
    def __init__(self, connection: Any, provider: EmbeddingProvider | None = None):
        self.connection = connection
        self.provider = provider
        self.spaces = EmbeddingRepository(connection)
        self.repository = RetrievalRepository(connection)

    def search(self, request: RetrievalRequest, *, evaluation_run_id: str | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        space = self.spaces.get_space(request.embedding_space_id, active=True)
        semantic_rows: list[dict[str, Any]] = []
        lexical_rows: list[dict[str, Any]] = []
        query_vector: list[float] | None = None
        query_embedding_ms: float | None = None
        candidate_limit = min((request.offset + request.limit) * 5, 1050)
        if request.mode in {"lexical", "hybrid"}:
            lexical_rows = self.repository.lexical(request.query, space, request.filters.model_dump(), candidate_limit)
        if request.mode in {"semantic", "hybrid"}:
            if self.provider is None:
                raise RuntimeError("semantic retrieval provider is not configured")
            embedding_started = time.perf_counter()
            query_vector = self.provider.embed_queries([request.query])[0]
            query_embedding_ms = round((time.perf_counter() - embedding_started) * 1000, 3)
            if evaluation_run_id:
                from data_platform.embeddings.providers import validate_vector
                validate_vector(query_vector, int(space["dimensions"]), require_unit_norm=True)
                vector_text = "[" + ",".join(str(float(value)) for value in query_vector) + "]"
                query_hash = hashlib.sha256(" ".join(request.query.casefold().split()).encode("utf-8")).hexdigest()
                self.connection.execute("""
                    INSERT INTO evaluation_query_embeddings
                      (run_id,query_hash,model_id,model_revision,embedding_space_id,dimensions,normalization,embedding,generation_ms)
                    VALUES (%s,%s,%s,%s,%s,%s,'L2',%s::vector,%s)
                    ON CONFLICT(run_id) DO UPDATE SET query_hash=excluded.query_hash,
                      model_id=excluded.model_id,model_revision=excluded.model_revision,
                      embedding_space_id=excluded.embedding_space_id,dimensions=excluded.dimensions,
                      normalization=excluded.normalization,embedding=excluded.embedding,
                      generation_ms=excluded.generation_ms,generated_at=now()
                    """, (evaluation_run_id, query_hash, space["model_name"], space["immutable_revision"],
                          space["id"], space["dimensions"], vector_text, query_embedding_ms))
            semantic_rows = self.repository.semantic(query_vector, space, request.filters.model_dump(), candidate_limit)
        sem_rank = {row["movie_id"]: i + 1 for i, row in enumerate(semantic_rows)}
        lex_rank = {row["movie_id"]: i + 1 for i, row in enumerate(lexical_rows)}
        data: dict[str, dict[str, Any]] = {}
        for row in [*semantic_rows, *lexical_rows]:
            data.setdefault(row["movie_id"], {"movie_id": row["movie_id"], "title": row["title"],
                "release_year": row.get("release_year"), "matched_fields": [], "match_signals": []})
            fields = row.get("matched_fields", [row["matched_field"]] if row.get("matched_field") else [])
            for field in fields:
                if field not in data[row["movie_id"]]["matched_fields"]:
                    data[row["movie_id"]]["matched_fields"].append(field)
        for movie_id, row in data.items():
            sr, lr = sem_rank.get(movie_id), lex_rank.get(movie_id)
            row["semantic_rank"] = sr
            row["lexical_rank"] = lr
            row["hybrid_rank"] = (1.0 / (RRF_K + sr) if sr else 0.0) + (1.0 / (RRF_K + lr) if lr else 0.0)
            row["match_signals"] = (["semantic_match"] if sr else []) + (["lexical_match"] if lr else []) + row["matched_fields"]
            row["embedding_space_id"] = space["id"]
            row["retrieval_configuration_version"] = RETRIEVAL_CONFIG_VERSION
        results = sorted(data.values(), key=lambda row: (-row["hybrid_rank"], row["title"].casefold(), row["movie_id"]))
        for rank, row in enumerate(results, 1):
            row["hybrid_rank"] = rank
        results = results[request.offset:request.offset + request.limit]
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        return {"query": request.query, "embedding_space_id": space["id"],
                "retrieval_configuration_version": RETRIEVAL_CONFIG_VERSION,
                "latency_ms": elapsed_ms, "query_embedding_ms": query_embedding_ms,
                "limit": request.limit, "offset": request.offset,
                "results": results}
