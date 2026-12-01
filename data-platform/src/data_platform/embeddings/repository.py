from __future__ import annotations

import json
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from data_platform.embeddings.config import EmbeddingSettings, configuration_hash
from data_platform.embeddings.documents import SemanticDocument


class EmbeddingRepository:
    def __init__(self, connection: Connection[Any]):
        self.connection = connection

    def create_space(self, settings: EmbeddingSettings, revision: str) -> dict[str, Any]:
        config = settings.persistent_configuration()
        digest = configuration_hash(config)
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""INSERT INTO embedding_spaces(provider,model_name,immutable_revision,dimensions,
                instruction_version,template_version,similarity_metric,lifecycle_state,configuration,configuration_sha256)
                VALUES (%s,%s,%s,%s,%s,%s,%s,'PLANNED',%s,%s)
                ON CONFLICT(provider,model_name,immutable_revision,dimensions,instruction_version,template_version,configuration_sha256)
                DO UPDATE SET configuration=excluded.configuration
                RETURNING id::text,provider,model_name,immutable_revision,dimensions,instruction_version,
                    template_version,similarity_metric,lifecycle_state,configuration,configuration_sha256""",
                (settings.provider.upper(), settings.model_id, revision, settings.dimensions,
                 settings.query_instruction_version, settings.template_version, settings.similarity_metric,
                 json.dumps(config), digest))
            return cur.fetchone()

    def get_space(self, space_id: str, *, active: bool = True) -> dict[str, Any]:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT id::text,provider,model_name,immutable_revision,dimensions,instruction_version,
                template_version,similarity_metric,lifecycle_state,configuration,configuration_sha256
                FROM embedding_spaces WHERE id=%s""", (space_id,))
            row = cur.fetchone()
        if row is None:
            raise ValueError("embedding space was not found")
        if active and row["lifecycle_state"] != "ACTIVE":
            raise ValueError("embedding space must be ACTIVE before indexing or retrieval")
        return row

    def list_spaces(self) -> list[dict[str, Any]]:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT id::text,provider,model_name,immutable_revision,dimensions,instruction_version,
                template_version,similarity_metric,lifecycle_state,created_at
                FROM embedding_spaces ORDER BY created_at DESC,id""")
            return list(cur.fetchall())

    def activate_space(self, space_id: str) -> None:
        with self.connection.cursor() as cur:
            cur.execute("UPDATE embedding_spaces SET lifecycle_state='ACTIVE' WHERE id=%s AND lifecycle_state<>'RETIRED'", (space_id,))
            if cur.rowcount != 1:
                raise ValueError("embedding space was not found or has been retired")

    def persist_document(self, document: SemanticDocument) -> tuple[str, bool]:
        if not document.sources or not document.evidence_ids or not document.assertions:
            raise ValueError("A semantic document must retain assertion, source and evidence provenance.")
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""INSERT INTO movie_semantic_documents(movie_id,template_version,document_locale,source_policy,
                document_text,content_sha256,document_fingerprint)
                VALUES (%s,%s,%s,'PERMITTED',%s,%s,%s)
                ON CONFLICT(movie_id,template_version,document_locale,document_fingerprint) DO NOTHING
                RETURNING id::text""",
                (document.movie_id, document.template_version, document.locale, document.document_text,
                 bytes.fromhex(document.content_sha256), document.document_fingerprint))
            inserted = cur.fetchone()
            if inserted is None:
                cur.execute("""SELECT id::text FROM movie_semantic_documents
                    WHERE movie_id=%s AND template_version=%s AND document_locale=%s AND document_fingerprint=%s""",
                    (document.movie_id, document.template_version, document.locale, document.document_fingerprint))
                return cur.fetchone()["id"], False
            document_id = inserted["id"]

            for trace in document.sources:
                cur.execute("""SELECT 1 FROM source_records sr JOIN catalog_sources cs ON cs.id=sr.catalog_source_id
                    JOIN source_usage_permissions sup ON sup.id=%s AND sup.catalog_source_id=cs.id
                    WHERE sr.id=%s AND sr.catalog_source_id=%s AND cs.content_policy='PERMITTED'
                      AND sup.purpose='AI_EMBEDDING' AND sup.policy='PERMITTED'
                      AND cs.updated_at=%s::timestamptz
                      AND sup.updated_at=%s::timestamptz
                      AND sr.payload_sha256 IS NOT DISTINCT FROM %s""",
                    (trace.permission_id, trace.source_record_id, trace.catalog_source_id,
                     trace.source_policy_updated_at, trace.permission_updated_at,
                     bytes.fromhex(trace.payload_sha256) if trace.payload_sha256 else None))
                if cur.fetchone() is None:
                    raise PermissionError("A contributing source changed or is no longer approved for AI_EMBEDDING.")
                if not trace.permission_snapshots:
                    raise PermissionError("A source trace is missing assertion-type permission snapshots.")
                for assertion_type, snapshot in trace.permission_snapshots.items():
                    cur.execute("""SELECT 1 FROM cinesense_effective_usage_permission(%s,'AI_EMBEDDING',%s,%s,%s) ep
                        WHERE ep.id=%s AND ep.policy='PERMITTED' AND ep.updated_at=%s::timestamptz""",
                        (trace.catalog_source_id, trace.source_record_id, document.movie_id, assertion_type,
                         snapshot["id"], snapshot["updated_at"]))
                    if cur.fetchone() is None:
                        raise PermissionError("A contributing source permission changed or is no longer permitted.")
                for assertion_type, snapshot in trace.enrichment_permission_snapshots.items():
                    cur.execute("""SELECT 1 FROM cinesense_effective_usage_permission(%s,'AI_ENRICHMENT',%s,%s,%s) ep
                        WHERE ep.id=%s AND ep.policy='PERMITTED' AND ep.updated_at=%s::timestamptz""",
                        (trace.catalog_source_id, trace.source_record_id, document.movie_id, assertion_type,
                         snapshot["id"], snapshot["updated_at"]))
                    if cur.fetchone() is None:
                        raise PermissionError("An approved annotation source is no longer permitted for AI_ENRICHMENT.")
                cur.execute("""INSERT INTO semantic_document_sources(semantic_document_id,source_record_id,catalog_source_id,
                    source_usage_permission_id,source_policy_snapshot,usage_policy_snapshot,permission_updated_at,source_payload_sha256,
                    enrichment_permission_id,enrichment_permission_updated_at,source_policy_updated_at,permission_snapshots,enrichment_permission_snapshots)
                    VALUES (%s,%s,%s,%s,'PERMITTED','PERMITTED',%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb)""",
                    (document_id, trace.source_record_id, trace.catalog_source_id, trace.permission_id,
                     trace.permission_updated_at, bytes.fromhex(trace.payload_sha256) if trace.payload_sha256 else None,
                     trace.enrichment_permission_id, trace.enrichment_permission_updated_at,
                     trace.source_policy_updated_at, json.dumps(trace.permission_snapshots),
                     json.dumps(trace.enrichment_permission_snapshots)))
            for assertion in document.assertions:
                cur.execute("""SELECT 1 FROM assertion_provenance ap
                    WHERE ap.id=%s AND ap.origin=%s AND ap.review_state=%s
                      AND cinesense_assertion_snapshot_current(%s,%s,%s,%s,%s,%s,%s,%s)
                    FOR SHARE OF ap""",
                    (assertion["provenance_id"], assertion["origin"], assertion["review_state"],
                     document.movie_id, assertion["assertion_type"], assertion["assertion_id"],
                     assertion["provenance_id"], assertion["evidence_record_id"], assertion["source_record_id"],
                     assertion["origin"], assertion["review_state"]))
                if cur.fetchone() is None:
                    raise PermissionError("A contributing assertion changed or is no longer eligible.")
                cur.execute("""INSERT INTO semantic_document_assertions(semantic_document_id,assertion_type,assertion_id,
                    provenance_id,evidence_record_id,source_record_id,origin_snapshot,review_state_snapshot)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (document_id, assertion["assertion_type"], assertion["assertion_id"], assertion["provenance_id"],
                     assertion["evidence_record_id"], assertion["source_record_id"], assertion["origin"], assertion["review_state"]))
            for evidence_id in document.evidence_ids:
                cur.execute("INSERT INTO movie_semantic_document_evidence(semantic_document_id,evidence_record_id) VALUES (%s,%s)",
                            (document_id, evidence_id))
        return document_id, True

    def cleanup_ineligible_documents(self) -> int:
        """Remove vectors and stored text for documents whose source permission or source revision changed."""
        rows = self.connection.execute("""SELECT DISTINCT sd.id FROM movie_semantic_documents sd
            WHERE sd.source_policy='PERMITTED' AND (
              NOT EXISTS (SELECT 1 FROM semantic_document_sources sds WHERE sds.semantic_document_id=sd.id)
              OR NOT EXISTS (SELECT 1 FROM semantic_document_assertions da WHERE da.semantic_document_id=sd.id)
              OR EXISTS (SELECT 1 FROM semantic_document_assertions da WHERE da.semantic_document_id=sd.id
                AND NOT cinesense_assertion_snapshot_current(sd.movie_id,da.assertion_type,da.assertion_id,da.provenance_id,
                    da.evidence_record_id,da.source_record_id,da.origin_snapshot,da.review_state_snapshot))
              OR EXISTS (SELECT 1 FROM semantic_document_sources sds
                JOIN source_records sr ON sr.id=sds.source_record_id AND sr.catalog_source_id=sds.catalog_source_id
                JOIN catalog_sources cs ON cs.id=sds.catalog_source_id
                LEFT JOIN source_usage_permissions sup ON sup.id=sds.source_usage_permission_id AND sup.catalog_source_id=sds.catalog_source_id
                WHERE sds.semantic_document_id=sd.id AND (
                  cs.content_policy<>'PERMITTED' OR sup.id IS NULL OR sup.purpose<>'AI_EMBEDDING' OR sup.policy<>'PERMITTED'
                  OR sup.updated_at<>sds.permission_updated_at
                  OR sds.source_policy_updated_at IS NULL OR cs.updated_at<>sds.source_policy_updated_at
                  OR (sds.enrichment_permission_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM source_usage_permissions ep
                      WHERE ep.id=sds.enrichment_permission_id AND ep.catalog_source_id=sds.catalog_source_id
                        AND ep.purpose='AI_ENRICHMENT' AND ep.policy='PERMITTED'
                        AND ep.updated_at=sds.enrichment_permission_updated_at))
                  OR sds.permission_snapshots='{}'::jsonb OR sds.enrichment_permission_snapshots IS NULL
                  OR EXISTS (SELECT 1 FROM jsonb_each(sds.permission_snapshots) ps
                    LEFT JOIN LATERAL cinesense_effective_usage_permission(sds.catalog_source_id,'AI_EMBEDDING',sds.source_record_id,sd.movie_id,ps.key) ep ON true
                    WHERE ep.id IS NULL OR ep.policy<>'PERMITTED' OR ep.id::text<>ps.value->>'id' OR ep.updated_at::text<>ps.value->>'updated_at')
                  OR EXISTS (SELECT 1 FROM jsonb_each(sds.enrichment_permission_snapshots) ps
                    LEFT JOIN LATERAL cinesense_effective_usage_permission(sds.catalog_source_id,'AI_ENRICHMENT',sds.source_record_id,sd.movie_id,ps.key) ep ON true
                    WHERE ep.id IS NULL OR ep.policy<>'PERMITTED' OR ep.id::text<>ps.value->>'id' OR ep.updated_at::text<>ps.value->>'updated_at')
                  OR sr.payload_sha256 IS DISTINCT FROM sds.source_payload_sha256)))""").fetchall()
        document_ids = [row[0] for row in rows]
        if not document_ids:
            return 0
        with self.connection.transaction():
            self.connection.execute("DELETE FROM movie_embeddings WHERE semantic_document_id=ANY(%s::uuid[])", (document_ids,))
            self.connection.execute("""UPDATE movie_semantic_documents SET document_text=NULL,source_policy='UNKNOWN',
                stale=true,stale_marked_at=now(),stale_reason='source_permission_or_revision_changed'
                WHERE id=ANY(%s::uuid[])""", (document_ids,))
        return len(document_ids)

    def find_document(self, fingerprint: str) -> dict[str, Any] | None:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT id::text,movie_id::text,document_locale,document_text,encode(content_sha256,'hex') AS content_sha256
                FROM movie_semantic_documents WHERE document_fingerprint=%s AND source_policy='PERMITTED' AND NOT stale""", (fingerprint,))
            return cur.fetchone()
