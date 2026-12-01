import logging
import re
import time
import asyncio
import os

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
from app.llm_understanding import (PROMPT_VERSION, StructuredOutputError, apply_draft,
                                  configured_provider, model_hardware)
from app.recommendation_ranking import rank_recommendations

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
    evaluation_run_id: str | None = Field(default=None, min_length=36, max_length=36)


class DiscoverySearchResponse(BaseModel):
    session_id: str
    query_id: str
    query_schema_version: str
    embedding_space_id: str
    retrieval_configuration_version: str
    retrieval_mode: str
    catalog_state: str
    latency_ms: float
    query_embedding_ms: float | None = None
    query_embedding_inference_ms: float | None = None
    embedding_model_load_ms: float | None = None
    embedding_hardware: dict | None = None
    results: list[dict]
    message: str | None = None
    unverified_exclusions: list[str] = Field(default_factory=list)


class SimilarMoviesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    movie_id: str = Field(min_length=36, max_length=36)
    limit: int = Field(default=10, ge=1, le=20)
    embedding_space_id: str | None = None


class ForYouRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(min_length=36, max_length=36)
    preferred_movie_ids: list[str] = Field(min_length=1, max_length=20)
    excluded_movie_ids: list[str] = Field(default_factory=list, max_length=100)
    limit: int = Field(default=10, ge=1, le=20)
    embedding_space_id: str | None = None


class CatalogMovieSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=200)
    limit: int = Field(default=10, ge=1, le=20)
    embedding_space_id: str | None = None


class EvaluationInterpretRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    test_case_id: str = Field(min_length=1, max_length=120)
    dataset_version: str | None = Field(default=None, max_length=80)
    query: str = Field(min_length=2, max_length=500)
    session_id: str = Field(min_length=16, max_length=80)
    include_raw_output: bool = False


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
            connection.execute("SET LOCAL statement_timeout='30000ms'")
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
async def query_interpret(request: InterpretRequest) -> QueryIntent:
    intent = interpret_query(request.query, session_id=request.session_id, turn=request.turn)
    return await _apply_configured_understanding(intent, request.query)


@app.post("/internal/evaluation/query-understanding", tags=["evaluation"])
async def evaluation_query_understanding(request: EvaluationInterpretRequest) -> dict:
    """Explicit benchmark-only technical trace; ordinary discovery never stores raw output."""
    intent = interpret_query(request.query, session_id=request.session_id, turn=1)
    trace = {
        "test_case_id": request.test_case_id,
        "dataset_version": request.dataset_version,
        "provider": "deterministic",
        "model_id": None,
        "model_revision": None,
        "prompt_version": PROMPT_VERSION,
        "schema_valid": True,
        "evidence_span_valid": True,
        "deterministic_gate": {"gate_passed": True, "model_hard_candidates": 0,
                                "accepted_model_hard_conditions": 0, "softened_model_requirements": 0,
                                "rejected_model_exclusions": 0, "discarded_items_without_exact_evidence": 0},
        "inference_latency_ms": 0.0,
        "model_load_latency_ms": None,
        "input_token_count": None,
        "output_token_count": None,
        "hardware": {"platform": os.name, "logical_cpu_count": os.cpu_count()},
        "raw_model_output": None,
        "failure_category": None,
    }
    provider = configured_provider()
    if provider is not None:
        started = time.perf_counter()
        trace.update({"provider": "transformers", "model_id": provider.model_id,
                      "model_revision": provider.revision, "schema_valid": None,
                      "evidence_span_valid": None, "deterministic_gate": None})
        try:
            timeout = max(1.0, min(float(os.getenv("QUERY_MODEL_TIMEOUT_SECONDS", "45")), 180.0))
            draft, model_trace = await asyncio.wait_for(
                asyncio.to_thread(provider.interpret_with_trace, request.query), timeout=timeout)
            audit: dict = {}
            intent = apply_draft(intent, draft, model_id=provider.model_id,
                                 revision=provider.revision, audit=audit)
            evidence_items = [*draft.required, *draft.preferred, *draft.excluded,
                              *draft.narrative, *draft.reference_movies,
                              *(item for item in draft.uncertain if not isinstance(item, str))]
            evidence_valid = all(item.evidence_text.casefold() in request.query.casefold()
                                 for item in evidence_items)
            trace.update(model_trace)
            if not request.include_raw_output:
                trace["raw_model_output"] = None
            trace.update({"test_case_id": request.test_case_id,
                          "dataset_version": request.dataset_version,
                          "evidence_span_valid": evidence_valid,
                          "deterministic_gate": audit,
                          "failure_category": None})
            intent = intent.model_copy(update={"interpretation": intent.interpretation.model_copy(
                update={"provider": "transformers"})})
        except StructuredOutputError as exc:
            trace.update(exc.trace)
            trace.update({"test_case_id": request.test_case_id,
                          "dataset_version": request.dataset_version,
                          "evidence_span_valid": False,
                          "failure_category": "INVALID_STRUCTURED_OUTPUT"})
        except asyncio.TimeoutError:
            trace.update({"schema_valid": None, "evidence_span_valid": None,
                          "deterministic_gate": None, "failure_category": "MODEL_TIMEOUT",
                          "initialization_or_inference_elapsed_ms": round((time.perf_counter()-started)*1000, 3)})
        except Exception as exc:
            trace.update({"schema_valid": None, "evidence_span_valid": None,
                          "deterministic_gate": None, "failure_category": "MODEL_EXECUTION_ERROR",
                          "error_type": type(exc).__name__,
                          "initialization_or_inference_elapsed_ms": round((time.perf_counter()-started)*1000, 3),
                          })
    return {"intent": intent.model_dump(mode="json"), "technical_trace": trace}


