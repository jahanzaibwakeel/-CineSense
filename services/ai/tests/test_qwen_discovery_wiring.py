from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient

from app.llm_understanding import (
    DEFAULT_REVISION,
    DEFAULT_MODEL,
    ExtractedItem,
    IntentDraft,
)
from app.main import (
    DiscoverySearchRequest,
    InterpretRequest,
    discovery_search,
    query_interpret,
    query_refine,
)
from app.query_understanding import RefineRequest, interpret_query
from app.main import app


class FixedProvider:
    model_id = DEFAULT_MODEL
    revision = DEFAULT_REVISION

    def __init__(self, draft):
        self.draft = draft
        self.queries = []

    def interpret(self, query):
        self.queries.append(query)
        return self.draft


async def run_provider_without_worker_thread(function, *args, **kwargs):
    return function(*args, **kwargs)


async def wait_without_timeout(awaitable, timeout):
    return await awaitable


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_interpret_route_invokes_qwen_provider_and_returns_validated_intent():
    query = "I want a thriller released before 2000, preferably melancholic"
    provider = FixedProvider(IntentDraft(
        required=[ExtractedItem(kind="genre", value="thriller", evidence_text="thriller")],
        preferred=[ExtractedItem(kind="tone", value="melancholic", evidence_text="melancholic")],
    ))
    with patch("app.main.configured_provider", return_value=provider), \
         patch("app.main.asyncio.to_thread", new=run_provider_without_worker_thread):
        intent = await query_interpret(InterpretRequest(
            query=query, session_id="session-qwen-integration-0001", turn=1,
        ))

    assert provider.queries == [query]
    assert intent.interpretation.provider == "transformers"
    assert intent.interpretation.model_id == DEFAULT_MODEL
    assert intent.interpretation.model_revision == DEFAULT_REVISION
    assert any(item.evidence[0].text == "thriller" for item in intent.required_constraints)
    assert intent.retrieval_plan.hard_filters["release_year_to"] == 1999
    assert any(item.value == "melancholic" for item in intent.preferred_attributes)


def test_explicit_evaluation_route_returns_versioned_trace_without_raw_output_by_default():
    with patch("app.main.configured_provider", return_value=None), TestClient(app) as client:
        response = client.post("/internal/evaluation/query-understanding", json={
            "test_case_id": "case-001", "dataset_version": "fixture-v1",
            "query": "a slow-burn thriller", "session_id": "session-evaluation-trace-001",
        })
    assert response.status_code == 200
    payload = response.json()
    assert payload["intent"]["original_query"] == "a slow-burn thriller"
    assert payload["technical_trace"]["test_case_id"] == "case-001"
    assert payload["technical_trace"]["dataset_version"] == "fixture-v1"
    assert payload["technical_trace"]["provider"] == "deterministic"
    assert payload["technical_trace"]["raw_model_output"] is None


@pytest.mark.anyio
async def test_interpret_route_falls_back_deterministically_when_provider_fails():
    class UnavailableProvider(FixedProvider):
        def interpret(self, query):
            raise RuntimeError("private provider detail")

    provider = UnavailableProvider(IntentDraft())
    with patch("app.main.configured_provider", return_value=provider), \
         patch("app.main.asyncio.to_thread", new=run_provider_without_worker_thread), \
         patch("app.main.asyncio.wait_for", new=wait_without_timeout):
        intent = await query_interpret(InterpretRequest(
            query="a melancholic mystery", session_id="session-qwen-fallback-0001", turn=1,
        ))

    assert intent.interpretation.provider == "deterministic-fallback"
    assert any(item.value == "melancholic" for item in intent.preferred_attributes)


