from app.llm_understanding import IntentDraft, ExtractedItem, MockInstructionProvider, apply_draft
from app.query_understanding import interpret_query, refine_intent
from app.recommendation_ranking import rank_recommendations
from pydantic import ValidationError


def test_mock_instruction_provider_produces_validated_explicit_intent():
    query = "I want a psychological thriller, preferably remote, with no supernatural horror"
    draft = IntentDraft(
        required=[ExtractedItem(kind="genre", value="Thriller", evidence_text="psychological thriller")],
        preferred=[ExtractedItem(kind="setting", value="remote setting", evidence_text="remote")],
        excluded=[ExtractedItem(kind="content_attribute", value="supernatural horror", evidence_text="no supernatural horror")],
    )
    provider = MockInstructionProvider(draft)
    parsed = apply_draft(interpret_query(query), provider.interpret(query), model_id=provider.model_id, revision=provider.revision)
    assert parsed.required_constraints[0].value == "thriller"
    assert parsed.excluded_attributes[0].evidence[0].text == "no supernatural horror"
    assert parsed.preferred_attributes[0].source == "explicit"


def test_evaluation_trace_output_is_bounded_and_redacts_credential_shaped_values():
    from app.llm_understanding import redact_model_output

    output = redact_model_output("Bearer abcdefghijk api_key=private123 hf_abcdefghijklmno password=hidden")
    assert "abcdefghijk" not in output
    assert "private123" not in output
    assert "hf_abcdefghijklmno" not in output
    assert "hidden" not in output
    assert len(redact_model_output("x" * 9000)) == 8000


def test_model_intent_with_unverifiable_evidence_is_discarded():
    query = "A quiet story about grief"
    draft = IntentDraft(required=[ExtractedItem(kind="genre", value="Horror", evidence_text="comedy")])
    parsed = apply_draft(interpret_query(query), draft, model_id="mock", revision="test")
    assert parsed.required_constraints == []


def test_qwen_concise_value_alias_is_normalized_but_unknown_fields_are_rejected():
    draft = IntentDraft.model_validate({
        "required": [{"kind": "genre", "concise_value": "psychological thriller", "evidence_text": "psychological thriller"}],
    })
    assert draft.required[0].value == "psychological thriller"
    assert draft.model_dump()["required"][0]["value"] == "psychological thriller"
    try:
        IntentDraft.model_validate({"required": [{
            "kind": "genre", "concise_value": "thriller", "evidence_text": "thriller", "unsupported": True,
        }]})
    except ValidationError:
        pass
    else:
        raise AssertionError("unknown model output fields must remain forbidden")


def test_model_hard_classification_requires_deterministic_hard_signal():
    query = "I want something lonely and melancholic, but not completely depressing"
    draft = IntentDraft(excluded=[ExtractedItem(
        kind="tone", value="completely depressing", evidence_text="not completely depressing",
    )])
    parsed = apply_draft(interpret_query(query), draft, model_id="qwen-test", revision="test")
    assert parsed.excluded_attributes == []
    assert {item.value for item in parsed.preferred_attributes} == {"lonely", "melancholic"}
    assert any("not confirm a hard exclusion" in item.reason for item in parsed.uncertainty)


def test_reference_movie_is_preserved_with_its_evidence_span():
    query = "I liked Vertigo; find something with a similar unsettling perspective"
    parsed = apply_draft(interpret_query(query), IntentDraft(reference_movies=[ExtractedItem(
        kind="movie", value="Vertigo", evidence_text="Vertigo",
    )]), model_id="qwen-test", revision="test")
    assert len(parsed.reference_movies) == 1
    assert parsed.reference_movies[0].kind == "reference_movie"
    assert parsed.reference_movies[0].value == "Vertigo"
    assert parsed.reference_movies[0].evidence[0].text == "Vertigo"


def test_reference_movie_rejects_whole_query_as_a_hallucinated_title():
    query = "A slow-burn mystery about betrayal and obsession with an unreliable narrator"
    parsed = apply_draft(interpret_query(query), IntentDraft(reference_movies=[ExtractedItem(
        kind="film", value=query, evidence_text=query,
    )]), model_id="qwen-test", revision="test")
    assert parsed.reference_movies == []


