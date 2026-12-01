import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.main import (CatalogMovieSearchRequest, ForYouRequest, RetrievalResponse,
                      SimilarMoviesRequest, app, catalog_movie_search, retrieval_search)
from data_platform.retrieval.contracts import RetrievalRequest


class HealthEndpointTests(unittest.TestCase):
    def test_health_reports_service_status(self) -> None:
        route = next(route for route in app.routes if route.path == "/health")
        response = route.endpoint()

        self.assertEqual(response, {"status": "ok", "service": "ai"})

    def test_internal_retrieval_route_is_registered_and_contract_is_bounded(self) -> None:
        route = next(route for route in app.routes if route.path == "/internal/retrieval/search")
        self.assertIn("POST", route.methods)
        request = RetrievalRequest(query="relationship betrayal", embedding_space_id="00000000-0000-0000-0000-000000000001", limit=20)
        self.assertEqual(request.mode, "hybrid")
        with self.assertRaises(ValueError):
            RetrievalRequest(query="x", embedding_space_id="00000000-0000-0000-0000-000000000001")

    def test_request_validation_and_service_errors_are_sanitized(self) -> None:
        with self.assertRaises(ValueError):
            RetrievalRequest(query="thriller", embedding_space_id="00000000-0000-0000-0000-000000000001", limit=100)
        with self.assertRaises(ValueError):
            RetrievalRequest(query="thriller", embedding_space_id="00000000-0000-0000-0000-000000000001", offset=1001)
        with patch("app.main.database_connection", side_effect=RuntimeError("private connection detail")):
            with self.assertRaises(HTTPException) as captured:
                retrieval_search(RetrievalRequest(query="thriller", embedding_space_id="00000000-0000-0000-0000-000000000001"))
        self.assertEqual(captured.exception.status_code, 503)
        self.assertNotIn("private connection detail", captured.exception.detail)

    def test_http_retrieval_response_schema_and_pagination(self) -> None:
        space_id = "00000000-0000-0000-0000-000000000001"
        result = {
            "query": "quiet mystery", "embedding_space_id": space_id,
            "retrieval_configuration_version": "rrf-v1-k60", "latency_ms": 2.0,
            "limit": 5, "offset": 10,
            "results": [{"movie_id": "00000000-0000-0000-0000-000000000099", "title": "Quiet Mystery",
                         "release_year": 2020, "semantic_rank": None, "lexical_rank": 1, "hybrid_rank": 1,
                         "matched_fields": ["title"], "match_signals": ["lexical_match", "title"],
                         "embedding_space_id": space_id, "retrieval_configuration_version": "rrf-v1-k60"}],
        }
        response = RetrievalResponse.model_validate(result)
        self.assertEqual((response.limit, response.offset), (5, 10))
        self.assertEqual(response.results[0].lexical_rank, 1)
        schema = app.openapi()
        self.assertIn("/internal/retrieval/search", schema["paths"])
        self.assertIn("200", schema["paths"]["/internal/retrieval/search"]["post"]["responses"])

    def test_phase10_catalog_and_feedback_discovery_contracts_are_bounded(self) -> None:
        self.assertEqual(SimilarMoviesRequest(movie_id="00000000-0000-0000-0000-000000000001").limit, 10)
        self.assertEqual(CatalogMovieSearchRequest(query="arrival").limit, 10)
        self.assertEqual(len(ForYouRequest(profile_id="00000000-0000-0000-0000-000000000001",
                                            preferred_movie_ids=["00000000-0000-0000-0000-000000000002"]).preferred_movie_ids), 1)
        with self.assertRaises(ValueError):
            ForYouRequest(profile_id="00000000-0000-0000-0000-000000000001", preferred_movie_ids=[])
        schema = app.openapi()
        self.assertIn("/internal/discovery/similar", schema["paths"])
        self.assertIn("/internal/discovery/for-you", schema["paths"])
        self.assertIn("/internal/catalog/movies/search", schema["paths"])

    def test_lexical_catalog_route_uses_transaction_context_commit(self) -> None:
        class FakeTransaction:
            def __init__(self, connection):
                self.connection = connection
            def __enter__(self):
                self.connection.in_transaction = True
            def __exit__(self, exc_type, exc, tb):
                self.connection.in_transaction = False
                self.connection.automatically_committed = exc_type is None

        class FakeConnection:
            in_transaction = False
            automatically_committed = False
            def transaction(self):
                return FakeTransaction(self)
            def execute(self, *_args, **_kwargs):
                return None
            def commit(self):
                if self.in_transaction:
                    raise RuntimeError("explicit commit inside transaction context")
            def close(self):
                return None

        connection = FakeConnection()
        space = {"id": "00000000-0000-0000-0000-000000000001",
                 "lifecycle_state": "ACTIVE", "template_version": "movie-narrative-v1"}
        rows = [{"movie_id": "00000000-0000-0000-0000-000000000002", "title": "1941",
                 "matched_fields": ["title"], "lexical_score": 4.0}]
        with patch("app.main.database_connection", return_value=connection), \
             patch("app.main.EmbeddingRepository") as embedding_repo, \
             patch("app.main.RetrievalRepository") as retrieval_repo:
            embedding_repo.return_value.list_spaces.return_value = [space]
            retrieval_repo.return_value.lexical.return_value = rows
            response = catalog_movie_search(CatalogMovieSearchRequest(query="1941", limit=5))
        self.assertEqual(response["results"], rows)
        self.assertTrue(connection.automatically_committed)


if __name__ == "__main__":
    unittest.main()
