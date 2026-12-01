from __future__ import annotations

import re
import unicodedata
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


SCHEMA_VERSION = "query-understanding-v1"
VALIDATOR_VERSION = "query-validator-v1"


class EvidenceSpan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=180)


class IntentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    kind: str = Field(min_length=1, max_length=40)
    value: str = Field(min_length=1, max_length=100)
    display_text: str = Field(min_length=1, max_length=120)
    source: Literal["explicit", "inferred"] = "explicit"
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[EvidenceSpan] = Field(default_factory=list, max_length=4)
    catalog_support: Literal["supported", "partially_supported", "unknown"] = "unknown"
    operator: Literal["eq", "lte", "gte", "between"] | None = None
    numeric_value: int | None = None


class NarrativeConcept(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(min_length=1, max_length=40)
    value: str = Field(min_length=1, max_length=100)
    source: Literal["explicit", "inferred"] = "explicit"
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[EvidenceSpan] = Field(default_factory=list, max_length=4)


class TemporalPreference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operator: Literal["before", "after", "between"]
    start_year: int | None = Field(default=None, ge=1870, le=2200)
    end_year: int | None = Field(default=None, ge=1870, le=2200)


class ContextualAttributes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    genres: list[str] = Field(default_factory=list, max_length=10)
    release_year_from: int | None = Field(default=None, ge=1870, le=2200)
    release_year_to: int | None = Field(default=None, ge=1870, le=2200)
    countries: list[str] = Field(default_factory=list, max_length=10)
    languages: list[str] = Field(default_factory=list, max_length=10)
    runtime_min: int | None = Field(default=None, ge=1, le=1000)
    runtime_max: int | None = Field(default=None, ge=1, le=1000)
    tone: list[str] = Field(default_factory=list, max_length=12)
    content_attributes: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_ranges(self):
        if self.release_year_from and self.release_year_to and self.release_year_from > self.release_year_to:
            raise ValueError("release year range is inverted")
        if self.runtime_min and self.runtime_max and self.runtime_min > self.runtime_max:
            raise ValueError("runtime range is inverted")
        return self


class Uncertainty(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: str = Field(min_length=1, max_length=80)
    state: Literal["explicitly_requested", "inferred_with_confidence", "ambiguous", "unknown", "not_present_in_available_catalog_evidence"]
    reason: str = Field(min_length=1, max_length=240)
    evidence: list[EvidenceSpan] = Field(default_factory=list, max_length=4)


class Clarification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    question: str = Field(min_length=1, max_length=220)
    reason: str = Field(min_length=1, max_length=220)
    answers: list[Literal["strict_exclusion", "soft_preference"]] = Field(min_length=2, max_length=2)


class ContextChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["added", "removed", "replaced", "preserved"]
    target: str = Field(min_length=1, max_length=100)
    turn: int = Field(ge=1)


class RetrievalPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    semantic_query: str = Field(min_length=1, max_length=500)
    lexical_terms: list[str] = Field(default_factory=list, max_length=20)
    hard_filters: dict[str, str | int | list[str]] = Field(default_factory=dict, max_length=12)
    hard_exclusions: list[str] = Field(default_factory=list, max_length=12)
    preferred_features: list[str] = Field(default_factory=list, max_length=20)
    require_verified_exclusion_status: bool = True
    embedding_space_id: str | None = None
    retrieval_configuration_version: str = "rrf-v1-k60"


class InterpretationMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["ready", "needs_clarification"] = "ready"
    model_id: str | None = None
    model_revision: str | None = None
    prompt_version: str | None = None
    provider: Literal["deterministic", "deterministic-fallback", "transformers", "mock"] = "deterministic"
    validator_version: str = VALIDATOR_VERSION


class QueryIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["query-understanding-v1"] = SCHEMA_VERSION
    query_id: str = Field(default_factory=lambda: str(uuid4()))
    session_id: str | None = Field(default=None, max_length=80)
    turn: int = Field(default=1, ge=1, le=8)
    original_query: str = Field(min_length=2, max_length=500)
    normalized_query: str = Field(min_length=2, max_length=500)
    required_constraints: list[IntentItem] = Field(default_factory=list, max_length=20)
    preferred_attributes: list[IntentItem] = Field(default_factory=list, max_length=20)
    excluded_attributes: list[IntentItem] = Field(default_factory=list, max_length=20)
    reference_movies: list[IntentItem] = Field(default_factory=list, max_length=8)
    narrative_concepts: list[NarrativeConcept] = Field(default_factory=list, max_length=30)
    temporal_preferences: list[TemporalPreference] = Field(default_factory=list, max_length=8)
    contextual_attributes: ContextualAttributes = Field(default_factory=ContextualAttributes)
    uncertainty: list[Uncertainty] = Field(default_factory=list, max_length=20)
    clarification_needs: list[Clarification] = Field(default_factory=list, max_length=1)
    context_changes: list[ContextChange] = Field(default_factory=list, max_length=20)
    retrieval_plan: RetrievalPlan
    interpretation: InterpretationMetadata = Field(default_factory=InterpretationMetadata)

    @model_validator(mode="after")
    def consistency(self):
        if self.normalized_query != normalize_query(self.original_query):
            raise ValueError("normalized_query must be derived from original_query")
        if self.clarification_needs and self.interpretation.status != "needs_clarification":
            raise ValueError("clarifications require needs_clarification status")
        if not self.clarification_needs and self.interpretation.status == "needs_clarification":
            raise ValueError("needs_clarification status requires one clarification")
        if any(item.source == "inferred" for item in self.required_constraints + self.excluded_attributes):
            raise ValueError("inferred values cannot become hard requirements or exclusions")
        return self


class InterpretRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=500)
    session_id: str | None = Field(default=None, max_length=80)
    turn: int = Field(default=1, ge=1, le=8)


class RefineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=500)
    intent: QueryIntent
    session_id: str = Field(min_length=16, max_length=80)


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: QueryIntent
    clarification_id: str = Field(min_length=1, max_length=80)
    answer: Literal["strict_exclusion", "soft_preference"]


