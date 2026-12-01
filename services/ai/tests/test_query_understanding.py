import unittest

from pydantic import ValidationError

from app.query_understanding import (QueryIntent, interpret_query, refine_intent,
                                     resolve_clarification)


class QueryUnderstandingTests(unittest.TestCase):
    def test_explicit_genre_and_narrative_preference_are_separate(self):
        intent = interpret_query("I want a psychological thriller involving manipulation", session_id="a" * 32)

        self.assertEqual(intent.schema_version, "query-understanding-v1")
        self.assertEqual([item.value for item in intent.required_constraints], ["thriller"])
        self.assertIn("manipulation", [item.value for item in intent.preferred_attributes])
        self.assertEqual(intent.retrieval_plan.hard_filters["genres"], ["Thriller"])
        self.assertEqual(intent.interpretation.status, "ready")

    def test_explicit_exclusion_is_not_added_to_semantic_query(self):
        intent = interpret_query("A slow-burn mystery, but no supernatural horror")

        self.assertEqual([item.value for item in intent.excluded_attributes], ["supernatural_horror"])
        self.assertEqual(intent.retrieval_plan.hard_exclusions, ["supernatural_horror"])
        self.assertNotIn("supernatural", intent.retrieval_plan.semantic_query)
        self.assertIn("slow-burn", intent.retrieval_plan.semantic_query)

    def test_fallback_handles_supernatural_elements_and_rather_than_exclusions_without_duplicates(self):
        intent = interpret_query("An intense mystery that stays grounded rather than horror, without supernatural elements")

        self.assertIn("horror", intent.retrieval_plan.hard_exclusions)
        self.assertIn("supernatural", intent.retrieval_plan.hard_exclusions)
        self.assertNotIn("horror", [item.value for item in intent.preferred_attributes])
        self.assertEqual(sum(item.value == "mystery" for item in intent.required_constraints + intent.preferred_attributes), 1)

    def test_year_boundary_becomes_inclusive_supported_filter(self):
        intent = interpret_query("Find a thriller released before 2000")

        self.assertEqual(intent.contextual_attributes.release_year_to, 1999)
        self.assertEqual(intent.retrieval_plan.hard_filters["release_year_to"], 1999)
        self.assertEqual(intent.required_constraints[-1].numeric_value, 1999)

    def test_supported_language_is_extracted_without_treating_a_preference_as_a_hard_filter(self):
        required = interpret_query("I want a film in French")
        self.assertEqual(required.contextual_attributes.languages, ["fr"])
        self.assertEqual(required.retrieval_plan.hard_filters["language"], "fr")
        self.assertEqual(next(item for item in required.required_constraints if item.kind == "language").value, "fr")

        preferred = interpret_query("A mystery, preferably in Japanese")
        self.assertEqual(preferred.contextual_attributes.languages, ["ja"])
        self.assertNotIn("language", preferred.retrieval_plan.hard_filters)
        self.assertTrue(any(item.kind == "language" for item in preferred.preferred_attributes))

        initial = interpret_query("I want a film in French")
        refined = refine_intent(initial, "Preferably in Japanese")
        self.assertEqual(refined.contextual_attributes.languages, ["ja"])
        self.assertNotIn("language", refined.retrieval_plan.hard_filters)
        self.assertFalse(any(item.value == "fr" for item in refined.required_constraints))
        self.assertTrue(any(item.value == "ja" for item in refined.preferred_attributes))

    def test_preferred_year_is_not_a_hard_filter_and_exact_title_stays_searchable(self):
        preferred = interpret_query("A thriller, preferably before 2000")
        self.assertFalse(any(item.kind == "release_year" for item in preferred.required_constraints))
        self.assertTrue(any(item.kind == "release_year" for item in preferred.preferred_attributes))
        self.assertNotIn("release_year_to", preferred.retrieval_plan.hard_filters)

        title = interpret_query("The Black Widow")
        self.assertEqual(title.retrieval_plan.semantic_query, "the black widow")

    def test_refinement_can_soften_previous_year_requirement(self):
        initial = interpret_query("Find me a thriller before 2000")
        refined = refine_intent(initial, "Preferably before 2000")
        self.assertFalse(any(item.kind == "release_year" for item in refined.required_constraints))
        self.assertTrue(any(item.kind == "release_year" for item in refined.preferred_attributes))
        self.assertNotIn("release_year_to", refined.retrieval_plan.hard_filters)

    def test_ambiguous_tone_asks_one_focused_clarification(self):
        intent = interpret_query("Something not too dark")

        self.assertEqual(len(intent.clarification_needs), 1)
        self.assertEqual(intent.interpretation.status, "needs_clarification")
        self.assertEqual(intent.uncertainty[0].state, "ambiguous")
        resolved = resolve_clarification(intent, intent.clarification_needs[0].id, "strict_exclusion")
        self.assertEqual(resolved.interpretation.status, "ready")
        self.assertFalse(resolved.clarification_needs)
        self.assertEqual(resolved.retrieval_plan.hard_exclusions, ["dark"])

    def test_not_too_bleak_remains_ambiguous(self):
        intent = interpret_query("Something dark, but not too bleak")
        self.assertEqual(len(intent.clarification_needs), 1)
        self.assertEqual(intent.uncertainty[0].state, "ambiguous")
        self.assertEqual(intent.retrieval_plan.hard_exclusions, [])

    def test_refinement_preserves_active_requirements_and_removes_romance(self):
        initial = interpret_query("I want a psychological thriller with romance", session_id="b" * 32)
        refined = refine_intent(initial, "Before 2000, keep the psychological element but remove romance")

        self.assertEqual(refined.turn, 2)
        self.assertIn("thriller", [item.value for item in refined.required_constraints])
        self.assertIn("psychological_tension", [item.value for item in refined.preferred_attributes])
        self.assertNotIn("romance", [item.value for item in refined.preferred_attributes])
        self.assertIn("romance", refined.retrieval_plan.hard_exclusions)
        self.assertEqual(refined.contextual_attributes.release_year_to, 1999)

    def test_removed_exclusion_does_not_resurrect(self):
        initial = interpret_query("I want a thriller with no supernatural horror", session_id="c" * 32)
        refined = refine_intent(initial, "Supernatural is fine")

        self.assertNotIn("supernatural_horror", [item.value for item in refined.excluded_attributes])
        self.assertNotIn("supernatural_horror", refined.retrieval_plan.hard_exclusions)

    def test_schema_rejects_unknown_fields_and_inferred_hard_constraints(self):
        intent = interpret_query("A mystery")
        with self.assertRaises(ValidationError):
            QueryIntent.model_validate({**intent.model_dump(), "sql": "DROP TABLE movies"})
        unsafe = intent.model_dump()
        unsafe["required_constraints"] = [{"id": "x", "kind": "genre", "value": "thriller",
            "display_text": "Thriller", "source": "inferred", "confidence": 0.4}]
        with self.assertRaises(ValidationError):
            QueryIntent.model_validate(unsafe)

    def test_query_bounds_and_normalization(self):
        with self.assertRaises(ValidationError):
            interpret_query("x")
        with self.assertRaises(ValidationError):
            interpret_query("a" * 501)
        intent = interpret_query("  A   FILM  ")
        self.assertEqual(intent.normalized_query, "a film")


if __name__ == "__main__":
    unittest.main()
