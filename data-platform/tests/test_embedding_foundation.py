import pytest

from data_platform.embeddings.config import EmbeddingSettings, configuration_hash
from data_platform.embeddings.documents import DocumentInputs, SemanticDocumentBuilder
from data_platform.embeddings.providers import (MockEmbeddingProvider, TransformersEmbeddingProvider,
                                                normalize_vector, validate_vector)


def test_semantic_document_builder_is_stable_and_keeps_unknown_distinct():
    inputs = DocumentInputs(
        movie_id="movie-id", locale="en-US", title="  Sample   Title ", overview="A permitted overview.",
        genres=["Drama", "Drama"], taxonomy={"theme": [("Trust", "PRESENT"), ("Violence", "UNCERTAIN")]},
        content_attributes=[("Violence", "UNKNOWN")],
    )
    first = SemanticDocumentBuilder("movie-narrative-v1").build(inputs)
    second = SemanticDocumentBuilder("movie-narrative-v1").build(inputs)
    assert first.document_text == second.document_text
    assert first.document_fingerprint == second.document_fingerprint
    assert "Violence [UNCERTAIN]" in first.document_text
    assert "Violence: UNKNOWN" in first.document_text
    assert "Drama\nDrama" not in first.document_text


def test_document_fingerprint_changes_with_permission_source_trace():
    base = DocumentInputs(movie_id="m", locale="en", title="T", overview="Overview")
    base.source_traces["s"] = __import__("data_platform.embeddings.documents", fromlist=["SourceTrace"]).SourceTrace(
        "s", "c", "permission-v1", "2026-01-01T00:00:00+00:00", "PERMITTED", "PERMITTED", "a" * 64
    )
    first = SemanticDocumentBuilder("template-v1").build(base)
    base.source_traces["s"].permission_id = "permission-v2"
    second = SemanticDocumentBuilder("template-v1").build(base)
    assert first.content_sha256 == second.content_sha256
    assert first.document_fingerprint != second.document_fingerprint


def test_source_trace_merge_keeps_independent_enrichment_permission():
    from data_platform.embeddings.documents import DocumentInputs
    inputs = DocumentInputs(movie_id="m", locale="en", title="T", overview="Overview")
    base = {"source_record_id": "s", "catalog_source_id": "c", "permission_id": "embedding-p",
            "permission_updated_at": "2026-01-01", "source_policy": "PERMITTED", "usage_policy": "PERMITTED",
            "payload_sha256": "a"*64, "evidence_record_id": "e1"}
    inputs.add_source({**base, "enrichment_permission_id": "enrichment-p",
                       "enrichment_permission_updated_at": "2026-01-02"})
    inputs.add_source({**base, "evidence_record_id": "e2"})
    assert inputs.source_traces["s"].enrichment_permission_id == "enrichment-p"
    assert inputs.source_traces["s"].enrichment_permission_updated_at == "2026-01-02"


def test_document_fingerprint_changes_when_content_or_template_changes():
    inputs = DocumentInputs(movie_id="m", locale="en-US", title="A title", overview="An overview")
    first = SemanticDocumentBuilder("template-v1").build(inputs)
    changed_content = DocumentInputs(movie_id="m", locale="en-US", title="A title", overview="A changed overview")
    second = SemanticDocumentBuilder("template-v1").build(changed_content)
    changed_template = SemanticDocumentBuilder("template-v2").build(inputs)
    assert first.content_sha256 != second.content_sha256
    assert first.document_fingerprint != second.document_fingerprint
    assert first.document_fingerprint != changed_template.document_fingerprint


def test_fingerprint_includes_movie_identity_and_cast_keeps_billing_order():
    first = DocumentInputs(movie_id="movie-a", locale="en", title="Film", overview="Overview",
                           cast=[("Zed Actor", "First"), ("Amy Actor", "Second")])
    second = DocumentInputs(movie_id="movie-b", locale="en", title="Film", overview="Overview",
                            cast=[("Zed Actor", "First"), ("Amy Actor", "Second")])
    one = SemanticDocumentBuilder("template-v1").build(first)
    two = SemanticDocumentBuilder("template-v1").build(second)
    assert one.content_sha256 == two.content_sha256
    assert one.document_fingerprint != two.document_fingerprint
    assert one.document_text.index("Zed Actor") < one.document_text.index("Amy Actor")


def test_reordered_semantic_inputs_have_identical_text_hash_and_fingerprint():
    left = DocumentInputs(movie_id="m", locale="en", title="Film", overview="Overview",
                          genres=["Drama", "Mystery"], alternate_titles=["Zed", "Alpha"],
                          taxonomy={"theme": [("Trust", "PRESENT"), ("Betrayal", "PRESENT")]})
    right = DocumentInputs(movie_id="m", locale="en", title="Film", overview="Overview",
                           genres=["Mystery", "Drama"], alternate_titles=["Alpha", "Zed"],
                           taxonomy={"theme": [("Betrayal", "PRESENT"), ("Trust", "PRESENT")]})
    first = SemanticDocumentBuilder("template-v1").build(left)
    second = SemanticDocumentBuilder("template-v1").build(right)
    assert first.document_text == second.document_text
    assert first.content_sha256 == second.content_sha256
    assert first.document_fingerprint == second.document_fingerprint


def test_embedding_configuration_and_hash_are_deterministic():
    settings = EmbeddingSettings().validated()
    assert settings.pooling_strategy() == "last_token"
    assert configuration_hash(settings.persistent_configuration()) == configuration_hash(settings.persistent_configuration())
    settings.validate_dimensions_for_model(1024)
    with pytest.raises(ValueError, match="between 32"):
        EmbeddingSettings(dimensions=16).validate_dimensions_for_model(1024)


def test_transformers_provider_is_lazy_and_mock_provider_uses_injected_vectors():
    provider = TransformersEmbeddingProvider(EmbeddingSettings())
    assert provider._model is None
    mock = MockEmbeddingProvider({"doc": [1.0, 0.0]}, {"query": [1.0, 0.0]})
    assert mock.embed_documents(["doc"]) == [[1.0, 0.0]]
    assert mock.embed_queries(["query"]) == [[1.0, 0.0]]
    with pytest.raises(ValueError, match="explicitly configured"):
        mock.embed_documents(["unconfigured"])


def test_vector_validation_rejects_bad_dimensions_and_nan():
    with pytest.raises(ValueError, match="dimension mismatch"):
        validate_vector([1.0], 2)
    with pytest.raises(ValueError, match="finite"):
        validate_vector([float("nan")], 1)


def test_final_python_embedding_vector_is_renormalized_and_validated():
    vector = normalize_vector([0.1234567, 0.2345678, 0.3456789], 3)
    assert len(vector) == 3
    assert sum(value * value for value in vector) ** 0.5 == pytest.approx(1.0, abs=1e-12)
    with pytest.raises(ValueError, match="positive finite norm"):
        normalize_vector([0.0, 0.0], 2)
