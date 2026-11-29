import json

import pytest

from data_platform.enrichment.contracts import validate_output
from data_platform.enrichment.providers import ModelSettings, TransformersProvider
from data_platform.enrichment.service import evaluation_report, input_fingerprint


def test_contract_requires_exact_evidence_excerpt():
    source = "A carefully scoped source assertion contains an exact sentence for evidence."
    payload = {"candidates": [{
        "candidate_type": "TAXONOMY", "category_key": "theme", "term": "sample concept",
        "polarity": "PRESENT", "assessment": "SUPPORTED", "confidence": 0.7,
        "evidence": [{"assertion_id": "assertion-1", "quote": "exact sentence for evidence", "relation": "SUPPORTS"}],
    }]}
    result, evidence = validate_output(json.dumps(payload), {"assertion-1": source})
    assert len(result.candidates) == 1
    assert evidence[0]["start"] == source.index("exact sentence for evidence")


def test_contract_rejects_fabricated_quote_and_unknown_reference():
    payload = {"candidates": [{
        "candidate_type": "CONTENT_ATTRIBUTE", "dimension_key": "violence", "intensity": "UNKNOWN",
        "assessment": "UNKNOWN", "confidence": 0.2,
        "evidence": [{"assertion_id": "not-in-input", "quote": "a quote that is long enough", "relation": "UNKNOWN"}],
    }]}
    with pytest.raises(ValueError, match="outside this movie"):
        validate_output(json.dumps(payload), {"assertion-1": "A supplied source text with sufficient length."})
    payload["candidates"][0]["evidence"][0]["assertion_id"] = "assertion-1"
    with pytest.raises(ValueError, match="exact excerpt"):
        validate_output(json.dumps(payload), {"assertion-1": "A supplied source text with sufficient length."})


def test_unknown_content_evidence_cannot_be_encoded_as_none():
    payload = {"candidates": [{
        "candidate_type": "CONTENT_ATTRIBUTE", "dimension_key": "violence", "intensity": "NONE",
        "assessment": "UNKNOWN", "confidence": 0.2,
        "evidence": [{"assertion_id": "assertion-1", "quote": "sufficient source quote", "relation": "UNKNOWN"}],
    }]}
    with pytest.raises(ValueError, match="does not match the enrichment contract"):
        validate_output(json.dumps(payload), {"assertion-1": "A sufficient source quote exists here."})


def test_fingerprint_is_stable_and_changes_with_source_hash():
    assertions = [{"id": "a", "content_sha256": "a" * 64}]
    config = {"device": "cpu", "revision": "main"}
    first = input_fingerprint(assertions, "model", "main", config)
    assert first == input_fingerprint(assertions, "model", "main", config)
    assert first != input_fingerprint([{**assertions[0], "content_sha256": "b" * 64}], "model", "main", config)


def test_provider_is_lazy_and_evaluation_has_no_fabricated_metrics(tmp_path):
    provider = TransformersProvider(ModelSettings())
    assert provider._model is None
    report = evaluation_report(str(tmp_path / "human-labels.jsonl"))
    assert report["records"] == 0
    assert report["metrics"] is None
