# CineSense database design (Phases 2–5)

## Design proposal

The schema separates canonical entities from sourced claims. A `movie` or `person` has a stable internal UUID; provider identifiers attach through source records. Every title, fact, credit, taxonomy label, content rating, and certification points to assertion provenance. Provenance records the source evidence, origin, confidence, review state, model revision, prompt version, and supersession chain where applicable. This preserves disagreements and corrections without overwriting source history.

Movie discovery needs conventional metadata and nuanced narrative concepts. A reusable `taxonomy_categories` / `taxonomy_terms` hierarchy provides `genre`, `theme`, `activity`, `relationship_dynamic`, `plot_element`, `narrative_trait`, and `psychological_element` categories. Movie associations are assertions with polarity, relevance, and provenance. This keeps the vocabulary extensible while preserving category-specific reporting; a fixed genre-only enum would be simpler but too narrow for natural-language discovery.

Content attributes describe intensity by dimension and use explicit `UNKNOWN`; regional certifications remain a separate table because a certification is a jurisdiction-specific official label, not a universal measure of violence, nudity, or other content. Semantic text is stored only when its source policy is `PERMITTED`. Reference-only or unknown policy rows retain hashes and evidence references but no generated text. Embeddings are keyed by a declared model revision, dimension, instruction version, and document template version. A foreign key and dimension check prevent mixing vectors from incompatible spaces. An ANN index is deferred until a real embedding model, workload, and latency/recall measurements exist; initial exact search can use PostgreSQL and avoids a premature index per model.

The schema does not copy raw provider payloads or fabricate catalog data. `source_records` retain provider identity, retrieval time, source revision, URI, and optional payload hash. Evidence excerpts are optional and should be stored only where the source terms permit them. Field-level assertions use typed value columns rather than an opaque JSON document, so basic constraints and filters remain queryable. Their tradeoff is that adding a new canonical fact requires a reviewed migration.

## Entity and relationship map

```mermaid
erDiagram
  CATALOG_SOURCES ||--o{ SOURCE_RECORDS : identifies
  SOURCE_RECORDS ||--o{ EVIDENCE_RECORDS : supports
  EVIDENCE_RECORDS ||--o{ ASSERTION_PROVENANCE : substantiates
  MODEL_VERSIONS ||--o{ ASSERTION_PROVENANCE : infers
  MOVIES ||--o{ MOVIE_TITLES : named_by
  MOVIES ||--o{ MOVIE_FACT_ASSERTIONS : described_by
  MOVIES ||--o{ MOVIE_SOURCE_LINKS : reconciled_to
  SOURCE_RECORDS ||--o| MOVIE_SOURCE_LINKS : maps_to
  MOVIES ||--o{ MOVIE_TAXONOMY_ASSERTIONS : characterized_by
  TAXONOMY_CATEGORIES ||--o{ TAXONOMY_TERMS : groups
  TAXONOMY_TERMS ||--o{ MOVIE_TAXONOMY_ASSERTIONS : asserted_for
  PEOPLE ||--o{ PERSON_NAMES : named_by
  MOVIES ||--o{ MOVIE_CREDITS : credits
  PEOPLE ||--o{ MOVIE_CREDITS : credited
  MOVIES ||--o{ CONTENT_ATTRIBUTE_ASSERTIONS : assessed_by
  CONTENT_DIMENSIONS ||--o{ CONTENT_ATTRIBUTE_ASSERTIONS : dimension
  MOVIES ||--o{ MOVIE_CERTIFICATIONS : classified_in
  MOVIES ||--o{ MOVIE_SEMANTIC_DOCUMENTS : summarized_by
  MOVIE_SEMANTIC_DOCUMENTS ||--o{ MOVIE_EMBEDDINGS : embedded_as
  EMBEDDING_SPACES ||--o{ MOVIE_EMBEDDINGS : defines
  MOVIE_SEMANTIC_DOCUMENTS ||--o{ SEMANTIC_DOCUMENT_SOURCES : traced_to
  SOURCE_RECORDS ||--o{ SEMANTIC_DOCUMENT_SOURCES : contributes
  SOURCE_USAGE_PERMISSIONS ||--o{ SEMANTIC_DOCUMENT_SOURCES : snapshots
  EMBEDDING_SPACES ||--o| EMBEDDING_INDEX_CHECKPOINTS : resumes
  ASSERTION_PROVENANCE ||--o{ MOVIE_TITLES : supports
  ASSERTION_PROVENANCE ||--o{ MOVIE_FACT_ASSERTIONS : supports
  ASSERTION_PROVENANCE ||--o{ MOVIE_TAXONOMY_ASSERTIONS : supports
  ASSERTION_PROVENANCE ||--o{ CONTENT_ATTRIBUTE_ASSERTIONS : supports
  ASSERTION_PROVENANCE ||--o{ MOVIE_CREDITS : supports
```

