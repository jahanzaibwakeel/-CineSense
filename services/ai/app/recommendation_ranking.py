"""A transparent reranking layer that uses retrieval ranks and explicit structured intent only."""
from __future__ import annotations

import re
from typing import Any

RANKING_VERSION = "intent-rank-v1"


def rank_recommendations(results: list[dict[str, Any]], intent) -> list[dict[str, Any]]:
    """RRF ranks are combined as ranks, never mixed with raw lexical/vector scores."""
    preferences = [item.value.casefold() for item in intent.preferred_attributes]
    output = []
    seen_titles: set[str] = set()
    for row in results:
        title_key = re.sub(r"\W+", " ", str(row.get("title", "")).casefold()).strip()
        if title_key and title_key in seen_titles:
            continue
        if title_key:
            seen_titles.add(title_key)
        semantic = row.get("semantic_rank")
        lexical = row.get("lexical_rank")
        semantic_component = 1.0 / (60 + semantic) if semantic else 0.0
        lexical_component = 1.0 / (60 + lexical) if lexical else 0.0
        signals = " ".join([*row.get("match_signals", []), *row.get("matched_fields", [])]).casefold()
        preference_matches = [value for value in preferences if value and value in signals]
        preference_component = min(len(preference_matches), 3) * 0.001
        score = semantic_component + lexical_component + preference_component
        row["ranking_version"] = RANKING_VERSION
        row["ranking_score"] = round(score, 8)
        row["ranking_components"] = {
            "rrf_semantic_rank_component": round(semantic_component, 8),
            "rrf_lexical_rank_component": round(lexical_component, 8),
            "explicit_preference_signal_count": len(preference_matches),
            "explicit_preference_component": round(preference_component, 8),
        }
        row["ranking_explanation"] = (
            "Ranked using its semantic and lexical positions in the permitted catalog. "
            "Preference signals are included only when retrieval fields matched; these scores are not probabilities."
        )
        output.append(row)
    output.sort(key=lambda row: (-row["ranking_score"], row.get("title", "").casefold(), row["movie_id"]))
    for index, row in enumerate(output, 1):
        row["final_rank"] = index
    return output
