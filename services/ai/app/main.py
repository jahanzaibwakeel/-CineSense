import logging
import re
import time

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from data_platform.database import database_connection
from data_platform.embeddings.config import EmbeddingSettings
from data_platform.embeddings.providers import TransformersEmbeddingProvider
from data_platform.embeddings.repository import EmbeddingRepository
from data_platform.retrieval.contracts import RetrievalRequest
from data_platform.retrieval.service import RetrievalService
from data_platform.retrieval.repository import RetrievalRepository
from data_platform.retrieval.contracts import RetrievalFilters
from app.query_understanding import (InterpretRequest, QueryIntent, RefineRequest, ResolveRequest,
                                     interpret_query, refine_intent, resolve_clarification)

app = FastAPI(title="CineSense AI Service", version="0.1.0")
logger = logging.getLogger("cinesense.ai.retrieval")
_providers: dict[str, TransformersEmbeddingProvider] = {}


class RetrievalResult(BaseModel):
    movie_id: str
    title: str
    release_year: int | None
    semantic_rank: int | None
    lexical_rank: int | None
    hybrid_rank: int
    matched_fields: list[str]
    match_signals: list[str]
    embedding_space_id: str
    retrieval_configuration_version: str


class RetrievalResponse(BaseModel):
    query: str
    embedding_space_id: str
    retrieval_configuration_version: str
    latency_ms: float
    limit: int
    offset: int
    results: list[RetrievalResult]


class DiscoverySearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=16, max_length=80)
    intent: QueryIntent
    limit: int = Field(default=10, ge=1, le=20)
    embedding_space_id: str | None = None


class DiscoverySearchResponse(BaseModel):
    session_id: str
    query_id: str
    query_schema_version: str
    embedding_space_id: str
    retrieval_configuration_version: str
    retrieval_mode: str
    catalog_state: str
    latency_ms: float
    results: list[dict]
    message: str | None = None


@app.get("/health", tags=["operations"])
def health() -> dict[str, str]:
    """Report whether the AI service is responding."""
    return {"status": "ok", "service": "ai"}