def test_hedged_negative_is_not_recast_as_positive_preference():
    query = "I want something lonely and melancholic, but not completely depressing"
    parsed = apply_draft(interpret_query(query), IntentDraft(preferred=[ExtractedItem(
        kind="tone", value="completely depressing", evidence_text="not completely depressing",
    )]), model_id="qwen-test", revision="test")
    assert {item.value for item in parsed.preferred_attributes} == {"lonely", "melancholic"}
    assert any("hedged" in item.reason for item in parsed.uncertainty)


def test_structured_uncertainty_and_narrative_keep_exact_evidence():
    query = "A lonely story, but not completely depressing"
    draft = IntentDraft(
        narrative=[ExtractedItem(kind="mood", value="lonely", evidence_text="lonely story")],
        uncertain=[ExtractedItem(kind="mood", value="not completely depressing",
                                 evidence_text="not completely depressing")],
    )
    parsed = apply_draft(interpret_query(query), draft, model_id="qwen-test", revision="test")
    assert parsed.narrative_concepts[-1].evidence[0].text == "lonely story"
    assert parsed.uncertainty[-1].evidence[0].text == "not completely depressing"


def test_ambiguous_genre_language_does_not_create_a_hard_filter():
    parsed = apply_draft(interpret_query("Maybe something tense, though I am not sure I want horror"),
        IntentDraft(uncertain=[ExtractedItem(kind="genre", value="horror",
            evidence_text="not sure I want horror")]), model_id="qwen-test", revision="test")
    assert parsed.required_constraints == []
    assert "genres" not in parsed.retrieval_plan.hard_filters
    assert any(item.value == "horror" for item in parsed.preferred_attributes)
    assert any(item.state == "ambiguous" for item in parsed.uncertainty)


def test_narrative_extraction_becomes_a_retrieval_preference():
    parsed = apply_draft(interpret_query("A story with a tense friendship"),
        IntentDraft(narrative=[ExtractedItem(kind="relationship", value="tense friendship",
            evidence_text="tense friendship")]), model_id="qwen-test", revision="test")
    assert any(item.value == "tense friendship" for item in parsed.preferred_attributes)
    assert "tense friendship" in parsed.retrieval_plan.preferred_features


def test_supported_exclusion_is_not_duplicated_by_model_output():
    query = "A mystery with no supernatural horror"
    parsed = apply_draft(interpret_query(query), IntentDraft(excluded=[ExtractedItem(
        kind="content_attribute", value="supernatural horror", evidence_text="no supernatural horror",
    )]), model_id="qwen-test", revision="test")
    assert len(parsed.excluded_attributes) == 1
    assert parsed.retrieval_plan.hard_exclusions == ["supernatural_horror"]


def test_qwen_romantic_relationship_is_refinable_and_explicit_genre_is_retained():
    query = "I want a psychological thriller with a romantic relationship"
    draft = IntentDraft(required=[
        ExtractedItem(kind="genre", value="psychological thriller", evidence_text="I want a psychological thriller"),
        ExtractedItem(kind="relationship", value="romantic relationship", evidence_text="romantic relationship"),
    ])
    parsed = apply_draft(interpret_query(query), draft, model_id="qwen-test", revision="test")
    assert any(item.value == "psychological thriller" for item in parsed.required_constraints)
    assert any(item.value in {"romantic relationship", "romantic_relationship"} for item in parsed.preferred_attributes)
    refined = refine_intent(parsed, "Keep the psychological tension, remove the romance")
    assert all(item.value not in {"romantic relationship", "romantic_relationship"}
               for item in refined.required_constraints + refined.preferred_attributes)
    assert any(item.value == "romance" for item in refined.excluded_attributes)


def test_ranking_is_deterministic_uses_ranks_and_deduplicates_titles():
    intent = interpret_query("quiet, melancholic mystery")
    rows = [
        {"movie_id":"2","title":"Beta","semantic_rank":1,"lexical_rank":None,"match_signals":["semantic_match"],"matched_fields":[]},
        {"movie_id":"1","title":"Alpha","semantic_rank":None,"lexical_rank":1,"match_signals":["lexical_match"],"matched_fields":[]},
        {"movie_id":"3","title":"Alpha!","semantic_rank":1,"lexical_rank":1,"match_signals":["semantic_match","lexical_match"],"matched_fields":[]},
    ]
    first=rank_recommendations(rows,intent)
    second=rank_recommendations([dict(row) for row in rows],intent)
    assert [row["movie_id"] for row in first] == [row["movie_id"] for row in second]
    assert len(first)==2
    assert all("ranking_score" in row and "ranking_components" in row for row in first)
    assert first[0]["ranking_score"] < 1
