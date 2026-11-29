# Phase 5 retrieval judgments

`phase5-query-set-v1.jsonl` is a fixed, human-authored 50-query prompt set spanning titles, genres, themes, relationships, plot, activities, psychological elements, narrative form, ambiguity, preferences, exclusions, and mixed narrative requests.

It is **not an evaluation judgment dataset** yet. Every row has `label_source: "UNJUDGED"`, `judgment_status: "PENDING"`, null judge metadata, and an empty `relevant_movie_ids` list. Do not run it as if those were human labels. The evaluator rejects rows unless they have:

- `label_source: "human"`
- `judgment_status: "COMPLETE"`
- `judge_id` and ISO-8601 `judged_at`
- `dataset_version`
- `query` and `relevant_movie_ids` (movie UUIDs from an authorized catalog)

For each query, a reviewer should search the permitted catalog, judge relevance using an agreed rubric, record relevant movie IDs, and preserve the query text and version. If no catalog movie is relevant, the reviewer may mark the judgment complete with an empty list and document that review decision. Keep the labeled file separate from production catalog data. Do not use model-generated labels as ground truth.

The current evaluation framework uses binary relevance (a movie ID is relevant or not) for Precision@K, Recall@K, NDCG@K, MRR and coverage. Human judgments and actual metrics are still outstanding; no performance claims are attached to this query set.