@app.get("/ready", tags=["operations"])
def readiness() -> dict[str, str]:
    """Check database connectivity without initializing or downloading a model."""
    connection = None
    try:
        connection = database_connection()
        connection.execute("SELECT 1")
        return {"status": "ready", "database": "ok", "model": "lazy"}
    except Exception as exc:
        logger.warning("AI service readiness failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="database unavailable") from None
    finally:
        if connection is not None:
            connection.close()


@app.post("/internal/retrieval/search", response_model=RetrievalResponse, tags=["retrieval"])
def retrieval_search(request: RetrievalRequest) -> dict:
    """Search eligible movies using an explicitly selected active embedding space."""
    started = time.perf_counter()
    connection = None
    try:
        connection = database_connection()
        with connection.transaction():
            connection.execute("SET LOCAL statement_timeout='5000ms'")
            space = EmbeddingRepository(connection).get_space(request.embedding_space_id, active=True)
            provider = None
            if request.mode != "lexical":
                provider = _providers.get(space["id"])
                if provider is None:
                    provider = TransformersEmbeddingProvider(EmbeddingSettings.from_space(space))
                    _providers[space["id"]] = provider
            result = RetrievalService(connection, provider).search(request)
        logger.info("retrieval completed mode=%s space=%s results=%d duration_ms=%.2f",
                    request.mode, space["id"], len(result["results"]),
                    (time.perf_counter() - started) * 1000)
        return result
    except ValueError as exc:
        message = str(exc)
        status = 404 if message in {"embedding space was not found", "embedding space must be ACTIVE before indexing or retrieval"} else 422
        raise HTTPException(status_code=status, detail=message) from None
    except RuntimeError as exc:
        logger.warning("retrieval unavailable: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="retrieval provider unavailable") from None
    except Exception as exc:
        logger.error("retrieval failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="retrieval service unavailable") from None
    finally:
        if connection is not None:
            connection.close()


@app.post("/internal/query/interpret", response_model=QueryIntent, tags=["query-understanding"])
def query_interpret(request: InterpretRequest) -> QueryIntent:
    return interpret_query(request.query, session_id=request.session_id, turn=request.turn)


@app.post("/internal/query/validate", response_model=QueryIntent, tags=["query-understanding"])
def query_validate(intent: QueryIntent) -> QueryIntent:
    return intent


@app.post("/internal/query/refine", response_model=QueryIntent, tags=["query-understanding"])
def query_refine(request: RefineRequest) -> QueryIntent:
    if request.intent.session_id != request.session_id:
        raise HTTPException(status_code=403, detail="session mismatch")
    try:
        return refine_intent(request.intent, request.query)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.post("/internal/query/resolve", response_model=QueryIntent, tags=["query-understanding"])
def query_resolve(request: ResolveRequest) -> QueryIntent:
    try:
        return resolve_clarification(request.intent, request.clarification_id, request.answer)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.post("/internal/discovery/search", response_model=DiscoverySearchResponse, tags=["discovery"])
def discovery_search(request: DiscoverySearchRequest) -> DiscoverySearchResponse:
    if request.intent.session_id != request.session_id:
        raise HTTPException(status_code=403, detail="session mismatch")
    if request.intent.clarification_needs:
        raise HTTPException(status_code=409, detail="resolve the clarification before searching")
    started = time.perf_counter()
    connection = None
    try:
        connection = database_connection()
        connection.execute("SET statement_timeout='5000ms'")
        spaces = [space for space in EmbeddingRepository(connection).list_spaces()
                  if space["lifecycle_state"] == "ACTIVE"]
        if request.embedding_space_id:
            spaces = [space for space in spaces if space["id"] == request.embedding_space_id]
        if len(spaces) != 1:
            raise HTTPException(status_code=503, detail="an explicit single active embedding space is required")
        space = EmbeddingRepository(connection).get_space(spaces[0]["id"], active=True)
        retrieval_repository = RetrievalRepository(connection)
        eligible_sql = retrieval_repository._eligible_sql("sd")
        eligible_documents = connection.execute(f"""SELECT count(*) FROM movie_semantic_documents sd
            WHERE sd.template_version=%s AND sd.source_policy='PERMITTED' AND NOT sd.stale
              AND sd.document_text IS NOT NULL AND {eligible_sql}""",
            (space["template_version"],)).fetchone()[0]
        eligible_vectors = connection.execute(f"""SELECT count(*) FROM movie_semantic_documents sd
            JOIN movie_embeddings me ON me.semantic_document_id=sd.id AND me.embedding_space_id=%s
            WHERE sd.template_version=%s AND sd.source_policy='PERMITTED' AND NOT sd.stale
              AND sd.document_text IS NOT NULL AND {eligible_sql}""",
            (space["id"], space["template_version"])).fetchone()[0]

        hard_exclusions = list(dict.fromkeys([item.value for item in request.intent.excluded_attributes]))
        unsupported_required = [item for item in request.intent.required_constraints
                                if item.kind not in {"genre", "release_year", "language"}]
        if hard_exclusions:
            return DiscoverySearchResponse(
                session_id=request.session_id, query_id=request.intent.query_id,
                query_schema_version=request.intent.schema_version, embedding_space_id=space["id"],
                retrieval_configuration_version="rrf-v1-k60", retrieval_mode="not_run",
                catalog_state="EXCLUSION_STATUS_UNVERIFIABLE", latency_ms=round((time.perf_counter()-started)*1000,2),
                results=[], message="The catalog cannot currently verify that a result satisfies every exclusion, so no movie is presented as compliant.")
        if unsupported_required:
            return DiscoverySearchResponse(
                session_id=request.session_id, query_id=request.intent.query_id,
                query_schema_version=request.intent.schema_version, embedding_space_id=space["id"],
                retrieval_configuration_version="rrf-v1-k60", retrieval_mode="not_run",
                catalog_state="REQUIRED_CONDITION_UNSUPPORTED", latency_ms=round((time.perf_counter()-started)*1000,2),
                results=[], message="The catalog cannot verify one or more required conditions, so no movie is presented as meeting them.")

        filters: dict[str, object] = {}
        allowed_genres = {"Action", "Adventure", "Animation", "Comedy", "Crime", "Documentary", "Drama",
                          "Family", "Fantasy", "History", "Horror", "Music", "Mystery", "Romance", "Science Fiction",
                          "TV Movie", "Thriller", "War", "Western"}
        required_genres = [item.display_text for item in request.intent.required_constraints if item.kind == "genre"]
        if required_genres:
            if any(value not in allowed_genres for value in required_genres):
                raise HTTPException(status_code=422, detail="unsupported required genre")
            filters["genres"] = required_genres
        for item in request.intent.required_constraints:
            if item.kind == "release_year" and item.numeric_value is not None:
                if item.operator == "lte":
                    filters["release_year_to"] = item.numeric_value
                elif item.operator == "gte":
                    filters["release_year_from"] = item.numeric_value
                elif item.operator == "eq":
                    filters["release_year_from"] = item.numeric_value
                    filters["release_year_to"] = item.numeric_value
            elif item.kind == "language":
                language = item.value
                if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?", language):
                    raise HTTPException(status_code=422, detail="unsupported language filter")
                filters["language"] = language

        mode = "hybrid" if eligible_vectors else "lexical"
        provider = None
        if mode == "hybrid":
            provider = _providers.get(space["id"])
            if provider is None:
                provider = TransformersEmbeddingProvider(EmbeddingSettings.from_space(space))
                _providers[space["id"]] = provider
        positive_items = [*request.intent.required_constraints, *request.intent.preferred_attributes]
        query_text = " ".join(item.display_text for item in positive_items).strip()
        if not query_text:
            query_text = "movie discovery" if hard_exclusions else request.intent.normalized_query
        retrieval_request = RetrievalRequest(query=query_text, limit=request.limit,
            embedding_space_id=space["id"], mode=mode, filters=RetrievalFilters(**filters))
        retrieval = RetrievalService(connection, provider).search(retrieval_request)
        results = []
        for row in retrieval["results"]:
            evidence = connection.execute("""SELECT DISTINCT er.id::text,cs.source_key,er.evidence_key
                FROM movie_semantic_documents sd
                JOIN movie_embeddings me ON me.semantic_document_id=sd.id AND me.embedding_space_id=%s
                JOIN semantic_document_sources sds ON sds.semantic_document_id=sd.id
                JOIN movie_semantic_document_evidence mde ON mde.semantic_document_id=sd.id
                JOIN evidence_records er ON er.id=mde.evidence_record_id
                JOIN source_records sr ON sr.id=er.source_record_id AND sr.id=sds.source_record_id
                JOIN catalog_sources cs ON cs.id=sds.catalog_source_id
                WHERE sd.movie_id=%s AND sd.template_version=%s AND sd.source_policy='PERMITTED'
                  AND NOT sd.stale AND sd.document_text IS NOT NULL AND """ + retrieval_repository._eligible_sql("sd"),
                (space["id"], row["movie_id"], space["template_version"])).fetchall()
            evidence_refs = [{"evidence_id": ref[0], "source_key": ref[1], "evidence_key": ref[2]} for ref in evidence]
            if not evidence_refs:
                continue
            fields = row.get("matched_fields", [])
            explanations = []
            if "title" in fields:
                explanations.append({"kind": "catalog_match_signal", "text": "The permitted catalog title matched part of the query.", "evidence": evidence_refs[:5]})
            if "narrative_metadata" in fields or row.get("semantic_rank") is not None:
                explanations.append({"kind": "semantic_relevance", "text": "The permitted catalog document ranked for the description; this is relevance, not proof of a specific plot fact.", "evidence": evidence_refs[:5]})
            if not explanations and fields:
                explanations.append({"kind": "catalog_match_signal", "text": "A permitted catalog field matched the query.", "evidence": evidence_refs[:5]})
            results.append({**row, "evidence": evidence_refs, "explanations": explanations,
                            "unknown_attributes": [item.value for item in request.intent.excluded_attributes]})
        state = "READY" if results else ("NO_ELIGIBLE_DOCUMENTS" if not eligible_documents else
                                         "NO_INDEXED_VECTORS" if not eligible_vectors else "NO_MATCHES")
        return DiscoverySearchResponse(session_id=request.session_id, query_id=request.intent.query_id,
            query_schema_version=request.intent.schema_version, embedding_space_id=space["id"],
            retrieval_configuration_version="rrf-v1-k60", retrieval_mode=mode,
            catalog_state=state, latency_ms=round((time.perf_counter()-started)*1000,2),
            results=results, message=("No source-permitted semantic documents are currently available for discovery." if state == "NO_ELIGIBLE_DOCUMENTS" else
                                      "Eligible catalog documents exist, but no vectors are indexed for the active space." if state == "NO_INDEXED_VECTORS" else None))
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        logger.error("discovery search failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="discovery service unavailable") from None
    finally:
        if connection is not None:
            connection.close()
