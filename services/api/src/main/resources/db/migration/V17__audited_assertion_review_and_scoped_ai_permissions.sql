-- Human review and scoped AI-use decisions. Existing source-level decisions are
-- retained as CATALOG_SOURCE rows; this migration creates no new decisions.
ALTER TABLE source_usage_permissions
    DROP CONSTRAINT source_usage_permissions_catalog_source_id_purpose_key;
ALTER TABLE source_usage_permissions
    ADD COLUMN scope_type text NOT NULL DEFAULT 'CATALOG_SOURCE'
        CHECK (scope_type IN ('CATALOG_SOURCE','SOURCE_RECORD','MOVIE','ASSERTION_TYPE')),
    ADD COLUMN source_record_id uuid,
    ADD COLUMN movie_id uuid,
    ADD COLUMN assertion_type text CHECK (assertion_type IS NULL OR assertion_type IN
        ('MOVIE_TEXT','MOVIE_TITLE','MOVIE_TAXONOMY','MOVIE_FACT','MOVIE_CONTENT_ATTRIBUTE','MOVIE_CREDIT','PERSON_NAME'));

ALTER TABLE semantic_document_sources
    ADD COLUMN permission_snapshots jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN enrichment_permission_snapshots jsonb NOT NULL DEFAULT '{}'::jsonb;

-- Existing traces predate scoped decisions and do not identify each claim type.
-- Retain their audit/evidence rows, but fail closed and require controlled reindexing.
UPDATE movie_semantic_documents sd SET document_text=NULL,source_policy='UNKNOWN',stale=true,
    stale_marked_at=clock_timestamp(),stale_reason='permission_scope_snapshot_upgrade'
WHERE sd.source_policy='PERMITTED';
DELETE FROM movie_embeddings me USING movie_semantic_documents sd
WHERE me.semantic_document_id=sd.id AND sd.stale_reason='permission_scope_snapshot_upgrade';

ALTER TABLE enrichment_generations ADD COLUMN permission_snapshots jsonb NOT NULL DEFAULT '{}'::jsonb;

CREATE TABLE semantic_document_assertions (
    semantic_document_id uuid NOT NULL REFERENCES movie_semantic_documents(id) ON DELETE CASCADE,
    assertion_type text NOT NULL CHECK (assertion_type IN
        ('MOVIE_TITLE','MOVIE_TEXT','MOVIE_FACT','MOVIE_TAXONOMY','MOVIE_CONTENT_ATTRIBUTE','MOVIE_CREDIT','PERSON_NAME')),
    assertion_id uuid NOT NULL,
    provenance_id uuid NOT NULL REFERENCES assertion_provenance(id),
    evidence_record_id uuid NOT NULL REFERENCES evidence_records(id),
    source_record_id uuid NOT NULL REFERENCES source_records(id),
    origin_snapshot text NOT NULL CHECK (origin_snapshot IN ('PROVIDER','DATASET','MODEL_INFERENCE','EDITORIAL','USER','INTERNAL')),
    review_state_snapshot text NOT NULL CHECK (review_state_snapshot IN ('UNREVIEWED','ACCEPTED','REJECTED','DISPUTED')),
    PRIMARY KEY (semantic_document_id,assertion_type,assertion_id)
);
CREATE INDEX semantic_document_assertions_provenance_idx
    ON semantic_document_assertions(provenance_id,semantic_document_id);

