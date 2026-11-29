-- AI use is a distinct purpose from provider ingestion and persistence. No source receives
-- permission by default. A reviewed explicit PERMITTED row is required before inference.
ALTER TABLE ingestion_runs DROP CONSTRAINT ingestion_runs_job_type_check;
ALTER TABLE ingestion_runs ADD CONSTRAINT ingestion_runs_job_type_check
    CHECK (job_type IN ('DISCOVER','SEARCH','GENRES','RETRY_FAILURES','ENRICH'));
ALTER TABLE ingestion_runs ALTER COLUMN catalog_source_id DROP NOT NULL;
ALTER TABLE ingestion_runs ADD CONSTRAINT ingestion_runs_enrich_source_check
    CHECK ((job_type='ENRICH' AND catalog_source_id IS NULL) OR (job_type<>'ENRICH' AND catalog_source_id IS NOT NULL));

CREATE TABLE source_usage_permissions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    catalog_source_id uuid NOT NULL REFERENCES catalog_sources(id) ON DELETE CASCADE,
    purpose text NOT NULL CHECK (purpose IN ('AI_ENRICHMENT')),
    policy text NOT NULL CHECK (policy IN ('PERMITTED','PROHIBITED','UNKNOWN')),
    terms_uri text,
    reviewed_on date,
    reviewed_by text,
    rationale text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (catalog_source_id, purpose),
    CHECK (policy <> 'PERMITTED' OR (reviewed_on IS NOT NULL AND reviewed_by IS NOT NULL AND length(btrim(rationale)) > 0))
);

CREATE TABLE taxonomy_term_aliases (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    taxonomy_term_id uuid NOT NULL REFERENCES taxonomy_terms(id) ON DELETE CASCADE,
    alias text NOT NULL CHECK (length(btrim(alias)) BETWEEN 1 AND 200),
    normalized_alias text NOT NULL CHECK (length(btrim(normalized_alias)) BETWEEN 1 AND 200),
    approved boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (taxonomy_term_id, normalized_alias)
);
CREATE INDEX taxonomy_term_alias_lookup_idx ON taxonomy_term_aliases(normalized_alias) WHERE approved;

CREATE TABLE enrichment_generations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES ingestion_runs(id) ON DELETE CASCADE,
    movie_id uuid NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    model_version_id uuid NOT NULL REFERENCES model_versions(id),
    fingerprint char(64) NOT NULL CHECK (fingerprint ~ '^[a-f0-9]{64}$'),
    prompt_version text NOT NULL,
    configuration jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('GENERATED','SCHEMA_VALID','EVIDENCE_LINKED','PENDING_REVIEW','HUMAN_REVIEWED','APPROVED','REJECTED','FAILED','SKIPPED')),
    generation_attempt integer NOT NULL DEFAULT 1 CHECK (generation_attempt > 0),
    skip_reason text,
    input_assertion_ids uuid[] NOT NULL DEFAULT '{}',
    input_sha256 char(64) CHECK (input_sha256 IS NULL OR input_sha256 ~ '^[a-f0-9]{64}$'),
    output_sha256 char(64) CHECK (output_sha256 IS NULL OR output_sha256 ~ '^[a-f0-9]{64}$'),
    error_category text,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    UNIQUE (movie_id, fingerprint, generation_attempt)
);
CREATE INDEX enrichment_generations_run_idx ON enrichment_generations(run_id, started_at);
CREATE INDEX enrichment_generations_status_idx ON enrichment_generations(status, started_at);

CREATE TABLE enrichment_candidates (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    generation_id uuid NOT NULL REFERENCES enrichment_generations(id) ON DELETE CASCADE,
    movie_id uuid NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    candidate_type text NOT NULL CHECK (candidate_type IN ('TAXONOMY','CONTENT_ATTRIBUTE')),
    taxonomy_category_key text,
    taxonomy_term_id uuid REFERENCES taxonomy_terms(id),
    proposed_term text,
    polarity text CHECK (polarity IN ('PRESENT','ABSENT','UNCERTAIN')),
    content_dimension_id uuid REFERENCES content_dimensions(id),
    intensity text CHECK (intensity IN ('NONE','MILD','MODERATE','STRONG','UNKNOWN')),
    evidence_assessment text NOT NULL CHECK (evidence_assessment IN ('SUPPORTED','CONTRADICTION','CONFLICT','INSUFFICIENT','UNKNOWN')),
    confidence numeric(5,4) CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    provenance_id uuid NOT NULL REFERENCES assertion_provenance(id),
    status text NOT NULL DEFAULT 'PENDING_REVIEW' CHECK (status IN ('PENDING_REVIEW','NEEDS_MAPPING','APPROVED','REJECTED')),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((candidate_type='TAXONOMY' AND taxonomy_category_key IS NOT NULL AND (taxonomy_term_id IS NOT NULL OR proposed_term IS NOT NULL) AND polarity IS NOT NULL AND content_dimension_id IS NULL AND intensity IS NULL)
        OR (candidate_type='CONTENT_ATTRIBUTE' AND content_dimension_id IS NOT NULL AND intensity IS NOT NULL AND taxonomy_category_key IS NULL AND taxonomy_term_id IS NULL AND proposed_term IS NULL AND polarity IS NULL))
);
CREATE INDEX enrichment_candidates_review_idx ON enrichment_candidates(status, created_at);
CREATE INDEX enrichment_candidates_movie_idx ON enrichment_candidates(movie_id, created_at);

CREATE TABLE enrichment_candidate_evidence (
    candidate_id uuid NOT NULL REFERENCES enrichment_candidates(id) ON DELETE CASCADE,
    movie_text_assertion_id uuid NOT NULL REFERENCES movie_text_assertions(id),
    quote_start integer NOT NULL CHECK (quote_start >= 0),
    quote_end integer NOT NULL CHECK (quote_end > quote_start),
    quote_sha256 char(64) NOT NULL CHECK (quote_sha256 ~ '^[a-f0-9]{64}$'),
    input_sha256 char(64) NOT NULL CHECK (input_sha256 ~ '^[a-f0-9]{64}$'),
    relation text NOT NULL CHECK (relation IN ('SUPPORTS','CONTRADICTS','CONFLICTS','INSUFFICIENT','UNKNOWN')),
    PRIMARY KEY (candidate_id, movie_text_assertion_id, quote_start, quote_end)
);

CREATE TABLE enrichment_review_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id uuid NOT NULL REFERENCES enrichment_candidates(id) ON DELETE CASCADE,
    decision text NOT NULL CHECK (decision IN ('APPROVED','REJECTED')),
    reviewer text NOT NULL CHECK (length(btrim(reviewer)) > 0),
    rationale text,
    assertion_provenance_id uuid REFERENCES assertion_provenance(id),
    reviewed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX enrichment_review_candidate_idx ON enrichment_review_events(candidate_id, reviewed_at);
