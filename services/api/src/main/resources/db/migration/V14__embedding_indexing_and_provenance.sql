-- Phase 5 extends shared run tracking to source-independent semantic indexing.
ALTER TABLE ingestion_runs DROP CONSTRAINT ingestion_runs_job_type_check;
ALTER TABLE ingestion_runs ADD CONSTRAINT ingestion_runs_job_type_check
    CHECK (job_type IN ('DISCOVER','SEARCH','GENRES','RETRY_FAILURES','ENRICH','INDEX'));
ALTER TABLE ingestion_runs DROP CONSTRAINT ingestion_runs_enrich_source_check;
ALTER TABLE ingestion_runs ADD CONSTRAINT ingestion_runs_index_source_check
    CHECK ((job_type IN ('ENRICH','INDEX') AND catalog_source_id IS NULL)
        OR (job_type NOT IN ('ENRICH','INDEX') AND catalog_source_id IS NOT NULL));

-- The prior key omitted runtime options such as normalization, precision and query instruction.
ALTER TABLE embedding_spaces
    ADD COLUMN configuration jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN configuration_sha256 char(64) NOT NULL DEFAULT repeat('0',64)
        CHECK (configuration_sha256 ~ '^[a-f0-9]{64}$');
DO $migration$
DECLARE old_constraint record;
BEGIN
    SELECT conname INTO old_constraint FROM pg_constraint
    WHERE conrelid='embedding_spaces'::regclass AND contype='u'
      AND pg_get_constraintdef(oid)='UNIQUE (provider, model_name, immutable_revision, dimensions, instruction_version, template_version)';
    IF old_constraint.conname IS NULL THEN
        RAISE EXCEPTION 'Expected V7 embedding-space compatibility key was not found';
    END IF;
    EXECUTE format('ALTER TABLE embedding_spaces DROP CONSTRAINT %I', old_constraint.conname);
END
$migration$;
ALTER TABLE embedding_spaces
    ADD CONSTRAINT embedding_spaces_full_config_uq
    UNIQUE (provider,model_name,immutable_revision,dimensions,instruction_version,template_version,configuration_sha256);

ALTER TABLE movie_semantic_documents
    ADD COLUMN document_fingerprint char(64) CHECK (document_fingerprint IS NULL OR document_fingerprint ~ '^[a-f0-9]{64}$');
DO $migration$
DECLARE old_constraint record;
BEGIN
    SELECT conname INTO old_constraint FROM pg_constraint
    WHERE conrelid='movie_semantic_documents'::regclass AND contype='u'
      AND pg_get_constraintdef(oid)='UNIQUE (movie_id, template_version, document_locale, content_sha256)';
    IF old_constraint.conname IS NULL THEN
        RAISE EXCEPTION 'Expected V7 semantic-document content key was not found';
    END IF;
    EXECUTE format('ALTER TABLE movie_semantic_documents DROP CONSTRAINT %I', old_constraint.conname);
END
$migration$;
ALTER TABLE movie_semantic_documents
    ADD CONSTRAINT movie_semantic_documents_input_fingerprint_uq
    UNIQUE (movie_id,template_version,document_locale,document_fingerprint);

-- Store exactly which source records and current purpose-specific permissions contributed to each document.
ALTER TABLE source_usage_permissions ADD CONSTRAINT source_usage_permissions_id_source_uq UNIQUE (id,catalog_source_id);
ALTER TABLE source_records ADD CONSTRAINT source_records_id_source_uq UNIQUE (id,catalog_source_id);
CREATE TABLE semantic_document_sources (
    semantic_document_id uuid NOT NULL REFERENCES movie_semantic_documents(id) ON DELETE CASCADE,
    source_record_id uuid NOT NULL,
    catalog_source_id uuid NOT NULL,
    source_usage_permission_id uuid NOT NULL,
    source_policy_snapshot text NOT NULL CHECK (source_policy_snapshot='PERMITTED'),
    usage_policy_snapshot text NOT NULL CHECK (usage_policy_snapshot='PERMITTED'),
    permission_updated_at timestamptz NOT NULL,
    source_payload_sha256 bytea CHECK (source_payload_sha256 IS NULL OR octet_length(source_payload_sha256)=32),
    PRIMARY KEY (semantic_document_id,source_record_id),
    FOREIGN KEY (source_record_id,catalog_source_id) REFERENCES source_records(id,catalog_source_id),
    FOREIGN KEY (source_usage_permission_id,catalog_source_id) REFERENCES source_usage_permissions(id,catalog_source_id)
);
CREATE INDEX semantic_document_sources_source_idx ON semantic_document_sources(catalog_source_id,semantic_document_id);
CREATE INDEX semantic_document_sources_permission_idx ON semantic_document_sources(source_usage_permission_id,semantic_document_id);

CREATE TABLE embedding_index_checkpoints (
    embedding_space_id uuid PRIMARY KEY REFERENCES embedding_spaces(id) ON DELETE CASCADE,
    run_id uuid NOT NULL REFERENCES ingestion_runs(id),
    last_document_id uuid REFERENCES movie_semantic_documents(id),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE embedding_index_failures (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES ingestion_runs(id) ON DELETE CASCADE,
    embedding_space_id uuid NOT NULL REFERENCES embedding_spaces(id) ON DELETE CASCADE,
    semantic_document_id uuid NOT NULL REFERENCES movie_semantic_documents(id) ON DELETE CASCADE,
    failure_category text NOT NULL CHECK (failure_category IN ('MODEL','INVALID_VECTOR','PERMISSION','PERSISTENCE')),
    attempt_count integer NOT NULL DEFAULT 1 CHECK (attempt_count > 0),
    status text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','RESOLVED')),
    error_summary text NOT NULL CHECK (length(error_summary)<=300),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (embedding_space_id,semantic_document_id)
);
CREATE INDEX embedding_index_failures_retry_idx ON embedding_index_failures(embedding_space_id,created_at) WHERE status='OPEN';

CREATE TABLE embedding_document_failures (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES ingestion_runs(id) ON DELETE CASCADE,
    embedding_space_id uuid NOT NULL REFERENCES embedding_spaces(id) ON DELETE CASCADE,
    movie_id uuid NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    failure_category text NOT NULL CHECK (failure_category IN ('PERMISSION','DOCUMENT','PERSISTENCE')),
    attempt_count integer NOT NULL DEFAULT 1 CHECK (attempt_count > 0),
    status text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','RESOLVED')),
    error_summary text NOT NULL CHECK (length(error_summary)<=300),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (embedding_space_id,movie_id)
);
CREATE INDEX embedding_document_failures_open_idx ON embedding_document_failures(embedding_space_id,created_at) WHERE status='OPEN';

-- B-tree pattern_ops supports anchored 2+ character type-ahead where trigram indexes are weak.
CREATE INDEX movie_titles_normalized_prefix_idx ON movie_titles(normalized_title text_pattern_ops);
CREATE INDEX person_names_normalized_prefix_idx ON person_names(normalized_name text_pattern_ops);
