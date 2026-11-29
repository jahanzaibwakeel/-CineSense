import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.main import RetrievalResponse, app, retrieval_search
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


if __name__ == "__main__":
    unittest.main()
