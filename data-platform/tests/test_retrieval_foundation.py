import pytest

from data_platform.retrieval.contracts import RetrievalRequest
from data_platform.retrieval.evaluation import evaluate_file, ranking_metrics
from data_platform.retrieval.repository import normalize_query
from data_platform.retrieval.service import RRF_K, RetrievalService


def test_request_validation_bounds_and_filters():
    request = RetrievalRequest(query="  psychological   tension ", embedding_space_id="00000000-0000-0000-0000-000000000001",
                               filters={"genres": ["Thriller"], "release_year_from": 2000})
    assert request.query == "psychological tension"
    assert request.limit == 20
    assert request.offset == 0
    with pytest.raises(ValueError):
        RetrievalRequest(query="x", embedding_space_id="00000000-0000-0000-0000-000000000001")
    with pytest.raises(ValueError):
        RetrievalRequest(query="thriller", embedding_space_id="00000000-0000-0000-0000-000000000001", limit=51)
    with pytest.raises(ValueError):
        RetrievalRequest(query="thriller", embedding_space_id="00000000-0000-0000-0000-000000000001", offset=1001)


def test_ranking_metrics_are_calculated_from_human_relevance_ids():
    metrics = ranking_metrics({"relevant-a", "relevant-b"}, ["relevant-a", "other"], 2)
    assert metrics["precision_at_k"] == 0.5
    assert metrics["recall_at_k"] == 0.5
    assert metrics["ndcg_at_k"] == pytest.approx(0.6131, abs=0.0001)
    assert metrics["mrr"] == 1.0
    assert metrics["retrieval_coverage"] == 1.0


def test_evaluation_rejects_unreviewed_or_unattributed_labels(tmp_path):
    pending = tmp_path / "pending.jsonl"
    pending.write_text('{"query":"psychological thriller","relevant_movie_ids":[],"label_source":"human","dataset_version":"v1"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="completed human judgments"):
        evaluate_file(str(pending), None, {"id": "space"})


def test_short_query_normalization_is_unicode_aware():
    assert normalize_query("  JＡ  ") == "ja"


class _SpaceRepository:
    def get_space(self, space_id, active=True):
        return {"id": space_id, "configuration": {}, "provider": "mock", "model_name": "test",
                "immutable_revision": "a" * 40, "dimensions": 2, "similarity_metric": "COSINE",
                "template_version": "v1", "instruction_version": "none"}


class _RetrievalRepository:
    def __init__(self):
        self.lexical_calls = 0
        self.semantic_calls = 0

    def lexical(self, query, space, filters, limit):
        self.lexical_calls += 1
        return [{"movie_id": "a", "title": "A Film", "release_year": 2020, "matched_field": "title"},
                {"movie_id": "b", "title": "B Film", "release_year": 2021, "matched_field": "narrative_metadata"}]

    def semantic(self, vector, space, filters, limit):
        self.semantic_calls += 1
        return [{"movie_id": "b", "title": "B Film", "release_year": 2021},
                {"movie_id": "a", "title": "A Film", "release_year": 2020}]


class _Provider:
    def embed_queries(self, queries):
        return [[1.0, 0.0]]


def test_reciprocal_rank_fusion_combines_independent_ranks():
    service = RetrievalService(None, _Provider())
    service.spaces = _SpaceRepository()
    service.repository = _RetrievalRepository()
    results = service.search(RetrievalRequest(query="a film", embedding_space_id="00000000-0000-0000-0000-000000000001", limit=2))["results"]
    assert results[0]["movie_id"] == "a"
    assert results[0]["semantic_rank"] == 2 and results[0]["lexical_rank"] == 1
    assert results[1]["semantic_rank"] == 1 and results[1]["lexical_rank"] == 2
    assert results[0]["hybrid_rank"] == 1
    assert RRF_K == 60


def test_channel_only_modes_do_not_execute_the_other_retriever():
    service = RetrievalService(None, _Provider())
    service.spaces = _SpaceRepository()
    service.repository = _RetrievalRepository()
    service.search(RetrievalRequest(query="a film", embedding_space_id="00000000-0000-0000-0000-000000000001", mode="semantic"))
    assert service.repository.semantic_calls == 1 and service.repository.lexical_calls == 0
    service.search(RetrievalRequest(query="a film", embedding_space_id="00000000-0000-0000-0000-000000000001", mode="lexical"))
    assert service.repository.semantic_calls == 1 and service.repository.lexical_calls == 1


def test_retrieval_offset_pages_stably_and_returns_page_metadata():
    service = RetrievalService(None, _Provider())
    service.spaces = _SpaceRepository()
    service.repository = _RetrievalRepository()
    request = RetrievalRequest(query="a film", embedding_space_id="00000000-0000-0000-0000-000000000001",
                               limit=1, offset=1)
    first = service.search(request)
    second = service.search(request)
    assert first["results"] == second["results"]
    assert first["offset"] == 1 and first["limit"] == 1
    assert len(first["results"]) == 1