@pytest.mark.anyio
async def test_validated_qwen_intent_reaches_hybrid_retrieval_with_hard_filter_and_evidence():
    query = "I want a thriller released before 2000, preferably melancholic, with no supernatural horror"
    session_id = "session-qwen-retrieval-0001"
    provider = FixedProvider(IntentDraft(
        required=[ExtractedItem(kind="genre", value="thriller", evidence_text="thriller")],
        preferred=[ExtractedItem(kind="tone", value="melancholic", evidence_text="melancholic")],
    ))
    with patch("app.main.configured_provider", return_value=provider), \
         patch("app.main.asyncio.to_thread", new=run_provider_without_worker_thread), \
         patch("app.main.asyncio.wait_for", new=wait_without_timeout):
        intent = await query_interpret(InterpretRequest(query=query, session_id=session_id, turn=1))

    space_id = "00000000-0000-0000-0000-000000000001"
    movie_id = "00000000-0000-0000-0000-000000000002"
    evidence_id = "00000000-0000-0000-0000-000000000003"

    class Cursor:
        def fetchone(self):
            return (1,)

    class Connection:
        def execute(self, *_args, **_kwargs):
            return Cursor()
        def commit(self):
            return None
        def close(self):
            return None

    retrieval_output = {
        "query": query,
        "results": [{
            "movie_id": movie_id,
            "title": "Verified Thriller",
            "release_year": 1998,
            "matched_fields": ["narrative_metadata"],
            "match_signals": ["semantic_match"],
            "semantic_rank": 1,
            "lexical_rank": None,
            "hybrid_rank": 1,
            "embedding_space_id": space_id,
            "retrieval_configuration_version": "rrf-v1-k60",
        }],
    }
    with (
        patch("app.main.database_connection", return_value=Connection()),
        patch("app.main.EmbeddingRepository") as embedding_repository,
        patch("app.main.RetrievalRepository") as retrieval_repository,
        patch("app.main.RetrievalService") as retrieval_service,
        patch.dict("app.main._providers", {space_id: object()}),
    ):
        embedding_repository.return_value.list_spaces.return_value = [{
            "id": space_id, "lifecycle_state": "ACTIVE", "template_version": "movie-narrative-v1",
        }]
        embedding_repository.return_value.get_space.return_value = {
            "id": space_id, "template_version": "movie-narrative-v1",
        }
        retrieval_repository.return_value._eligible_sql.return_value = "TRUE"
        retrieval_repository.return_value.evidence_for_movie.return_value = [{
            "evidence_id": evidence_id, "source_key": "CMU", "evidence_key": "summary-1",
        }]
        retrieval_service.return_value.search.return_value = retrieval_output

        response = discovery_search(DiscoverySearchRequest(
            session_id=session_id, intent=intent, limit=5,
        ))

    retrieval_request = retrieval_service.return_value.search.call_args.args[0]
    assert retrieval_request.query == query
    assert retrieval_request.mode == "hybrid"
    assert retrieval_request.filters.genres == ["Thriller"]
    assert retrieval_request.filters.release_year_to == 1999
    assert retrieval_request.filters.excluded_genre_groups == [["supernatural", "horror"]]
    assert response.results[0]["movie_id"] == movie_id
    assert response.results[0]["evidence"][0]["evidence_id"] == evidence_id
    assert response.unverified_exclusions == ["supernatural_horror"]
    assert any(item["kind"] == "exclusion_limit" for item in response.results[0]["explanations"])


@pytest.mark.anyio
async def test_refinement_runs_qwen_without_reintroducing_removed_preference():
    session_id = "session-qwen-refinement-0001"
    original = interpret_query(
        "I want a psychological thriller with a romantic relationship",
        session_id=session_id,
        turn=1,
    )
    query = "Keep the psychological element, remove romance, make it atmospheric"
    provider = FixedProvider(IntentDraft(preferred=[
        ExtractedItem(kind="relationship", value="romantic relationship", evidence_text="romance"),
        ExtractedItem(kind="tone", value="atmospheric", evidence_text="atmospheric"),
    ]))
    with patch("app.main.configured_provider", return_value=provider), \
         patch("app.main.asyncio.to_thread", new=run_provider_without_worker_thread), \
         patch("app.main.asyncio.wait_for", new=wait_without_timeout):
        refined = await query_refine(RefineRequest(query=query, intent=original, session_id=session_id))

    assert provider.queries == [query]
    assert refined.interpretation.provider == "transformers"
    assert refined.turn == 2
    assert "romance" in refined.retrieval_plan.hard_exclusions
    assert not any("romantic" in item.value for item in refined.preferred_attributes)
    assert any(item.value == "atmospheric" for item in refined.preferred_attributes)


@pytest.mark.anyio
async def test_refinement_replaces_preference_and_drops_old_qwen_extraction():
    session_id = "session-qwen-replace-0001"
    original = interpret_query("A mystery with romance", session_id=session_id, turn=1)
    query = "Replace romance with a tense friendship"
    provider = FixedProvider(IntentDraft(preferred=[
        ExtractedItem(kind="relationship", value="romantic relationship", evidence_text="romance"),
        ExtractedItem(kind="relationship", value="tense friendship", evidence_text="tense friendship"),
    ]))
    with patch("app.main.configured_provider", return_value=provider), \
         patch("app.main.asyncio.to_thread", new=run_provider_without_worker_thread), \
         patch("app.main.asyncio.wait_for", new=wait_without_timeout):
        refined = await query_refine(RefineRequest(query=query, intent=original, session_id=session_id))

    values = {item.value for item in refined.preferred_attributes}
    assert "romance" not in values
    assert "romantic relationship" not in values
    assert "tense friendship" in values
    assert any(change.action == "replaced" for change in refined.context_changes)


def test_instruction_provider_defaults_to_the_verified_immutable_revision(monkeypatch):
    from app.llm_understanding import TransformersInstructionProvider

    monkeypatch.delenv("QUERY_MODEL_REVISION", raising=False)
    monkeypatch.setenv("QUERY_MODEL_ALLOW_DOWNLOAD", "false")
    provider = TransformersInstructionProvider()
    assert provider.model_id == DEFAULT_MODEL
    assert provider.revision == DEFAULT_REVISION
