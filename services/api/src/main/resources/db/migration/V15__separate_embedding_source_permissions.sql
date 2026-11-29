-- Embedding permission is independent from permission to use a source for AI enrichment.
ALTER TABLE source_usage_permissions DROP CONSTRAINT source_usage_permissions_purpose_check;
ALTER TABLE source_usage_permissions ADD CONSTRAINT source_usage_permissions_purpose_check
    CHECK (purpose IN ('AI_ENRICHMENT','AI_EMBEDDING'));

-- Approved AI annotations retain the separate permission decision under which they were produced.
ALTER TABLE semantic_document_sources
    ADD COLUMN enrichment_permission_id uuid,
    ADD COLUMN enrichment_permission_updated_at timestamptz,
    ADD CONSTRAINT semantic_document_sources_enrichment_permission_fk
        FOREIGN KEY (enrichment_permission_id,catalog_source_id)
        REFERENCES source_usage_permissions(id,catalog_source_id),
    ADD CONSTRAINT semantic_document_sources_enrichment_permission_pair_check
        CHECK ((enrichment_permission_id IS NULL)=(enrichment_permission_updated_at IS NULL));
