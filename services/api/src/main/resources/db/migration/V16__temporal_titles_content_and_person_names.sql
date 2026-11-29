-- Make all semantic-document assertion families temporal and allow dataset import runs.
ALTER TABLE movie_titles
    ADD COLUMN valid_from timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN valid_to timestamptz,
    ADD CONSTRAINT movie_titles_validity_check CHECK (valid_to IS NULL OR valid_to > valid_from);
DROP INDEX movie_titles_primary_locale_uq;
CREATE UNIQUE INDEX movie_titles_primary_locale_current_uq
    ON movie_titles(movie_id, locale) WHERE title_type='PRIMARY' AND valid_to IS NULL;
DROP INDEX movie_titles_assertion_uq;
CREATE UNIQUE INDEX movie_titles_current_assertion_uq
    ON movie_titles(movie_id, title, normalized_title, locale, title_type, provenance_id) WHERE valid_to IS NULL;
CREATE INDEX movie_titles_current_idx ON movie_titles(movie_id, locale, valid_from DESC) WHERE valid_to IS NULL;

ALTER TABLE content_attribute_assertions
    ADD COLUMN valid_from timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN valid_to timestamptz,
    ADD CONSTRAINT content_attribute_validity_check CHECK (valid_to IS NULL OR valid_to > valid_from);
DO $$
DECLARE constraint_name text;
BEGIN
    SELECT conname INTO constraint_name FROM pg_constraint
    WHERE conrelid='content_attribute_assertions'::regclass AND contype='u'
      AND pg_get_constraintdef(oid)='UNIQUE (movie_id, content_dimension_id, provenance_id)';
    IF constraint_name IS NOT NULL THEN
        EXECUTE format('ALTER TABLE content_attribute_assertions DROP CONSTRAINT %I', constraint_name);
    END IF;
END $$;
CREATE UNIQUE INDEX content_attribute_current_assertion_uq
    ON content_attribute_assertions(movie_id, content_dimension_id, provenance_id) WHERE valid_to IS NULL;
CREATE INDEX content_attribute_current_idx
    ON content_attribute_assertions(movie_id, content_dimension_id, valid_from DESC) WHERE valid_to IS NULL;

ALTER TABLE person_names
    ADD COLUMN valid_from timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN valid_to timestamptz,
    ADD CONSTRAINT person_names_validity_check CHECK (valid_to IS NULL OR valid_to > valid_from);
DROP INDEX person_names_primary_locale_uq;
DROP INDEX person_names_assertion_uq;
CREATE UNIQUE INDEX person_names_primary_locale_current_uq
    ON person_names(person_id, locale) WHERE name_type='PRIMARY' AND valid_to IS NULL;
CREATE UNIQUE INDEX person_names_current_assertion_uq
    ON person_names(person_id, normalized_name, locale, name_type, provenance_id) WHERE valid_to IS NULL;
CREATE INDEX person_names_current_idx ON person_names(person_id, locale, valid_from DESC) WHERE valid_to IS NULL;

ALTER TABLE ingestion_runs DROP CONSTRAINT ingestion_runs_job_type_check;
ALTER TABLE ingestion_runs ADD CONSTRAINT ingestion_runs_job_type_check
    CHECK (job_type IN ('DISCOVER','SEARCH','GENRES','RETRY_FAILURES','ENRICH','INDEX','DATASET_IMPORT'));
ALTER TABLE ingestion_runs DROP CONSTRAINT ingestion_runs_index_source_check;
ALTER TABLE ingestion_runs ADD CONSTRAINT ingestion_runs_index_source_check
    CHECK ((job_type IN ('ENRICH','INDEX') AND catalog_source_id IS NULL)
        OR (job_type NOT IN ('ENRICH','INDEX') AND catalog_source_id IS NOT NULL));

-- Permission/source-policy epochs must change on every update so revoked vectors
-- cannot become eligible again after a later grant without re-indexing.
ALTER TABLE semantic_document_sources ADD COLUMN source_policy_updated_at timestamptz;
CREATE FUNCTION cinesense_touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END $$;
CREATE TRIGGER catalog_sources_touch_updated_at
    BEFORE UPDATE ON catalog_sources FOR EACH ROW EXECUTE FUNCTION cinesense_touch_updated_at();
CREATE TRIGGER source_usage_permissions_touch_updated_at
    BEFORE UPDATE ON source_usage_permissions FOR EACH ROW EXECUTE FUNCTION cinesense_touch_updated_at();