async def _apply_configured_understanding(intent: QueryIntent, query: str) -> QueryIntent:
    provider = configured_provider()
    if provider is None:
        return intent
    started = time.perf_counter()
    try:
        timeout = max(1.0, min(float(os.getenv("QUERY_MODEL_TIMEOUT_SECONDS", "45")), 180.0))
        draft = await asyncio.wait_for(asyncio.to_thread(provider.interpret, query), timeout=timeout)
        intent = apply_draft(intent, draft, model_id=provider.model_id, revision=provider.revision)
        return intent.model_copy(update={"interpretation": intent.interpretation.model_copy(update={"provider": "transformers"})})
    except Exception as exc:
        logger.warning("query understanding fallback provider=transformers error_type=%s duration_ms=%.2f",
                       type(exc).__name__, (time.perf_counter()-started)*1000)
        return intent.model_copy(update={"interpretation": intent.interpretation.model_copy(update={"provider": "deterministic-fallback"})})


@app.post("/internal/query/validate", response_model=QueryIntent, tags=["query-understanding"])
def query_validate(intent: QueryIntent) -> QueryIntent:
    return intent


@app.post("/internal/query/refine", response_model=QueryIntent, tags=["query-understanding"])
async def query_refine(request: RefineRequest) -> QueryIntent:
    if request.intent.session_id != request.session_id:
        raise HTTPException(status_code=403, detail="session mismatch")
    try:
        intent = refine_intent(request.intent, request.query)
        return await _apply_configured_understanding(intent, request.query)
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
        connection.execute("SET statement_timeout='30000ms'")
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
        # Only remove results when a currently eligible source explicitly tags
        # the excluded genre. Missing metadata cannot prove the content absent.
        exclusion_groups = {
            "supernatural_horror": [["supernatural", "horror"]],
            "supernatural": [["supernatural"]],
            "horror": [["horror"]],
            "animation": [["animation"], ["animated"], ["anime"], ["cartoon"]],
            "romantic_comedy": [["romantic", "comedy"]],
            "romance": [["romance"], ["romantic"]],
        }
        supported_exclusions = [value for value in hard_exclusions if value in exclusion_groups]
        unverified_exclusions = [value for value in hard_exclusions if value not in exclusion_groups]
        if unsupported_required:
            return DiscoverySearchResponse(
                session_id=request.session_id, query_id=request.intent.query_id,
                query_schema_version=request.intent.schema_version, embedding_space_id=space["id"],
                retrieval_configuration_version="rrf-v1-k60", retrieval_mode="not_run",
                catalog_state="REQUIRED_CONDITION_UNSUPPORTED", latency_ms=round((time.perf_counter()-started)*1000,2),
                results=[], message="The catalog cannot verify one or more required conditions, so no movie is presented as meeting them.")

        filters: dict[str, object] = {}
        filters["excluded_genre_groups"] = [group for value in supported_exclusions
                                                for group in exclusion_groups[value]]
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
        # Embed the full user wording; structured terms supplement it through filters/ranking.
        query_text = request.intent.original_query
        retrieval_request = RetrievalRequest(query=query_text, limit=request.limit,
            embedding_space_id=space["id"], mode=mode, filters=RetrievalFilters(**filters))
        retrieval = RetrievalService(connection, provider).search(retrieval_request,
            evaluation_run_id=request.evaluation_run_id)
        results = []
        for row in retrieval["results"]:
            evidence = retrieval_repository.evidence_for_movie(row["movie_id"], space["template_version"])
            evidence_refs = [{"evidence_id": ref["evidence_id"], "source_key": ref["source_key"],
                              "evidence_key": ref["evidence_key"]} for ref in evidence]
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
            if hard_exclusions:
                warning = ("Catalog exclusions were applied only when a currently permitted source explicitly tags the movie. "
                           "An absent tag does not prove the excluded content is absent.")
                if unverified_exclusions:
                    warning += " The catalog cannot filter these unsupported exclusions: " + ", ".join(unverified_exclusions) + "."
                explanations.append({"kind": "exclusion_limit", "text": warning, "evidence": evidence_refs[:5]})
            results.append({**row, "evidence": evidence_refs, "explanations": explanations,
                            "unknown_attributes": [item.value for item in request.intent.excluded_attributes]})
        results = rank_recommendations(results, request.intent)
        state = "READY" if results else ("NO_ELIGIBLE_DOCUMENTS" if not eligible_documents else
                                         "NO_INDEXED_VECTORS" if not eligible_vectors else "NO_MATCHES")
        response = DiscoverySearchResponse(session_id=request.session_id, query_id=request.intent.query_id,
            query_schema_version=request.intent.schema_version, embedding_space_id=space["id"],
            retrieval_configuration_version="rrf-v1-k60", retrieval_mode=mode,
            catalog_state=state, latency_ms=round((time.perf_counter()-started)*1000,2),
            query_embedding_ms=retrieval.get("query_embedding_ms"),
            query_embedding_inference_ms=(getattr(provider, "last_inference_latency_ms", None) if request.evaluation_run_id else None),
            embedding_model_load_ms=(getattr(provider, "last_load_latency_ms", None) if request.evaluation_run_id else None),
            embedding_hardware=(provider.runtime_info() if request.evaluation_run_id and provider is not None else None),
            results=results,
            unverified_exclusions=hard_exclusions,
            message=("No source-permitted semantic documents are currently available for discovery." if state == "NO_ELIGIBLE_DOCUMENTS" else
                     "Eligible catalog documents exist, but no vectors are indexed for the active space." if state == "NO_INDEXED_VECTORS" else
                     ("Catalog-tag exclusions were applied where permitted metadata explicitly identified them. The catalog cannot prove that untagged movies lack those attributes." +
                      (" Unsupported exclusions were not applied: " + ", ".join(unverified_exclusions) + "." if unverified_exclusions else "")) if hard_exclusions else None))
        connection.commit()
        return response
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