## Migration sequence

| Migration | Responsibility |
|---|---|
| `V1` | Enable pgvector and `pg_trgm`. |
| `V2` | Source registry and records, evidence, model versions, assertion provenance. |
| `V3` | Movie identity, localized titles, provider links, typed factual assertions, production countries. |
| `V4` | Extensible narrative taxonomy, category seeds, movie taxonomy assertions. |
| `V5` | Person identity, localized names, provider links, cast and crew credits. |
| `V6` | Content dimensions/assertions and region-specific certifications. |
| `V7` | Rights-aware semantic documents, evidence links, immutable embedding-space metadata and vectors. |
| `V8` | Full-text, trigram and relationship indexes. |
| `V9` | Canonical localized movie text assertions; ingestion runs, page checkpoints, sanitized failures, quality metrics, semantic-document stale markers. |
| `V10` | Provider genre/company source links and external IDs; provider-claim idempotency and temporal indexes; nullable cast character support. |
| `V11` | Reviewable title/year identity match candidates without automatic movie merges. |
| `V12` | Validity history for provider-sourced movie/production-company relationships. |
| `V13` | Purpose-specific AI-use permission, taxonomy aliases, enrichment generations/candidates/evidence, and human review events. |
| `V14` | Embedding configuration hashes and document fingerprints, source/permission snapshots, index checkpoints and classified failures, plus title/person prefix indexes. |

Flyway runs these in version order at API startup. Applied migrations are immutable; schema updates use a new migration and Hibernate runs in `validate` mode only.

Phase 3 adds canonical overview/tagline as source assertions rather than using semantic documents as the source of synopsis. `ingestion_runs`, `ingestion_checkpoints`, `ingestion_failures`, and `ingestion_quality_metrics` record bounded job progress and recovery. V10 enables TMDB `GENRE` and `COMPANY` source-record types, maps external identifiers and company data, and supports temporal relationships. V11 stores fuzzy title/year candidates with score and signals for human review; V12 versions production-company membership. Matching never merges records itself.

V13 permission records are independent from provider access or persistence permission. Phase 5 semantic document sources record each source record and the exact `AI_ENRICHMENT` permission row/update time and payload hash used. Retrieval fails closed if any contributing source or permission changed. `embedding_index_checkpoints`, `embedding_index_failures`, and `embedding_document_failures` preserve bounded indexing progress and sanitized errors. Embedding-space configuration hashes distinguish preprocessing/normalization/query-instruction choices; document fingerprints distinguish content, source evidence, locale and template inputs. See [Phase 5 retrieval](docs/phase-5-retrieval.md) for operational detail.

## Constraints and search indexes

- Provider/entity/external-ID is unique, preventing duplicate imported identity mappings.
- One primary movie title and person name is permitted per locale; alternate/transliterated names remain available.
- Assertions require provenance. Confidence/relevance is bounded between 0 and 1, and review state distinguishes accepted, rejected, disputed, and unreviewed claims.
- Fact assertions use typed columns and valid-time bounds. Content intensity distinguishes `NONE` from `UNKNOWN`.
- Semantic document text must be absent unless policy is explicitly `PERMITTED`.
- Embedding rows reference an embedding space and must match both its declared dimension and actual vector dimension.
- `pg_trgm` GIN indexes support fuzzy lookup for titles and person names. Prefix B-trees support anchored short-query type-ahead. PostgreSQL full-text GIN indexes eligible semantic documents. Foreign-key and reverse-lookup indexes support joins and filters.

Trigram indexes are most selective for terms of three or more characters. Short prefixes such as `ja` use the dedicated B-tree; short cast-name infix matches such as `ja` in `rajab` use a bounded candidate branch and a five-second retrieval statement timeout. That infix fallback may scan names at scale; a dedicated bigram index should be considered only after measuring catalog volume and latency.

## Versioning and provenance rules

The internal UUID does not replace a provider identifier. Source links retain each provider record so records can be reconciled or split later. Evidence is attached to provenance, and each canonical field assertion points to its provenance row. Model inference records a model version and optional prompt version; a human review creates a new assertion or supersession rather than erasing model output. A source correction creates a new claim and closes or supersedes the prior claim according to the ingestion policy.

Vector spaces include provider, model name, immutable model revision, dimensions, instruction version, document template, normalization/preprocessing configuration hash, similarity metric and lifecycle. Old and new spaces can coexist through controlled migration. Phase 5 uses exact pgvector scans; ANN indexing remains deferred until measured catalog-size recall/latency justifies it. Model downloads are lazy and optional, and bulk catalog indexing requires an explicit bounded CLI run.
