from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class EvidenceReference(StrictModel):
    assertion_id: str = Field(min_length=1, max_length=64)
    quote: str = Field(min_length=8, max_length=500)
    relation: Literal["SUPPORTS", "CONTRADICTS", "CONFLICTS", "INSUFFICIENT", "UNKNOWN"]


class TaxonomyCandidate(StrictModel):
    candidate_type: Literal["TAXONOMY"]
    category_key: Literal["theme", "relationship_dynamic", "plot_element", "activity", "psychological_element", "narrative_trait"]
    term: str = Field(min_length=1, max_length=200)
    polarity: Literal["PRESENT", "ABSENT", "UNCERTAIN"]
    assessment: Literal["SUPPORTED", "CONTRADICTION", "CONFLICT", "INSUFFICIENT", "UNKNOWN"]
    confidence: float = Field(ge=0, le=1, strict=False)
    evidence: list[EvidenceReference] = Field(min_length=1, max_length=4)


class ContentCandidate(StrictModel):
    candidate_type: Literal["CONTENT_ATTRIBUTE"]
    dimension_key: Literal["nudity", "sexual_content", "sexual_violence", "violence", "gore", "language", "drug_use", "psychological_intensity", "horror_intensity"]
    intensity: Literal["NONE", "MILD", "MODERATE", "STRONG", "UNKNOWN"]
    assessment: Literal["SUPPORTED", "CONTRADICTION", "CONFLICT", "INSUFFICIENT", "UNKNOWN"]
    confidence: float = Field(ge=0, le=1, strict=False)
    evidence: list[EvidenceReference] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def unknown_is_not_none(self) -> "ContentCandidate":
        if self.assessment in ("UNKNOWN", "INSUFFICIENT", "CONFLICT") and self.intensity != "UNKNOWN":
            raise ValueError("uncertain or insufficient evidence must use UNKNOWN intensity")
        return self


class EnrichmentOutput(StrictModel):
    candidates: list[TaxonomyCandidate | ContentCandidate] = Field(max_length=80)


def validate_output(raw: str, assertions: dict[str, str]) -> tuple[EnrichmentOutput, list[dict[str, object]]]:
    """Validate shape and prove each evidence quote is an exact excerpt of a supplied assertion."""
    if len(raw.encode("utf-8")) > 128_000:
        raise ValueError("model output exceeds the 128 KB safety limit")
    try:
        result = EnrichmentOutput.model_validate_json(raw)
    except (ValidationError, ValueError) as exc:
        raise ValueError("model output does not match the enrichment contract") from exc
    seen: set[tuple[object, ...]] = set()
    verified: list[dict[str, object]] = []
    for candidate in result.candidates:
        if isinstance(candidate, TaxonomyCandidate):
            key = (candidate.candidate_type, candidate.category_key, " ".join(candidate.term.casefold().split()), candidate.polarity)
        else:
            key = (candidate.candidate_type, candidate.dimension_key, candidate.intensity)
        if key in seen:
            raise ValueError("model output contains a duplicate candidate")
        seen.add(key)
        for evidence in candidate.evidence:
            text = assertions.get(evidence.assertion_id)
            if text is None:
                raise ValueError("model output references an assertion outside this movie's eligible input")
            start = text.find(evidence.quote)
            if start < 0:
                raise ValueError("model evidence quote is not an exact excerpt of its cited assertion")
            verified.append({
                "assertion_id": evidence.assertion_id,
                "start": start,
                "end": start + len(evidence.quote),
                "quote_sha256": hashlib.sha256(evidence.quote.encode("utf-8")).hexdigest(),
                "input_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "relation": evidence.relation,
            })
    return result, verified


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