@app.post("/internal/discovery/similar", tags=["discovery"])
def similar_movies(request: SimilarMoviesRequest) -> dict:
    """Find similar catalog movies from the selected movie's eligible semantic document."""
    started = time.perf_counter()
    connection = None
    try:
        import uuid
        seed_id = str(uuid.UUID(request.movie_id))
        connection = database_connection()
        with connection.transaction():
            connection.execute("SET LOCAL statement_timeout='30000ms'")
            spaces = [space for space in EmbeddingRepository(connection).list_spaces()
                      if space["lifecycle_state"] == "ACTIVE"]
            if request.embedding_space_id:
                spaces = [space for space in spaces if space["id"] == request.embedding_space_id]
            if len(spaces) != 1:
                raise HTTPException(status_code=503, detail="an explicit single active embedding space is required")
            space = EmbeddingRepository(connection).get_space(spaces[0]["id"], active=True)
            repo = RetrievalRepository(connection)
            eligible = repo._eligible_sql("sd")
            seed = connection.execute(f"""SELECT sd.document_text FROM movie_semantic_documents sd
                WHERE sd.movie_id=%s AND sd.template_version=%s AND sd.source_policy='PERMITTED'
                  AND NOT sd.stale AND sd.document_text IS NOT NULL AND {eligible}
                ORDER BY sd.created_at DESC,sd.id DESC LIMIT 1""",
                (seed_id, space["template_version"])).fetchone()
            if seed is None:
                raise HTTPException(status_code=404, detail="no eligible movie document is available")
            provider = _providers.get(space["id"])
            if provider is None:
                provider = TransformersEmbeddingProvider(EmbeddingSettings.from_space(space))
                _providers[space["id"]] = provider
            result = RetrievalService(connection, provider).search(RetrievalRequest(
                query=seed[0][:500], limit=min(request.limit + 5, 25),
                embedding_space_id=space["id"], mode="hybrid"))
            related = []
            for row in result["results"]:
                if row["movie_id"] == seed_id:
                    continue
                evidence = repo.evidence_for_movie(row["movie_id"], space["template_version"])
                refs = [{"evidence_id": item["evidence_id"], "source_key": item["source_key"],
                         "evidence_key": item["evidence_key"]} for item in evidence]
                if not refs:
                    continue
                related.append({**row, "evidence": refs,
                    "explanations": [{"kind": "semantic_similarity",
                        "text": "This movie ranked near the reference movie's source-permitted catalog document. Similarity does not establish shared plot facts.",
                        "evidence": refs[:5]}]})
                if len(related) >= request.limit:
                    break
        return {"reference_movie_id": seed_id, "embedding_space_id": space["id"],
                "retrieval_configuration_version": "rrf-v1-k60",
                "latency_ms": round((time.perf_counter()-started)*1000, 2), "results": related}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        logger.error("similar-movie retrieval failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="similar-movie service unavailable") from None
    finally:
        if connection is not None:
            connection.close()


@app.post("/internal/discovery/for-you", tags=["discovery"])
def discover_for_you(request: ForYouRequest) -> dict:
    """Create a transparent anonymous preference query from eligible liked/saved movies."""
    started = time.perf_counter()
    connection = None
    try:
        import uuid
        profile_id = str(uuid.UUID(request.profile_id))
        preferred = list(dict.fromkeys(str(uuid.UUID(value)) for value in request.preferred_movie_ids))
        excluded = list(dict.fromkeys(str(uuid.UUID(value)) for value in request.excluded_movie_ids))
        connection = database_connection()
        with connection.transaction():
            connection.execute("SET LOCAL statement_timeout='30000ms'")
            spaces = [space for space in EmbeddingRepository(connection).list_spaces()
                      if space["lifecycle_state"] == "ACTIVE"]
            if request.embedding_space_id:
                spaces = [space for space in spaces if space["id"] == request.embedding_space_id]
            if len(spaces) != 1:
                raise HTTPException(status_code=503, detail="an explicit single active embedding space is required")
            space = EmbeddingRepository(connection).get_space(spaces[0]["id"], active=True)
            repo = RetrievalRepository(connection)
            eligible = repo._eligible_sql("sd")
            rows = connection.execute(f"""SELECT DISTINCT ON (sd.movie_id) sd.movie_id::text,sd.document_text
                FROM movie_semantic_documents sd WHERE sd.movie_id=ANY(%s::uuid[])
                  AND sd.template_version=%s AND sd.source_policy='PERMITTED' AND NOT sd.stale
                  AND sd.document_text IS NOT NULL AND {eligible}
                ORDER BY sd.movie_id,sd.created_at DESC,sd.id DESC""",
                (preferred, space["template_version"])).fetchall()
            if not rows:
                raise HTTPException(status_code=409, detail="no eligible liked or saved movie documents are available")
            query = " ".join(str(row[1])[:240] for row in rows)[:500]
            provider = _providers.get(space["id"])
            if provider is None:
                provider = TransformersEmbeddingProvider(EmbeddingSettings.from_space(space))
                _providers[space["id"]] = provider
            result = RetrievalService(connection, provider).search(RetrievalRequest(
                query=query, limit=min(request.limit + len(preferred) + len(excluded), 50),
                embedding_space_id=space["id"], mode="hybrid"))
            related = []
            omitted = set(preferred) | set(excluded)
            for row in result["results"]:
                if row["movie_id"] in omitted:
                    continue
                evidence = repo.evidence_for_movie(row["movie_id"], space["template_version"])
                refs = [{"evidence_id": item["evidence_id"], "source_key": item["source_key"],
                         "evidence_key": item["evidence_key"]} for item in evidence]
                if not refs:
                    continue
                related.append({**row, "evidence": refs,
                    "explanations": [{"kind": "feedback_based_similarity",
                        "text": "Ranked from source-permitted catalog documents for movies you liked or saved in this browser. Similarity is not a factual claim.",
                        "evidence": refs[:5]}]})
                if len(related) >= request.limit:
                    break
        return {"profile_id": profile_id, "preference_movie_count": len(rows),
                "embedding_space_id": space["id"], "retrieval_configuration_version": "rrf-v1-k60",
                "latency_ms": round((time.perf_counter()-started)*1000, 2), "results": related}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        logger.error("feedback-based discovery failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="feedback-based discovery unavailable") from None
    finally:
        if connection is not None:
            connection.close()


@app.post("/internal/catalog/movies/search", tags=["catalog"])
def catalog_movie_search(request: CatalogMovieSearchRequest) -> dict:
    """Permission-aware title search used to choose a similar-movie reference."""
    connection = None
    try:
        connection = database_connection()
        with connection.transaction():
            connection.execute("SET LOCAL statement_timeout='10000ms'")
            spaces = [space for space in EmbeddingRepository(connection).list_spaces()
                      if space["lifecycle_state"] == "ACTIVE"]
            if request.embedding_space_id:
                spaces = [space for space in spaces if space["id"] == request.embedding_space_id]
            if len(spaces) != 1:
                raise HTTPException(status_code=503, detail="an explicit single active embedding space is required")
            space = spaces[0]
            rows = RetrievalRepository(connection).lexical(request.query, space, {}, request.limit)
        return {"query": request.query, "embedding_space_id": space["id"], "results": rows}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        logger.error("catalog movie search failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="catalog search unavailable") from None
    finally:
        if connection is not None:
            connection.close()