def normalize_query(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _span(query: str, start: int, end: int) -> list[EvidenceSpan]:
    if start < 0 or end <= start:
        return []
    return [EvidenceSpan(start=start, end=end, text=query[start:end])]


def _item(query: str, kind: str, value: str, label: str, match: re.Match[str] | None,
          *, support: str = "unknown", confidence: float = 1.0,
          operator: str | None = None, numeric_value: int | None = None) -> IntentItem:
    return IntentItem(id=f"intent-{uuid4().hex[:12]}", kind=kind, value=value, display_text=label,
                      source="explicit", confidence=confidence,
                      evidence=_span(query, *match.span()) if match else [], catalog_support=support,
                      operator=operator, numeric_value=numeric_value)


_NEGATIVE_CUES = r"(?:no|without|exclude|excluding|avoid|remove|rather\s+than|instead\s+of|but\s+not)"
_EXCLUSION_PATTERNS = (
    ("supernatural_horror", "supernatural horror", rf"{_NEGATIVE_CUES}\s+(?:any\s+)?supernatural\s+horror"),
    ("supernatural", "supernatural content", rf"{_NEGATIVE_CUES}\s+(?:any\s+)?supernatural(?!\s+horror)(?:\s+(?:elements|content|explanations))?"),
    ("horror", "horror", rf"{_NEGATIVE_CUES}\s+(?:any\s+)?horror"),
    ("animation", "animated movies", rf"{_NEGATIVE_CUES}\s+(?:any\s+)?(?:animated\s+movies|animation)"),
    ("romantic_comedy", "romantic comedies", rf"{_NEGATIVE_CUES}\s+(?:any\s+)?romantic\s+comed(?:y|ies)"),
    ("romance", "romance", rf"{_NEGATIVE_CUES}\s+(?:(?:any|the)\s+)?romance"),
)

_PREFERENCES = (
    ("slow_burn", "slow-burn", r"slow[ -]burn(?:\s+mystery)?", "narrative_trait"),
    ("unreliable_narrator", "unreliable narrator", r"unreliable narrator", "narrative_structure"),
    ("manipulation", "manipulation", r"manipulat(?:e|es|ed|ing|ion)", "psychological_concept"),
    ("betrayal", "betrayal", r"betray(?:al|s|ed|ing)", "theme"),
    ("revenge", "revenge", r"revenge", "theme"),
    ("melancholic", "melancholic", r"melanchol(?:y|ic)", "tone"),
    ("lonely", "lonely", r"lonely|loneliness", "tone"),
    ("atmospheric", "atmospheric", r"atmospheric|visual atmosphere", "visual_style"),
    ("psychological_tension", "psychological tension", r"psychological(?:ly)?(?:\s+(?:tense|tension|thriller))?", "psychological_concept"),
    ("separation", "forced separation", r"forced\s+to\s+live\s+separate\s+lives|live\s+separate\s+lives", "relationship_dynamic"),
    ("romantic_relationship", "romantic relationship", r"people\s+who\s+love\s+each\s+other|romantic relationship", "relationship_dynamic"),
    ("memory_doubt", "questioning memories", r"question(?:ing)?\s+(?:their\s+)?(?:own\s+)?memories", "psychological_concept"),
    ("mystery", "mystery", r"mystery", "plot_situation"),
)

_GENRES = ("thriller", "drama", "horror", "romance", "comedy", "mystery", "animation", "science fiction", "sci-fi")
_LANGUAGE_CODES = {
    "arabic": "ar", "chinese": "zh", "dutch": "nl", "english": "en", "french": "fr",
    "german": "de", "hebrew": "he", "hindi": "hi", "italian": "it", "japanese": "ja",
    "korean": "ko", "latin": "la", "malayalam": "ml", "polish": "pl", "portuguese": "pt",
    "russian": "ru", "spanish": "es", "tagalog": "tl", "tamil": "ta", "telugu": "te",
}


def interpret_query(query: str, *, session_id: str | None = None, turn: int = 1) -> QueryIntent:
    raw = " ".join(query.split())
    normalized = normalize_query(raw)
    required: list[IntentItem] = []
    preferred: list[IntentItem] = []
    excluded: list[IntentItem] = []
    concepts: list[NarrativeConcept] = []
    uncertainty: list[Uncertainty] = []
    clarification: list[Clarification] = []
    genre_values: list[str] = []
    year_from = year_to = None
    language_values: list[str] = []
    lexical_terms: list[str] = []
    preferred_features: list[str] = []
    hard_exclusions: list[str] = []

    for value, label, pattern in _EXCLUSION_PATTERNS:
        match = re.search(pattern, raw, re.IGNORECASE)
        if match:
            item = _item(raw, "content_or_narrative", value, label, match)
            excluded.append(item)
            hard_exclusions.append(value)

    year_match = re.search(r"\b(before|earlier than|prior to|after|later than|since)\s+(18\d{2}|19\d{2}|20\d{2}|2100)\b", raw, re.IGNORECASE)
    if year_match:
        year = int(year_match.group(2))
        year_prefix = raw[max(0, year_match.start() - 45):year_match.start()]
        year_is_preferred = bool(re.search(r"\b(?:preferably|ideally|if possible)\b", year_prefix, re.IGNORECASE))
        before = year_match.group(1).casefold() in {"before", "earlier than", "prior to"}
        if before:
            year_to = year - 1
            operator, value = "lte", year_to
            label = f"Released before {year}"
            hard_filter = {} if year_is_preferred else {"release_year_to": year_to}
        else:
            year_from = year + 1 if year_match.group(1).casefold() in {"after", "later than"} else year
            operator, value = "gte", year_from
            label = f"Released from {year_from}"
            hard_filter = {} if year_is_preferred else {"release_year_from": year_from}
        item = _item(raw, "release_year", f"{('release_year_to' if before else 'release_year_from')}:{value}", label,
                     year_match, support="supported", operator=operator, numeric_value=value)
        (preferred if year_is_preferred else required).append(item)
        lexical_terms.append(year_match.group(0))
    else:
        hard_filter = {}

    for genre in _GENRES:
        match = re.search(rf"\b{re.escape(genre)}s?\b", raw, re.IGNORECASE)
        if not match:
            continue
        if any(item.evidence and item.evidence[0].start <= match.start() < item.evidence[0].end for item in excluded):
            continue
        display = "Science Fiction" if genre in {"sci-fi", "science fiction"} else genre.title()
        value = "science_fiction" if display == "Science Fiction" else genre
        if value not in genre_values:
            genre_values.append(value)
        # Only clear request forms promote a genre to required. Otherwise it is
        # a preference; taxonomy words alone never become a hidden hard filter.
        prefix = raw[max(0, match.start() - 55):match.start()]
        uncertain_request = bool(re.search(
            r"\b(?:maybe|perhaps|possibly|might|could|not sure|not certain|unsure)\b", prefix, re.IGNORECASE
        ))
        is_required = (not uncertain_request and bool(re.search(
            r"\b(?:must\s+be|want|looking for|find me)\b", prefix, re.IGNORECASE
        )))
        item = _item(raw, "genre", value, display, match, support="unknown")
        (required if is_required else preferred).append(item)
        if is_required:
            hard_filter["genres"] = list(dict.fromkeys([*hard_filter.get("genres", []), display]))
        elif uncertain_request:
            uncertainty.append(Uncertainty(target_id=item.id, state="ambiguous",
                reason=f"The request is uncertain about whether {display} is a requirement.",
                evidence=item.evidence))
        lexical_terms.append(display)

    language_names = "|".join(sorted((re.escape(name) for name in _LANGUAGE_CODES), key=len, reverse=True))
    language_match = re.search(
        rf"(?:\b(?:in|language(?:\s+of)?)\s+(?P<plain>{language_names})(?:[ -]language)?\b|"
        rf"\b(?P<compound>{language_names})[ -]language\b)", raw, re.IGNORECASE)
    if language_match:
        name = (language_match.group("plain") or language_match.group("compound")).casefold()
        code = _LANGUAGE_CODES[name]
        language_values.append(code)
        prefix = raw[max(0, language_match.start() - 65):language_match.start()]
        explicitly_required = bool(re.search(r"\b(?:must|only|want|looking for|find me)\b", prefix, re.IGNORECASE))
        item = _item(raw, "language", code, name.title(), language_match, support="supported")
        if explicitly_required:
            required.append(item)
            hard_filter["language"] = code
        else:
            preferred.append(item)
        lexical_terms.append(name.title())

    for value, label, pattern, kind in _PREFERENCES:
        match = re.search(pattern, raw, re.IGNORECASE)
        if not match:
            continue
        # A concept such as "mystery" may also be recognized as a genre.
        # Keep one intent item rather than emitting duplicate preference rows.
        if any(item.value.casefold() == value.casefold() for item in [*required, *preferred, *excluded]):
            continue
        item = _item(raw, kind, value, label, match, support="unknown")
        preferred.append(item)
        concepts.append(NarrativeConcept(kind=kind, value=value, source="explicit", confidence=1.0))
        preferred_features.append(value)
        phrase = match.group(0).strip()
        if phrase and phrase.casefold() not in {term.casefold() for term in lexical_terms}:
            lexical_terms.append(phrase)

    ambiguous_match = re.search(r"\bnot too\s+(dark|scary|violent|bleak|depressing)\b", raw, re.IGNORECASE)
    if ambiguous_match:
        target = ambiguous_match.group(1).casefold()
        item = _item(raw, "tone_or_content", target, f"Not too {target}", ambiguous_match,
                     confidence=0.45)
        preferred.append(item)
        clarification.append(Clarification(
            id=f"clarify-{uuid4().hex[:12]}",
            question=f"Should CineSense strictly avoid {target} content, or treat it as a softer preference?",
            reason="This wording could mean a hard exclusion or a preference.",
            answers=["strict_exclusion", "soft_preference"],
        ))
        uncertainty.append(Uncertainty(target_id=item.id, state="ambiguous", reason="The wording does not establish a hard exclusion."))

    semantic_query = " ".join([item.display_text for item in [*required, *preferred]])
    if not semantic_query:
        semantic_query = "movie discovery" if hard_exclusions else normalized
    plan = RetrievalPlan(semantic_query=semantic_query[:500], lexical_terms=list(dict.fromkeys(lexical_terms))[:20],
                         hard_filters=hard_filter, hard_exclusions=list(dict.fromkeys(hard_exclusions)),
                         preferred_features=list(dict.fromkeys(preferred_features))[:20])
    return QueryIntent(
        session_id=session_id, turn=turn, original_query=raw, normalized_query=normalized,
        required_constraints=required, preferred_attributes=preferred, excluded_attributes=excluded,
        narrative_concepts=concepts,
        temporal_preferences=([TemporalPreference(operator="before", end_year=year_to)] if year_to else
                              [TemporalPreference(operator="after", start_year=year_from)] if year_from else []),
        contextual_attributes=ContextualAttributes(genres=genre_values, release_year_from=year_from, release_year_to=year_to,
                                                   languages=language_values),
        uncertainty=uncertainty, clarification_needs=clarification,
        retrieval_plan=plan,
        interpretation=InterpretationMetadata(status="needs_clarification" if clarification else "ready"),
    )


def resolve_clarification(intent: QueryIntent, clarification_id: str, answer: str) -> QueryIntent:
    clarification = next((item for item in intent.clarification_needs if item.id == clarification_id), None)
    if clarification is None or answer not in clarification.answers:
        raise ValueError("clarification or answer was not found")
    selected = next((item for item in intent.preferred_attributes if item.evidence and "not too" in item.evidence[0].text.casefold()), None)
    preferred = list(intent.preferred_attributes)
    excluded = list(intent.excluded_attributes)
    hard_exclusions = list(intent.retrieval_plan.hard_exclusions)
    if selected:
        preferred.remove(selected)
        if answer == "strict_exclusion":
            excluded.append(selected.model_copy(update={"kind": "content_or_narrative", "value": selected.value,
                                                         "display_text": selected.value.title(), "confidence": 1.0}))
            hard_exclusions.append(selected.value)
        else:
            preferred.append(selected.model_copy(update={"confidence": 1.0}))
    return intent.model_copy(update={
        "preferred_attributes": preferred,
        "excluded_attributes": excluded,
        "uncertainty": [item for item in intent.uncertainty if item.state != "ambiguous"],
        "clarification_needs": [],
        "retrieval_plan": intent.retrieval_plan.model_copy(update={"hard_exclusions": list(dict.fromkeys(hard_exclusions))}),
        "interpretation": intent.interpretation.model_copy(update={"status": "ready"}),
    })


def refine_intent(intent: QueryIntent, query: str) -> QueryIntent:
    turn = intent.turn + 1
    if turn > 8:
        raise ValueError("refinement turn limit reached")
    update = interpret_query(query, session_id=intent.session_id, turn=turn)
    required = list(intent.required_constraints)
    preferred = list(intent.preferred_attributes)
    excluded = list(intent.excluded_attributes)
    changes: list[ContextChange] = []
    normalized = normalize_query(query)
    replacement = re.search(
        r"\b(?:replace|swap)\s+(?:the\s+)?(?P<old>[a-z0-9_ -]+?)\s+(?:with|for)\s+(?P<new>[^,.!?]+)",
        query,
        re.IGNORECASE,
    )
    replaced_value = None
    if replacement:
        old_value = normalize_query(replacement.group("old")).strip()
        new_value = normalize_query(replacement.group("new")).strip()
        new_value = re.sub(r"^(?:a|an|the)\s+", "", new_value)

        def canonical(value: str) -> str:
            return normalize_query(value).replace("_", " ").replace("romantic relationship", "romance").replace("romantic comedy", "romance")

        replaced_value = canonical(old_value)
        for item in list(required) + list(preferred):
            if canonical(item.value) == replaced_value:
                if item in required:
                    required.remove(item)
                if item in preferred:
                    preferred.remove(item)
                changes.append(ContextChange(action="replaced", target=f"{old_value} with {new_value}"[:100], turn=turn))

    if "remove romance" in normalized or "remove the romance" in normalized:
        romance_values = {"romance", "romantic_relationship", "romantic relationship", "romantic_comedy", "romantic comedy"}
        prior = [item for item in required + preferred if item.value.casefold() in romance_values]
        for item in prior:
            if item in required:
                required.remove(item)
            if item in preferred:
                preferred.remove(item)
            changes.append(ContextChange(action="removed", target=item.value, turn=turn))
        if not any(item.value == "romance" for item in excluded):
            excluded.append(_item(query, "content_or_narrative", "romance", "romance", None))
            changes.append(ContextChange(action="added", target="romance exclusion", turn=turn))
    if "less depressing" in normalized or "less bleak" in normalized:
        prior = [item for item in preferred if item.value in {"depressing", "bleak"}]
        for item in prior:
            preferred.remove(item)
            changes.append(ContextChange(action="replaced", target=item.value, turn=turn))

    for incoming in update.required_constraints:
        if incoming.kind in {"release_year", "language"}:
            prior_constraints = [item for item in required if item.kind == incoming.kind]
            if prior_constraints:
                required = [item for item in required if item.kind != incoming.kind]
                changes.append(ContextChange(action="replaced", target=incoming.kind, turn=turn))
        required.append(incoming)
        changes.append(ContextChange(action="added", target=incoming.value, turn=turn))
    incoming_preferred_year = [item for item in update.preferred_attributes if item.kind == "release_year"]
    if incoming_preferred_year:
        prior_years = [item for item in required if item.kind == "release_year"]
        if prior_years:
            required = [item for item in required if item.kind != "release_year"]
            changes.append(ContextChange(action="replaced", target="release_year preference", turn=turn))
    for incoming in update.preferred_attributes:
        if incoming.kind == "language":
            prior_languages = [item for item in preferred if item.kind == "language"]
            if prior_languages:
                preferred = [item for item in preferred if item.kind != "language"]
                changes.append(ContextChange(action="replaced", target="language preference", turn=turn))
            if any(item.kind == "language" for item in required):
                required = [item for item in required if item.kind != "language"]
                changes.append(ContextChange(action="replaced", target="language requirement with preference", turn=turn))
        if replaced_value and normalize_query(incoming.value).replace("_", " ") == replaced_value:
            continue
        if incoming.value not in {item.value for item in preferred}:
            preferred.append(incoming)
            changes.append(ContextChange(action="added", target=incoming.value, turn=turn))
    for incoming in update.excluded_attributes:
        if incoming.value not in {item.value for item in excluded}:
            excluded.append(incoming)
            changes.append(ContextChange(action="added", target=f"{incoming.value} exclusion", turn=turn))

    # User corrections remove matching old exclusions instead of letting them
    # silently reappear from earlier turns.
    if any(phrase in normalized for phrase in ("supernatural is fine", "horror is fine", "romance is fine")):
        terms = {"supernatural is fine": "supernatural_horror", "horror is fine": "horror", "romance is fine": "romance"}
        term = next(value for phrase, value in terms.items() if phrase in normalized)
        for item in list(excluded):
            if item.value == term:
                excluded.remove(item)
                changes.append(ContextChange(action="removed", target=f"{term} exclusion", turn=turn))

    contextual = intent.contextual_attributes.model_copy(deep=True)
    ctx_update = update.contextual_attributes
    contextual_values = contextual.model_dump()
    incoming_values = ctx_update.model_dump()
    for key in ("release_year_from", "release_year_to", "runtime_min", "runtime_max"):
        if incoming_values[key] is not None:
            contextual_values[key] = incoming_values[key]
    if ctx_update.genres:
        contextual_values["genres"] = list(dict.fromkeys([*contextual_values["genres"], *ctx_update.genres]))[:10]
    if ctx_update.languages:
        contextual_values["languages"] = list(ctx_update.languages)
    hard_filters = dict(intent.retrieval_plan.hard_filters)
    hard_filters.update(update.retrieval_plan.hard_filters)
    hard_filters.pop("release_year_from", None)
    hard_filters.pop("release_year_to", None)
    for item in required:
        if item.kind == "release_year" and item.numeric_value is not None:
            if item.operator == "lte":
                hard_filters["release_year_to"] = item.numeric_value
            elif item.operator == "gte":
                hard_filters["release_year_from"] = item.numeric_value
    if any(item.kind == "genre" and item.source == "explicit" for item in required):
        hard_filters["genres"] = list(dict.fromkeys(item.display_text for item in required if item.kind == "genre"))
    required_languages = [item.value for item in required if item.kind == "language"]
    if required_languages:
        hard_filters["language"] = required_languages[-1]
    elif any(item.kind == "language" for item in intent.required_constraints):
        hard_filters.pop("language", None)

    return update.model_copy(update={
        "required_constraints": required,
        "preferred_attributes": preferred,
        "excluded_attributes": excluded,
        "contextual_attributes": ContextualAttributes(**contextual_values),
        "context_changes": changes,
        "retrieval_plan": update.retrieval_plan.model_copy(update={
            "hard_filters": hard_filters,
            "hard_exclusions": list(dict.fromkeys([item.value for item in excluded])),
            "semantic_query": " ".join(item.display_text for item in [*required, *preferred]) or "movie discovery",
            "preferred_features": list(dict.fromkeys([*intent.retrieval_plan.preferred_features,
                                                        *update.retrieval_plan.preferred_features]))[:20],
        }),
    })
