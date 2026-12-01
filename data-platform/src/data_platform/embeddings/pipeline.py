from __future__ import annotations

import json
import logging
import time
from typing import Any

from psycopg import Connection

from data_platform.embeddings.config import EmbeddingSettings
from data_platform.embeddings.documents import SemanticDocumentRepository
from data_platform.embeddings.providers import EmbeddingProvider, validate_vector
from data_platform.embeddings.repository import EmbeddingRepository

logger = logging.getLogger("cinesense.embedding_index")


class EmbeddingIndexPipeline:
    def __init__(self, connection: Connection[Any], provider: EmbeddingProvider | None = None):
        self.connection = connection
        self.provider = provider
        self.repo = EmbeddingRepository(connection)
        self.documents = SemanticDocumentRepository(connection)

    def run(self, space_id: str, *, limit: int, execute: bool, retry_failures: bool = False,
            offset: int = 0) -> dict[str, Any]:
        if not 1 <= limit <= 250:
            raise ValueError("--limit must be between 1 and 250.")
        if offset < 0:
            raise ValueError("--offset must be non-negative.")
        space = self.repo.get_space(space_id, active=True)
        config = EmbeddingSettings.from_space(space)
        keys = self.documents.eligible_keys(limit, locale=config.document_locale, offset=offset)
        permission_skips = self.documents.permission_skips(limit, locale=config.document_locale, offset=offset)
        previews = []
        changed = 0
        for movie_id, locale in keys:
            document = self.documents.build_one(movie_id, locale, space["template_version"])
            if document is None:
                continue
            prior = self.repo.find_document(document.document_fingerprint)
            is_embedded = bool(prior and self.connection.execute(
                "SELECT 1 FROM movie_embeddings WHERE semantic_document_id=%s AND embedding_space_id=%s",
                (prior["id"], space_id),
            ).fetchone())
            if not is_embedded:
                changed += 1
            previews.append({"movie_id": movie_id, "locale": locale,
                             "status": "unchanged" if is_embedded else "would_index"})
        if not execute:
            return {"operation": "index", "mode": "dry-run", "embedding_space_id": space_id,
                    "eligible_documents": len(previews), "would_generate": changed,
                    "documents_skipped_permission": permission_skips,
                    "documents_unchanged": len(previews) - changed,
                    "documents": previews, "writes": 0, "model_loaded": False,
                    "message": "Dry-run builds permitted document plans in memory; no documents, vectors, checkpoints or run rows were written."}
        if self.provider is None:
            raise RuntimeError("An embedding provider is required for --execute.")

        revoked = self.repo.cleanup_ineligible_documents()
        run_id, resumed = self._start_or_resume_run(space_id, limit, retry_failures, offset)
        document_ids: list[str] = []
        document_failures = 0
        generated = 0
        for movie_id, locale in keys:
            try:
                document = self.documents.build_one(movie_id, locale, space["template_version"])
                if document is None:
                    continue
                with self.connection.transaction():
                    doc_id, created = self.repo.persist_document(document)
                    self.connection.execute("""UPDATE embedding_document_failures
                        SET status='RESOLVED',updated_at=now()
                        WHERE embedding_space_id=%s AND movie_id=%s AND status='OPEN'""",
                        (space_id, movie_id))
                document_ids.append(doc_id)
                generated += int(created)
            except PermissionError:
                document_failures += 1
                with self.connection.transaction():
                    self._record_document_failure(run_id, space_id, movie_id, "PERMISSION", "PermissionError")
            except Exception as exc:
                logger.warning(json.dumps({"event": "semantic_document_build_failed", "run_id": run_id,
                                           "space_id": space_id, "movie_id": movie_id,
                                           "failure_category": "PERSISTENCE", "error_type": type(exc).__name__}, sort_keys=True))
                document_failures += 1
                with self.connection.transaction():
                    self._record_document_failure(run_id, space_id, movie_id, "PERSISTENCE", type(exc).__name__)

        embedded = failed = skipped = 0
        pending = (self._failed_documents(space_id, limit) if retry_failures
                   else self._pending_documents(space_id, limit, preferred=document_ids, include_failed=False))
        for batch_start in range(0, len(pending), config.batch_size):
            batch = pending[batch_start:batch_start + config.batch_size]
            start = time.perf_counter()
            failure_category = "MODEL"
            try:
                texts = [row["document_text"] for row in batch]
                vectors = self.provider.embed_documents(texts)
                failure_category = "INVALID_VECTOR"
                if len(vectors) != len(batch):
                    raise ValueError("embedding provider returned a different number of vectors than inputs")
                for vector in vectors:
                    validate_vector(vector, int(space["dimensions"]), require_unit_norm=config.normalize)
                failure_category = "PERSISTENCE"
                with self.connection.transaction():
                    for row, vector in zip(batch, vectors):
                        if not self._document_is_current(row["id"]):
                            self._invalidate_document(row["id"])
                            self.connection.execute("UPDATE embedding_index_failures SET status='RESOLVED',updated_at=now() WHERE embedding_space_id=%s AND semantic_document_id=%s", (space_id, row["id"]))
                            skipped += 1
                            continue
                        serialized = "[" + ",".join(format(float(value), ".9g") for value in vector) + "]"
                        inserted = self.connection.execute("""INSERT INTO movie_embeddings(semantic_document_id,embedding_space_id,embedding_dimension,embedding)
                            VALUES (%s,%s,%s,%s::vector) ON CONFLICT(semantic_document_id,embedding_space_id) DO NOTHING""",
                            (row["id"], space_id, space["dimensions"], serialized)).rowcount
                        self.connection.execute("UPDATE embedding_index_failures SET status='RESOLVED',updated_at=now() WHERE embedding_space_id=%s AND semantic_document_id=%s",
                                                (space_id, row["id"]))
                        embedded += inserted
                    last_id = batch[-1]["id"]
                    self._advance_checkpoint(space_id, run_id, last_id)
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
                logger.info(json.dumps({"event": "embedding_batch_completed", "run_id": run_id,
                                        "space_id": space_id, "documents": len(batch), "duration_ms": elapsed_ms,
                                        "documents_per_second": round(len(batch) * 1000 / elapsed_ms, 3) if elapsed_ms else None},
                                       sort_keys=True))
            except Exception as exc:
                with self.connection.transaction():
                    for row in batch:
                        self._record_failure(run_id, space_id, row["id"], failure_category, type(exc).__name__)
                    self._advance_checkpoint(space_id, run_id, batch[-1]["id"])
                failed += len(batch)

        run_status = "PARTIAL" if (failed + document_failures) else "COMPLETED"
        with self.connection.transaction():
            self.connection.execute("""UPDATE ingestion_runs SET status=%s,finished_at=now(),records_discovered=%s,
                records_inserted=%s,records_skipped=%s,records_failed=%s WHERE id=%s AND status='RUNNING'""",
                (run_status, len(keys), embedded, skipped, failed + document_failures, run_id))
            for key, value in (("documents_eligible", len(previews)), ("vectors_inserted", embedded),
                               ("documents_generated", generated), ("documents_unchanged", len(previews) - changed),
                               ("documents_permission_rejected", permission_skips), ("documents_revoked", revoked),
                               ("documents_skipped_changed_during_index", skipped),
                               ("embedding_failures", failed + document_failures)):
                self.connection.execute("""INSERT INTO ingestion_quality_metrics(run_id,metric_key,metric_value)
                    VALUES (%s,%s,%s) ON CONFLICT(run_id,metric_key) DO UPDATE SET
                    metric_value=excluded.metric_value,updated_at=now()""", (run_id, key, max(0, value)))
        return {"operation": "index", "mode": "execute", "run_id": run_id, "embedding_space_id": space_id,
                "resumed": resumed, "eligible_documents": len(keys), "vectors_inserted": embedded,
                "skipped_permission": permission_skips + revoked, "skipped_changed_during_index": skipped,
                "documents_generated": generated, "documents_unchanged": len(previews) - changed,
                "failed": failed + document_failures,
                "status": run_status}

    def _start_or_resume_run(self, space_id: str, limit: int, retry_failures: bool,
                             offset: int = 0) -> tuple[str, bool]:
        with self.connection.transaction():
            with self.connection.cursor() as cur:
                cur.execute("""SELECT c.run_id::text,r.status FROM embedding_index_checkpoints c
                    JOIN ingestion_runs r ON r.id=c.run_id WHERE c.embedding_space_id=%s FOR UPDATE""", (space_id,))
                checkpoint = cur.fetchone()
                if checkpoint and checkpoint[1] == "RUNNING":
                    cur.execute("UPDATE ingestion_runs SET requested_scope=%s WHERE id=%s", (json.dumps({"space_id": space_id, "limit": limit, "offset": offset, "retry_failures": retry_failures}), checkpoint[0]))
                    # The checkpoint is a progress marker. Recovery rebuilds the
                    # bounded eligible set and safely rescans it idempotently.
                    return checkpoint[0], True
                cur.execute("INSERT INTO ingestion_runs(catalog_source_id,job_type,status,requested_scope) VALUES (NULL,'INDEX','RUNNING',%s) RETURNING id::text",
                            (json.dumps({"space_id": space_id, "limit": limit, "offset": offset, "retry_failures": retry_failures}),))
                run_id = cur.fetchone()[0]
                cur.execute("""INSERT INTO embedding_index_checkpoints(embedding_space_id,run_id,last_document_id)
                    VALUES (%s,%s,NULL) ON CONFLICT(embedding_space_id) DO UPDATE SET run_id=excluded.run_id,last_document_id=NULL,updated_at=now()""",
                    (space_id, run_id))
                return run_id, False

    def _pending_documents(self, space_id: str, limit: int, *, preferred: list[str] | None = None,
                           include_failed: bool = False) -> list[dict[str, Any]]:
        if preferred is not None:
            if not preferred:
                return []
            failure_clause = "" if include_failed else "AND NOT EXISTS (SELECT 1 FROM embedding_index_failures f WHERE f.embedding_space_id=%s AND f.semantic_document_id=sd.id AND f.status='OPEN')"
            params = (preferred, space_id, *(() if include_failed else (space_id,)), limit)
            rows = self.connection.execute("""SELECT sd.id::text,sd.document_text FROM movie_semantic_documents sd
                WHERE sd.id=ANY(%s::uuid[]) AND sd.source_policy='PERMITTED' AND NOT sd.stale
                  AND NOT EXISTS (SELECT 1 FROM movie_embeddings me WHERE me.semantic_document_id=sd.id AND me.embedding_space_id=%s)
                  {failure_clause}
                ORDER BY sd.id LIMIT %s""".format(failure_clause=failure_clause), params).fetchall()
            return [{"id": row[0], "document_text": row[1]} for row in rows]
        return []

    def _failed_documents(self, space_id: str, limit: int) -> list[dict[str, Any]]:
        rows = self.connection.execute("""SELECT sd.id::text,sd.document_text FROM embedding_index_failures f
            JOIN movie_semantic_documents sd ON sd.id=f.semantic_document_id
            WHERE f.embedding_space_id=%s AND f.status='OPEN' AND sd.source_policy='PERMITTED' AND NOT sd.stale
            ORDER BY f.created_at LIMIT %s""", (space_id, limit)).fetchall()
        return [{"id": row[0], "document_text": row[1]} for row in rows]

    def _document_is_current(self, document_id: str) -> bool:
        # Hold policy rows through the vector/checkpoint transaction. A revocation
        # needs a conflicting lock, so it linearizes before validation or after commit.
        # Stable policy-row ordering avoids introducing cross-source lock inversions.
        self.connection.execute("""SELECT cs.id,sup.id FROM semantic_document_sources sds
            JOIN catalog_sources cs ON cs.id=sds.catalog_source_id
            JOIN jsonb_each(sds.permission_snapshots) ps ON true
            JOIN source_usage_permissions sup ON sup.id=(ps.value->>'id')::uuid AND sup.catalog_source_id=sds.catalog_source_id
            WHERE sds.semantic_document_id=%s ORDER BY cs.id,sup.id FOR SHARE OF cs,sup""", (document_id,)).fetchall()
        self.connection.execute("""SELECT ep.id FROM semantic_document_sources sds
            JOIN jsonb_each(sds.enrichment_permission_snapshots) ps ON true
            JOIN source_usage_permissions ep ON ep.id=(ps.value->>'id')::uuid
                AND ep.catalog_source_id=sds.catalog_source_id
            WHERE sds.semantic_document_id=%s ORDER BY ep.id FOR SHARE OF ep""", (document_id,)).fetchall()
        self.connection.execute("""SELECT ap.id FROM semantic_document_assertions da
            JOIN assertion_provenance ap ON ap.id=da.provenance_id
            WHERE da.semantic_document_id=%s ORDER BY ap.id FOR SHARE OF ap""", (document_id,)).fetchall()
        count = self.connection.execute("""SELECT count(*) FROM semantic_document_sources sds
            JOIN source_records sr ON sr.id=sds.source_record_id AND sr.catalog_source_id=sds.catalog_source_id
            JOIN catalog_sources cs ON cs.id=sds.catalog_source_id
            JOIN source_usage_permissions sup ON sup.id=sds.source_usage_permission_id AND sup.catalog_source_id=sds.catalog_source_id
            WHERE sds.semantic_document_id=%s AND cs.content_policy='PERMITTED'
              AND sup.purpose='AI_EMBEDDING' AND sup.policy='PERMITTED'
              AND cs.updated_at=sds.source_policy_updated_at
              AND sup.updated_at=sds.permission_updated_at AND sr.payload_sha256 IS NOT DISTINCT FROM sds.source_payload_sha256
              AND sds.permission_snapshots<>'{}'::jsonb
              AND NOT EXISTS (SELECT 1 FROM jsonb_each(sds.permission_snapshots) ps
                LEFT JOIN LATERAL cinesense_effective_usage_permission(sds.catalog_source_id,'AI_EMBEDDING',sds.source_record_id,
                    (SELECT movie_id FROM movie_semantic_documents WHERE id=sds.semantic_document_id),ps.key) ep ON true
                WHERE ep.id IS NULL OR ep.policy<>'PERMITTED' OR ep.id::text<>ps.value->>'id' OR ep.updated_at::text<>ps.value->>'updated_at')
              AND NOT EXISTS (SELECT 1 FROM jsonb_each(sds.enrichment_permission_snapshots) ps
                LEFT JOIN LATERAL cinesense_effective_usage_permission(sds.catalog_source_id,'AI_ENRICHMENT',sds.source_record_id,
                    (SELECT movie_id FROM movie_semantic_documents WHERE id=sds.semantic_document_id),ps.key) ep ON true
                WHERE ep.id IS NULL OR ep.policy<>'PERMITTED' OR ep.id::text<>ps.value->>'id' OR ep.updated_at::text<>ps.value->>'updated_at')""", (document_id,)).fetchone()[0]
        count += self.connection.execute("""SELECT count(*) FROM semantic_document_sources sds WHERE sds.semantic_document_id=%s
            AND sds.enrichment_permission_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM source_usage_permissions ep
              WHERE ep.id=sds.enrichment_permission_id AND ep.catalog_source_id=sds.catalog_source_id
                AND ep.purpose='AI_ENRICHMENT' AND ep.policy='PERMITTED'
                AND ep.updated_at=sds.enrichment_permission_updated_at)""", (document_id,)).fetchone()[0]
        expected = self.connection.execute("SELECT count(*) FROM semantic_document_sources WHERE semantic_document_id=%s", (document_id,)).fetchone()[0]
        assertion_counts = self.connection.execute("""SELECT count(*) AS expected,
            count(*) FILTER (WHERE cinesense_assertion_snapshot_current(sd.movie_id,da.assertion_type,da.assertion_id,
                da.provenance_id,da.evidence_record_id,da.source_record_id,da.origin_snapshot,da.review_state_snapshot)) AS current
            FROM semantic_document_assertions da JOIN movie_semantic_documents sd ON sd.id=da.semantic_document_id
            WHERE da.semantic_document_id=%s""", (document_id,)).fetchone()
        return expected > 0 and count == expected and assertion_counts[0] > 0 and assertion_counts[0] == assertion_counts[1]

    def _invalidate_document(self, document_id: str) -> None:
        self.connection.execute("DELETE FROM movie_embeddings WHERE semantic_document_id=%s", (document_id,))
        self.connection.execute("""UPDATE movie_semantic_documents SET document_text=NULL,source_policy='UNKNOWN',stale=true,
            stale_marked_at=now(),stale_reason='source_permission_or_revision_changed' WHERE id=%s""", (document_id,))

    def _advance_checkpoint(self, space_id: str, run_id: str, document_id: str) -> None:
        self.connection.execute("""UPDATE embedding_index_checkpoints SET run_id=%s,last_document_id=%s,updated_at=now()
            WHERE embedding_space_id=%s""", (run_id, document_id, space_id))

    def _record_failure(self, run_id: str, space_id: str, document_id: str, category: str, summary: str) -> None:
        self.connection.execute("""INSERT INTO embedding_index_failures(run_id,embedding_space_id,semantic_document_id,failure_category,error_summary)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT(embedding_space_id,semantic_document_id) DO UPDATE SET
              run_id=excluded.run_id,failure_category=excluded.failure_category,error_summary=excluded.error_summary,
              attempt_count=embedding_index_failures.attempt_count+1,status='OPEN',updated_at=now()""",
            (run_id, space_id, document_id, category, summary[:300]))

    def _record_document_failure(self, run_id: str, space_id: str, movie_id: str, category: str, summary: str) -> None:
        self.connection.execute("""INSERT INTO embedding_document_failures(run_id,embedding_space_id,movie_id,failure_category,error_summary)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT(embedding_space_id,movie_id) DO UPDATE SET
              run_id=excluded.run_id,failure_category=excluded.failure_category,error_summary=excluded.error_summary,
              attempt_count=embedding_document_failures.attempt_count+1,status='OPEN',updated_at=now()""",
            (run_id, space_id, movie_id, category, summary[:300]))