CREATE FUNCTION cinesense_assertion_snapshot_current(
    p_movie_id uuid,p_assertion_type text,p_assertion_id uuid,p_provenance_id uuid,
    p_evidence_record_id uuid,p_source_record_id uuid,p_origin text,p_review_state text
) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
      SELECT 1 FROM assertion_provenance ap
      WHERE ap.id=p_provenance_id AND ap.origin=p_origin AND ap.review_state=p_review_state
        AND (
          (ap.origin='PROVIDER' AND ap.review_state<>'REJECTED')
          OR (ap.origin='DATASET' AND ap.review_state='ACCEPTED')
          OR (ap.origin='MODEL_INFERENCE' AND ap.review_state='ACCEPTED'
              AND EXISTS (SELECT 1 FROM enrichment_candidates ec WHERE ec.provenance_id=ap.id AND ec.status='APPROVED'))
        )
        AND CASE p_assertion_type
          WHEN 'MOVIE_TITLE' THEN EXISTS (SELECT 1 FROM movie_titles a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'MOVIE_TEXT' THEN EXISTS (SELECT 1 FROM movie_text_assertions a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'MOVIE_FACT' THEN EXISTS (SELECT 1 FROM movie_fact_assertions a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'MOVIE_TAXONOMY' THEN CASE WHEN ap.origin='MODEL_INFERENCE' THEN EXISTS (
            SELECT 1 FROM movie_taxonomy_assertions a JOIN enrichment_candidates ec ON ec.provenance_id=ap.id AND ec.status='APPROVED'
            JOIN enrichment_candidate_evidence ece ON ece.candidate_id=ec.id
            JOIN movie_text_assertions source_text ON source_text.id=ece.movie_text_assertion_id AND source_text.movie_id=p_movie_id
            JOIN assertion_provenance tap ON tap.id=source_text.provenance_id
            JOIN evidence_records e ON e.id=tap.evidence_record_id AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND source_text.valid_to IS NULL AND source_text.valid_from<=now() AND tap.review_state='ACCEPTED'
              AND ec.movie_id=p_movie_id AND ec.status='APPROVED' AND a.valid_to IS NULL AND a.valid_from<=now())
            ELSE EXISTS (SELECT 1 FROM movie_taxonomy_assertions a JOIN movie_source_links l ON l.movie_id=a.movie_id
              JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
              WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
                AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id AND a.valid_to IS NULL AND a.valid_from<=now()) END
          WHEN 'MOVIE_CONTENT_ATTRIBUTE' THEN CASE WHEN ap.origin='MODEL_INFERENCE' THEN EXISTS (
            SELECT 1 FROM content_attribute_assertions a JOIN enrichment_candidates ec ON ec.provenance_id=ap.id AND ec.status='APPROVED'
            JOIN enrichment_candidate_evidence ece ON ece.candidate_id=ec.id
            JOIN movie_text_assertions source_text ON source_text.id=ece.movie_text_assertion_id AND source_text.movie_id=p_movie_id
            JOIN assertion_provenance tap ON tap.id=source_text.provenance_id
            JOIN evidence_records e ON e.id=tap.evidence_record_id AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND source_text.valid_to IS NULL AND source_text.valid_from<=now() AND tap.review_state='ACCEPTED'
              AND ec.movie_id=p_movie_id AND ec.status='APPROVED' AND a.valid_to IS NULL AND a.valid_from<=now())
            ELSE EXISTS (SELECT 1 FROM content_attribute_assertions a JOIN movie_source_links l ON l.movie_id=a.movie_id
              JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
              WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
                AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id AND a.valid_to IS NULL AND a.valid_from<=now()) END
          WHEN 'MOVIE_CREDIT' THEN EXISTS (SELECT 1 FROM movie_credits a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'PERSON_NAME' THEN EXISTS (SELECT 1 FROM person_names a JOIN person_source_links psl ON psl.person_id=a.person_id
            JOIN movie_credits mc ON mc.person_id=a.person_id AND mc.movie_id=p_movie_id AND mc.valid_to IS NULL AND mc.valid_from<=now()
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=psl.source_record_id
            WHERE a.id=p_assertion_id AND a.provenance_id=ap.id AND e.id=p_evidence_record_id
              AND e.source_record_id=p_source_record_id AND a.valid_to IS NULL AND a.valid_from<=now())
          ELSE false
        END
    )
$$;

ALTER TABLE source_usage_permissions
    ADD CONSTRAINT source_usage_permissions_scope_shape_check CHECK (
        (scope_type='CATALOG_SOURCE' AND source_record_id IS NULL AND movie_id IS NULL AND assertion_type IS NULL)
        OR (scope_type='SOURCE_RECORD' AND source_record_id IS NOT NULL AND movie_id IS NULL AND assertion_type IS NULL)
        OR (scope_type='MOVIE' AND source_record_id IS NULL AND movie_id IS NOT NULL AND assertion_type IS NULL)
        OR (scope_type='ASSERTION_TYPE' AND source_record_id IS NULL AND movie_id IS NULL AND assertion_type IS NOT NULL AND length(btrim(assertion_type))>0)
    ),
    ADD CONSTRAINT source_usage_permissions_record_source_fk
        FOREIGN KEY (source_record_id,catalog_source_id) REFERENCES source_records(id,catalog_source_id),
    ADD CONSTRAINT source_usage_permissions_movie_fk FOREIGN KEY (movie_id) REFERENCES movies(id) ON DELETE CASCADE;

CREATE UNIQUE INDEX source_usage_permissions_scoped_uq
    ON source_usage_permissions(catalog_source_id,purpose,scope_type,source_record_id,movie_id,assertion_type)
    NULLS NOT DISTINCT;

CREATE TABLE source_usage_permission_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    permission_id uuid NOT NULL,
    catalog_source_id uuid NOT NULL REFERENCES catalog_sources(id),
    purpose text NOT NULL CHECK (purpose IN ('AI_ENRICHMENT','AI_EMBEDDING')),
    scope_type text NOT NULL CHECK (scope_type IN ('CATALOG_SOURCE','SOURCE_RECORD','MOVIE','ASSERTION_TYPE')),
    source_record_id uuid,
    movie_id uuid,
    assertion_type text CHECK (assertion_type IS NULL OR assertion_type IN
        ('MOVIE_TEXT','MOVIE_TITLE','MOVIE_TAXONOMY','MOVIE_FACT','MOVIE_CONTENT_ATTRIBUTE','MOVIE_CREDIT','PERSON_NAME')),
    previous_policy text CHECK (previous_policy IN ('PERMITTED','PROHIBITED','UNKNOWN')),
    new_policy text NOT NULL CHECK (new_policy IN ('PERMITTED','PROHIBITED','UNKNOWN')),
    reviewer text NOT NULL CHECK (length(btrim(reviewer))>0),
    rationale text NOT NULL CHECK (length(btrim(rationale))>0),
    decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (permission_id,catalog_source_id) REFERENCES source_usage_permissions(id,catalog_source_id),
    FOREIGN KEY (source_record_id,catalog_source_id) REFERENCES source_records(id,catalog_source_id),
    FOREIGN KEY (movie_id) REFERENCES movies(id),
    CHECK ((scope_type='CATALOG_SOURCE' AND source_record_id IS NULL AND movie_id IS NULL AND assertion_type IS NULL)
        OR (scope_type='SOURCE_RECORD' AND source_record_id IS NOT NULL AND movie_id IS NULL AND assertion_type IS NULL)
        OR (scope_type='MOVIE' AND source_record_id IS NULL AND movie_id IS NOT NULL AND assertion_type IS NULL)
        OR (scope_type='ASSERTION_TYPE' AND source_record_id IS NULL AND movie_id IS NULL AND assertion_type IS NOT NULL))
);
CREATE INDEX source_usage_permission_events_scope_idx
    ON source_usage_permission_events(catalog_source_id,purpose,decided_at DESC);

-- Current-row writes are the permission command's source of truth; every insert
-- or policy change must carry reviewer and rationale and creates an immutable event.
CREATE FUNCTION cinesense_audit_usage_permission() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='UPDATE' AND (NEW.catalog_source_id,NEW.purpose,NEW.scope_type,NEW.source_record_id,NEW.movie_id,NEW.assertion_type)
       IS DISTINCT FROM (OLD.catalog_source_id,OLD.purpose,OLD.scope_type,OLD.source_record_id,OLD.movie_id,OLD.assertion_type) THEN
        RAISE EXCEPTION 'permission scope is immutable; record a decision at the intended scope';
    END IF;
    IF TG_OP='UPDATE' AND NEW.policy=OLD.policy
       AND NEW.reviewed_by IS NOT DISTINCT FROM OLD.reviewed_by
       AND NEW.rationale IS NOT DISTINCT FROM OLD.rationale
       AND NEW.reviewed_on IS NOT DISTINCT FROM OLD.reviewed_on THEN
        RETURN NEW;
    END IF;
    IF NEW.reviewed_by IS NULL OR length(btrim(NEW.reviewed_by))=0
       OR NEW.rationale IS NULL OR length(btrim(NEW.rationale))=0 THEN
        RAISE EXCEPTION 'permission decisions require reviewer and rationale';
    END IF;
    INSERT INTO source_usage_permission_events(permission_id,catalog_source_id,purpose,scope_type,
        source_record_id,movie_id,assertion_type,previous_policy,new_policy,reviewer,rationale)
    VALUES (NEW.id,NEW.catalog_source_id,NEW.purpose,NEW.scope_type,NEW.source_record_id,
        NEW.movie_id,NEW.assertion_type,CASE WHEN TG_OP='UPDATE' THEN OLD.policy ELSE NULL END,
        NEW.policy,NEW.reviewed_by,NEW.rationale);
    RETURN NEW;
END $$;
CREATE TRIGGER source_usage_permissions_audit
    AFTER INSERT OR UPDATE ON source_usage_permissions
    FOR EACH ROW EXECUTE FUNCTION cinesense_audit_usage_permission();

CREATE FUNCTION cinesense_immutable_audit_row() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit history is append-only';
END $$;

CREATE TABLE assertion_review_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    request_fingerprint char(64) NOT NULL UNIQUE CHECK (request_fingerprint ~ '^[a-f0-9]{64}$'),
    assertion_type text NOT NULL CHECK (assertion_type IN ('MOVIE_TITLE','MOVIE_TEXT','MOVIE_TAXONOMY')),
    assertion_id uuid NOT NULL,
    movie_id uuid NOT NULL REFERENCES movies(id),
    provenance_id uuid NOT NULL REFERENCES assertion_provenance(id),
    evidence_record_id uuid NOT NULL REFERENCES evidence_records(id),
    source_record_id uuid NOT NULL REFERENCES source_records(id),
    decision text NOT NULL CHECK (decision IN ('ACCEPT','REJECT','NEEDS_REVIEW')),
    previous_state text NOT NULL CHECK (previous_state IN ('UNREVIEWED','ACCEPTED','REJECTED','DISPUTED')),
    new_state text NOT NULL CHECK (new_state IN ('UNREVIEWED','ACCEPTED','REJECTED')),
    reviewer text NOT NULL CHECK (length(btrim(reviewer))>0),
    rationale text NOT NULL CHECK (length(btrim(rationale))>0),
    reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX assertion_review_events_target_idx
    ON assertion_review_events(assertion_type,assertion_id,reviewed_at DESC);
CREATE TRIGGER assertion_review_events_immutable
    BEFORE UPDATE OR DELETE ON assertion_review_events FOR EACH ROW EXECUTE FUNCTION cinesense_immutable_audit_row();
CREATE TRIGGER source_usage_permission_events_immutable
    BEFORE UPDATE OR DELETE ON source_usage_permission_events FOR EACH ROW EXECUTE FUNCTION cinesense_immutable_audit_row();

CREATE FUNCTION cinesense_prevent_permission_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'permission decisions cannot be deleted; record a revocation decision instead';
END $$;
CREATE TRIGGER source_usage_permissions_no_delete
    BEFORE DELETE ON source_usage_permissions FOR EACH ROW EXECUTE FUNCTION cinesense_prevent_permission_delete();

-- Scope precedence is deterministic: source record, movie, assertion type, then
-- catalog source. The most-specific row wins; no matching row means no permission.
CREATE FUNCTION cinesense_effective_usage_permission(
    p_catalog_source_id uuid,purpose_name text,p_source_record_id uuid,p_movie_id uuid,p_assertion_type text
) RETURNS TABLE(id uuid,policy text,updated_at timestamptz)
LANGUAGE sql STABLE AS $$
    SELECT sup.id,sup.policy,sup.updated_at
    FROM source_usage_permissions sup
    WHERE sup.catalog_source_id=p_catalog_source_id AND sup.purpose=purpose_name AND (
      (sup.scope_type='SOURCE_RECORD' AND sup.source_record_id=p_source_record_id)
      OR (sup.scope_type='MOVIE' AND sup.movie_id=p_movie_id)
      OR (sup.scope_type='ASSERTION_TYPE' AND sup.assertion_type=p_assertion_type)
      OR sup.scope_type='CATALOG_SOURCE'
    )
    ORDER BY CASE sup.scope_type WHEN 'SOURCE_RECORD' THEN 4 WHEN 'MOVIE' THEN 3 WHEN 'ASSERTION_TYPE' THEN 2 ELSE 1 END DESC
    LIMIT 1
$$;
