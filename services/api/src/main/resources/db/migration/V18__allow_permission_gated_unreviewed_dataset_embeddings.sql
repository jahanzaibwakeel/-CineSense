-- Imported source claims may be embedded without individual factual review only
-- after an explicit AI_EMBEDDING permission exists. Their review state is kept as
-- provenance and remains independently enforced for AI enrichment.
ALTER FUNCTION cinesense_assertion_snapshot_current(
    uuid,text,uuid,uuid,uuid,uuid,text,text
) RENAME TO cinesense_assertion_snapshot_current_v17;

CREATE FUNCTION cinesense_dataset_assertion_snapshot_current(
    p_movie_id uuid,p_assertion_type text,p_assertion_id uuid,p_provenance_id uuid,
    p_evidence_record_id uuid,p_source_record_id uuid,p_review_state text
) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
      SELECT 1 FROM assertion_provenance ap
      WHERE ap.id=p_provenance_id AND ap.origin='DATASET'
        AND ap.review_state=p_review_state AND p_review_state IN ('UNREVIEWED','ACCEPTED')
        AND ap.evidence_record_id=p_evidence_record_id
        AND CASE p_assertion_type
          WHEN 'MOVIE_TITLE' THEN EXISTS (
            SELECT 1 FROM movie_titles a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id
              AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'MOVIE_TEXT' THEN EXISTS (
            SELECT 1 FROM movie_text_assertions a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id
              AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'MOVIE_FACT' THEN EXISTS (
            SELECT 1 FROM movie_fact_assertions a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id
              AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'MOVIE_TAXONOMY' THEN EXISTS (
            SELECT 1 FROM movie_taxonomy_assertions a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id
              AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'MOVIE_CONTENT_ATTRIBUTE' THEN EXISTS (
            SELECT 1 FROM content_attribute_assertions a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id
              AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'MOVIE_CREDIT' THEN EXISTS (
            SELECT 1 FROM movie_credits a JOIN movie_source_links l ON l.movie_id=a.movie_id
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=l.source_record_id
            WHERE a.id=p_assertion_id AND a.movie_id=p_movie_id AND a.provenance_id=ap.id
              AND e.id=p_evidence_record_id AND e.source_record_id=p_source_record_id
              AND a.valid_to IS NULL AND a.valid_from<=now())
          WHEN 'PERSON_NAME' THEN EXISTS (
            SELECT 1 FROM person_names a JOIN person_source_links psl ON psl.person_id=a.person_id
            JOIN movie_credits mc ON mc.person_id=a.person_id AND mc.movie_id=p_movie_id
              AND mc.valid_to IS NULL AND mc.valid_from<=now()
            JOIN evidence_records e ON e.id=ap.evidence_record_id AND e.source_record_id=psl.source_record_id
            WHERE a.id=p_assertion_id AND a.provenance_id=ap.id AND e.id=p_evidence_record_id
              AND e.source_record_id=p_source_record_id AND a.valid_to IS NULL AND a.valid_from<=now())
          ELSE false
        END
    )
$$;

CREATE FUNCTION cinesense_assertion_snapshot_current(
    p_movie_id uuid,p_assertion_type text,p_assertion_id uuid,p_provenance_id uuid,
    p_evidence_record_id uuid,p_source_record_id uuid,p_origin text,p_review_state text
) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT CASE
      WHEN p_origin='DATASET' AND p_review_state='UNREVIEWED'
        THEN cinesense_dataset_assertion_snapshot_current(p_movie_id,p_assertion_type,p_assertion_id,
             p_provenance_id,p_evidence_record_id,p_source_record_id,p_review_state)
      ELSE cinesense_assertion_snapshot_current_v17(p_movie_id,p_assertion_type,p_assertion_id,
             p_provenance_id,p_evidence_record_id,p_source_record_id,p_origin,p_review_state)
    END
$$;
