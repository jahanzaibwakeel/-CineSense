from __future__ import annotations

import hashlib
import json
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from data_platform.enrichment.contracts import EnrichmentOutput, canonical_json, validate_output
from data_platform.enrichment.providers import ModelProvider, PROMPT_VERSION, SYSTEM_PROMPT

MIN_OVERVIEW_LENGTH = 120


def input_fingerprint(assertions: list[dict[str, Any]], model_id: str, revision: str,
                      configuration: dict[str, Any], prompt_version: str = PROMPT_VERSION) -> str:
    material = {
        "assertions": sorted((str(row["id"]), str(row["content_sha256"]),
                              str(row.get("source_payload_sha256") or ""),
                              str(row.get("permission_id") or ""),
                              str(row.get("permission_updated_at") or "")) for row in assertions),
        "model_id": model_id,
        "revision": revision,
        "prompt_version": prompt_version,
        "configuration": configuration,
    }
    return hashlib.sha256(canonical_json(material).encode()).hexdigest()


class EnrichmentRepository:
    def __init__(self, connection: Connection[Any]):
        self.connection = connection

    def inspect(self, movie_id: str) -> dict[str, Any]:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT m.id::text AS movie_id,
                count(DISTINCT mta.id) FILTER (WHERE mta.text_type='OVERVIEW' AND length(mta.text_value)>=%s AND ap.review_state='ACCEPTED' AND sup.policy='PERMITTED' AND cs.content_policy='PERMITTED' AND er.id IS NOT NULL AND msl.source_record_id IS NOT NULL AND sr.payload_sha256 IS NOT NULL) AS eligible_assertions,
                count(DISTINCT mta.id) FILTER (WHERE mta.text_type='OVERVIEW' AND (sup.policy IS DISTINCT FROM 'PERMITTED' OR cs.content_policy<>'PERMITTED')) AS policy_blocked,
                count(DISTINCT mta.id) FILTER (WHERE mta.text_type='OVERVIEW' AND sup.policy='PERMITTED' AND cs.content_policy='PERMITTED' AND length(mta.text_value)<%s) AS insufficient_text,
                coalesce(jsonb_agg(jsonb_build_object('generation_id',eg.id,'status',eg.status,'fingerprint',eg.fingerprint,'started_at',eg.started_at)
                    ORDER BY eg.started_at DESC) FILTER (WHERE eg.id IS NOT NULL),'[]'::jsonb) AS generations
                FROM movies m LEFT JOIN movie_text_assertions mta ON mta.movie_id=m.id AND mta.valid_to IS NULL
                LEFT JOIN assertion_provenance ap ON ap.id=mta.provenance_id
                LEFT JOIN evidence_records er ON er.id=ap.evidence_record_id
                LEFT JOIN source_records sr ON sr.id=er.source_record_id
                LEFT JOIN movie_source_links msl ON msl.movie_id=m.id AND msl.source_record_id=sr.id
                LEFT JOIN catalog_sources cs ON cs.id=sr.catalog_source_id
                LEFT JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_ENRICHMENT',sr.id,m.id,'MOVIE_TEXT') sup ON true
                LEFT JOIN enrichment_generations eg ON eg.movie_id=m.id
                WHERE m.id=%s GROUP BY m.id""", (MIN_OVERVIEW_LENGTH, MIN_OVERVIEW_LENGTH, movie_id))
            row = cur.fetchone()
            if row is None:
                raise ValueError("movie was not found")
            return row

    def eligible_movies(self, limit: int, movie_id: str | None = None) -> list[dict[str, Any]]:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT m.id::text AS movie_id, array_agg(DISTINCT cs.source_key ORDER BY cs.source_key) AS source_keys
                FROM movies m JOIN movie_text_assertions mta ON mta.movie_id=m.id AND mta.valid_to IS NULL AND mta.text_type='OVERVIEW'
                JOIN assertion_provenance ap ON ap.id=mta.provenance_id AND ap.review_state='ACCEPTED'
                JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
                JOIN movie_source_links msl ON msl.movie_id=m.id AND msl.source_record_id=sr.id
                JOIN catalog_sources cs ON cs.id=sr.catalog_source_id
                JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_ENRICHMENT',sr.id,m.id,'MOVIE_TEXT') sup ON sup.policy='PERMITTED'
                WHERE cs.content_policy='PERMITTED' AND sr.payload_sha256 IS NOT NULL AND er.id IS NOT NULL
                  AND mta.valid_from<=now() AND length(mta.text_value)>=%s AND (%s::uuid IS NULL OR m.id=%s::uuid)
                GROUP BY m.id ORDER BY m.id LIMIT %s""", (MIN_OVERVIEW_LENGTH, movie_id, movie_id, limit))
            return list(cur.fetchall())

    def assertions(self, movie_id: str) -> list[dict[str, Any]]:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT mta.id::text AS id,mta.text_type,mta.locale,mta.text_value,
                encode(mta.content_sha256,'hex') AS content_sha256,cs.id::text AS source_id,cs.source_key,
                sr.id::text AS source_record_id,encode(sr.payload_sha256,'hex') AS source_payload_sha256,
                sup.id::text AS permission_id,sup.updated_at::text AS permission_updated_at
                FROM movie_text_assertions mta JOIN assertion_provenance ap ON ap.id=mta.provenance_id AND ap.review_state='ACCEPTED'
                JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
                JOIN movie_source_links msl ON msl.movie_id=mta.movie_id AND msl.source_record_id=sr.id
                JOIN catalog_sources cs ON cs.id=sr.catalog_source_id
                JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_ENRICHMENT',sr.id,mta.movie_id,'MOVIE_TEXT') sup ON sup.policy='PERMITTED'
                WHERE mta.movie_id=%s AND mta.valid_to IS NULL AND mta.text_type='OVERVIEW'
                AND mta.valid_from<=now() AND cs.content_policy='PERMITTED' AND sr.payload_sha256 IS NOT NULL AND length(mta.text_value)>=%s
                ORDER BY mta.locale,mta.valid_from,mta.id FOR SHARE OF mta,ap,er,sr,cs""", (movie_id, MIN_OVERVIEW_LENGTH))
            return list(cur.fetchall())

    def create_run(self, scope: dict[str, Any]) -> str:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("INSERT INTO ingestion_runs(catalog_source_id,job_type,status,requested_scope) VALUES (NULL,'ENRICH','RUNNING',%s) RETURNING id::text",
                        (json.dumps(scope),))
            return cur.fetchone()["id"]

    def create_model_version(self, provider: ModelProvider, runtime_version: str | None) -> str:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""INSERT INTO model_versions(provider,model_name,immutable_revision,task,runtime_version)
                VALUES ('HUGGINGFACE_TRANSFORMERS',%s,%s,'MOVIE_METADATA_ANNOTATION',%s)
                ON CONFLICT(provider,model_name,immutable_revision,task) DO UPDATE SET runtime_version=excluded.runtime_version
                RETURNING id::text""", (provider.model_name, provider.revision, runtime_version))
            return cur.fetchone()["id"]

    def generate_for_movie(self, run_id: str, movie_id: str, provider: ModelProvider,
                           model_version_id: str, configuration: dict[str, Any]) -> dict[str, Any]:
        assertions = self.assertions(movie_id)
        if not assertions:
            return {"movie_id": movie_id, "status": "skipped", "reason": "no current overview with explicit AI_ENRICHMENT permission and permitted source policy"}
        # Hold the precise permission rows while this transaction performs inference
        # and persists candidates. Permission command writes also lock the catalog source.
        for assertion in assertions:
            allowed = self.connection.execute("""SELECT 1 FROM source_usage_permissions
                WHERE id=%s AND catalog_source_id=%s AND purpose='AI_ENRICHMENT' AND policy='PERMITTED'
                  AND updated_at=%s::timestamptz FOR SHARE""",
                (assertion["permission_id"], assertion["source_id"], assertion["permission_updated_at"])).fetchone()
            if allowed is None:
                return {"movie_id": movie_id, "status": "skipped", "reason": "AI_ENRICHMENT permission changed before inference"}
        fingerprint = input_fingerprint(assertions, provider.model_name, provider.revision, configuration)
        prior = self.connection.execute("SELECT id::text,status,generation_attempt FROM enrichment_generations WHERE movie_id=%s AND fingerprint=%s ORDER BY generation_attempt DESC LIMIT 1", (movie_id, fingerprint)).fetchone()
        if prior and prior[1] != "FAILED":
            return {"movie_id": movie_id, "status": "unchanged", "generation_id": prior[0], "generation_status": prior[1]}
        attempt = (prior[2] + 1) if prior else 1
        model_prompt = {
            "task": "evidence-grounded movie annotation",
            "allowed_categories": ["theme", "relationship_dynamic", "plot_element", "activity", "psychological_element", "narrative_trait"],
            "allowed_content_dimensions": ["nudity", "sexual_content", "sexual_violence", "violence", "gore", "language", "drug_use", "psychological_intensity", "horror_intensity"],
            "source_assertions": [{"assertion_id": r["id"], "type": r["text_type"], "locale": r["locale"], "text": r["text_value"]} for r in assertions],
        }
        input_snapshot = [{"assertion_id": r["id"], "content_sha256": r["content_sha256"],
                           "source_record_id": r["source_record_id"], "source_payload_sha256": r["source_payload_sha256"],
                           "permission_id": r["permission_id"], "permission_updated_at": r["permission_updated_at"]}
                          for r in assertions]
        input_hash = hashlib.sha256(canonical_json(input_snapshot).encode()).hexdigest()
        permission_snapshot = {r["id"]: {"source_record_id": r["source_record_id"],
            "source_payload_sha256": r["source_payload_sha256"], "permission_id": r["permission_id"],
            "permission_updated_at": r["permission_updated_at"]} for r in assertions}
        generation = self.connection.execute("""INSERT INTO enrichment_generations(run_id,movie_id,model_version_id,fingerprint,prompt_version,configuration,status,generation_attempt,input_assertion_ids,input_sha256,permission_snapshots)
            VALUES (%s,%s,%s,%s,%s,%s,'GENERATED',%s,%s,%s,%s::jsonb) RETURNING id::text""",
            (run_id, movie_id, model_version_id, fingerprint, PROMPT_VERSION, json.dumps(configuration), attempt,
             [r["id"] for r in assertions], input_hash, json.dumps(permission_snapshot))).fetchone()[0]
        try:
            raw = provider.generate(SYSTEM_PROMPT + "\n\n" + canonical_json(model_prompt))
            # JSON/schema validation is a distinct persisted lifecycle stage before checking evidence links.
            EnrichmentOutput.model_validate_json(raw)
            self.connection.execute("UPDATE enrichment_generations SET status='SCHEMA_VALID' WHERE id=%s", (generation,))
            result, evidence_map = validate_output(raw, {r["id"]: r["text_value"] for r in assertions})
            output_hash = hashlib.sha256(raw.encode()).hexdigest()
            self.connection.execute("UPDATE enrichment_generations SET status='EVIDENCE_LINKED',output_sha256=%s,finished_at=now() WHERE id=%s", (output_hash, generation))
            evidence_by_quote: dict[tuple[str, int, int], dict[str, object]] = {}
            for item in evidence_map:
                evidence_by_quote[(str(item["assertion_id"]), int(item["start"]), int(item["end"]))] = item
            for candidate in result.candidates:
                status = "PENDING_REVIEW"
                candidate_type = candidate.candidate_type
                taxonomy_category = taxonomy_term = proposed_term = dimension_id = polarity = intensity = None
                if candidate_type == "TAXONOMY":
                    taxonomy_category, proposed_term, polarity = candidate.category_key, candidate.term, candidate.polarity
                    taxonomy_term = self._resolve_taxonomy(candidate.category_key, candidate.term)
                    if taxonomy_term is None:
                        status = "NEEDS_MAPPING"
                else:
                    dimension_id = self._dimension(candidate.dimension_key)
                    intensity = candidate.intensity
                    if dimension_id is None:
                        raise ValueError("configured content dimension was not found in the schema")
                provenance = self.connection.execute("""INSERT INTO assertion_provenance(model_version_id,origin,review_state,confidence,prompt_version)
                    VALUES (%s,'MODEL_INFERENCE','UNREVIEWED',%s,%s) RETURNING id::text""",
                    (model_version_id, candidate.confidence, PROMPT_VERSION)).fetchone()[0]
                candidate_id = self.connection.execute("""INSERT INTO enrichment_candidates(generation_id,movie_id,candidate_type,taxonomy_category_key,taxonomy_term_id,proposed_term,polarity,content_dimension_id,intensity,evidence_assessment,confidence,provenance_id,status)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id::text""",
                    (generation, movie_id, candidate_type, taxonomy_category, taxonomy_term, proposed_term, polarity, dimension_id, intensity,
                     candidate.assessment, candidate.confidence, provenance, status)).fetchone()[0]
                for item in candidate.evidence:
                    match = next((evidence_by_quote[(item.assertion_id, pos, pos + len(item.quote))]
                                  for pos in [str(next(r["text_value"] for r in assertions if r["id"] == item.assertion_id)).find(item.quote)]
                                  if (item.assertion_id, pos, pos + len(item.quote)) in evidence_by_quote), None)
                    if match is None:
                        raise ValueError("validated evidence mapping was lost")
                    self.connection.execute("""INSERT INTO enrichment_candidate_evidence(candidate_id,movie_text_assertion_id,quote_start,quote_end,quote_sha256,input_sha256,relation)
                        VALUES (%s,%s,%s,%s,%s,%s,%s)""", (candidate_id, item.assertion_id, match["start"], match["end"], match["quote_sha256"], match["input_sha256"], item.relation))
            if not result.candidates:
                self.connection.execute("UPDATE enrichment_generations SET status='SKIPPED',skip_reason='model returned no evidence-linked annotation candidates',finished_at=now() WHERE id=%s", (generation,))
                return {"movie_id": movie_id, "status": "skipped", "reason": "model returned no evidence-linked annotation candidates", "generation_id": generation}
            self.connection.execute("UPDATE enrichment_generations SET status='PENDING_REVIEW' WHERE id=%s", (generation,))
            return {"movie_id": movie_id, "status": "pending_review", "generation_id": generation, "candidate_count": len(result.candidates)}
        except Exception as exc:
            # Caller transaction controls atomicity; failed attempts remain retryable with a failed generation record.
            self.connection.execute("UPDATE enrichment_generations SET status='FAILED',error_category='VALIDATION_OR_INFERENCE',finished_at=now() WHERE id=%s", (generation,))
            return {"movie_id": movie_id, "status": "failed", "reason": type(exc).__name__, "generation_id": generation}

    def _resolve_taxonomy(self, category: str, term: str) -> str | None:
        normalized = " ".join(term.casefold().split())
        row = self.connection.execute("""SELECT t.id::text FROM taxonomy_terms t JOIN taxonomy_categories c ON c.id=t.category_id
            WHERE c.category_key=%s AND t.active AND lower(regexp_replace(btrim(t.display_name),'\\s+',' ','g'))=%s
            UNION SELECT t.id::text FROM taxonomy_term_aliases a JOIN taxonomy_terms t ON t.id=a.taxonomy_term_id
                JOIN taxonomy_categories c ON c.id=t.category_id WHERE c.category_key=%s AND t.active AND a.approved AND a.normalized_alias=%s
            LIMIT 1""", (category, normalized, category, normalized)).fetchone()
        return row[0] if row else None

    def _dimension(self, key: str) -> str | None:
        row = self.connection.execute("SELECT id::text FROM content_dimensions WHERE dimension_key=%s", (key,)).fetchone()
        return row[0] if row else None

    def list_candidates(self, status: str, limit: int) -> list[dict[str, Any]]:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT ec.id::text,m.id::text AS movie_id,ec.candidate_type,ec.taxonomy_category_key,
            coalesce(tt.display_name,ec.proposed_term) AS term,ec.polarity,cd.dimension_key,ec.intensity,
            ec.evidence_assessment,ec.confidence,ec.status,eg.fingerprint,eg.started_at
            FROM enrichment_candidates ec JOIN movies m ON m.id=ec.movie_id JOIN enrichment_generations eg ON eg.id=ec.generation_id
            LEFT JOIN taxonomy_terms tt ON tt.id=ec.taxonomy_term_id LEFT JOIN content_dimensions cd ON cd.id=ec.content_dimension_id
            WHERE (%s='ALL' OR ec.status=%s) ORDER BY eg.started_at DESC,ec.id LIMIT %s""", (status, status, limit))
            return list(cur.fetchall())

    def review(self, candidate_id: str, decision: str, reviewer: str, rationale: str | None) -> dict[str, Any]:
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM enrichment_candidates WHERE id=%s FOR UPDATE", (candidate_id,))
            candidate = cur.fetchone()
        if candidate is None:
            raise ValueError("candidate was not found")
        if candidate["status"] in ("APPROVED", "REJECTED"):
            raise ValueError("candidate has already received a final human decision")
        if decision == "APPROVED" and candidate["status"] == "NEEDS_MAPPING":
            term_id = self._resolve_taxonomy(candidate["taxonomy_category_key"], candidate["proposed_term"])
            if term_id is None:
                raise ValueError("candidate needs an existing taxonomy term or approved alias before approval")
            self.connection.execute("UPDATE enrichment_candidates SET taxonomy_term_id=%s,status='PENDING_REVIEW' WHERE id=%s", (term_id, candidate_id))
            candidate["taxonomy_term_id"] = term_id
        provenance_id = candidate["provenance_id"]
        if decision == "APPROVED":
            if candidate["candidate_type"] == "TAXONOMY":
                self.connection.execute("INSERT INTO movie_taxonomy_assertions(movie_id,taxonomy_term_id,polarity,relevance,provenance_id) VALUES (%s,%s,%s,%s,%s)",
                                        (candidate["movie_id"], candidate["taxonomy_term_id"], candidate["polarity"], candidate["confidence"], provenance_id))
            else:
                self.connection.execute("INSERT INTO content_attribute_assertions(movie_id,content_dimension_id,intensity,provenance_id) VALUES (%s,%s,%s,%s)",
                                        (candidate["movie_id"], candidate["content_dimension_id"], candidate["intensity"], provenance_id))
        new_status = "APPROVED" if decision == "APPROVED" else "REJECTED"
        review_state = "ACCEPTED" if decision == "APPROVED" else "REJECTED"
        self.connection.execute("UPDATE enrichment_candidates SET status=%s WHERE id=%s", (new_status, candidate_id))
        self.connection.execute("UPDATE assertion_provenance SET review_state=%s,reviewer=%s WHERE id=%s", (review_state, reviewer, provenance_id))
        self.connection.execute("INSERT INTO enrichment_review_events(candidate_id,decision,reviewer,rationale,assertion_provenance_id) VALUES (%s,%s,%s,%s,%s)",
                                (candidate_id, decision, reviewer, rationale, provenance_id))
        counts = self.connection.execute("SELECT count(*) FILTER (WHERE status NOT IN ('APPROVED','REJECTED')),count(*) FILTER (WHERE status='APPROVED'),count(*) FILTER (WHERE status='REJECTED') FROM enrichment_candidates WHERE generation_id=%s", (candidate["generation_id"],)).fetchone()
        if counts[0] == 0 and counts[1] and not counts[2]:
            generation_status = "APPROVED"
        elif counts[0] == 0 and counts[2] and not counts[1]:
            generation_status = "REJECTED"
        else:
            generation_status = "HUMAN_REVIEWED"
        self.connection.execute("UPDATE enrichment_generations SET status=%s WHERE id=%s", (generation_status, candidate["generation_id"]))
        return {"candidate_id": candidate_id, "decision": decision, "reviewer": reviewer}


def prompt_for(assertions: list[dict[str, Any]]) -> str:
    """Canonical prompt builder, isolated for deterministic unit testing."""
    payload = {"source_assertions": [{"assertion_id": row["id"], "type": row["text_type"], "locale": row["locale"], "text": row["text_value"]} for row in assertions]}
    return SYSTEM_PROMPT + "\n\n" + canonical_json(payload)


def evaluation_report(path: str) -> dict[str, object]:
    """Summarize only human-judged JSONL records; an absent/empty file yields no metrics."""
    from pathlib import Path
    records = []
    eval_path = Path(path)
    if eval_path.exists():
        for line in eval_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                if item.get("label_source") != "human" or not item.get("record_id"):
                    raise ValueError("evaluation rows must include record_id and label_source='human'")
                records.append(item)
    if not records:
        return {"records": 0, "metrics": None, "message": "No manually judged evaluation records; metrics are unavailable."}
    true_positive = false_positive = false_negative = 0
    grounded = predicted_count = 0
    for item in records:
        expected = item.get("expected")
        predicted = item.get("predicted")
        evidence_validated = item.get("evidence_validated")
        if (not isinstance(expected, list) or not all(isinstance(value, str) for value in expected)
                or not isinstance(predicted, list) or not all(isinstance(value, str) for value in predicted)
                or not isinstance(evidence_validated, list) or not all(isinstance(value, bool) for value in evidence_validated)
                or len(evidence_validated) != len(predicted)):
            raise ValueError("human evaluation rows require expected/predicted string lists and one evidence_validated boolean per prediction")
        expected_set, predicted_set = set(expected), set(predicted)
        true_positive += len(expected_set & predicted_set)
        false_positive += len(predicted_set - expected_set)
        false_negative += len(expected_set - predicted_set)
        grounded += sum(evidence_validated)
        predicted_count += len(predicted)
    precision = true_positive / (true_positive + false_positive) if true_positive + false_positive else 0.0
    recall = true_positive / (true_positive + false_negative) if true_positive + false_negative else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"records": len(records), "metrics": {"micro_precision": precision, "micro_recall": recall, "micro_f1": f1,
            "evidence_grounding_rate": grounded / predicted_count if predicted_count else 0.0,
            "true_positive": true_positive, "false_positive": false_positive, "false_negative": false_negative,
            "predictions_with_evidence": predicted_count}, "message": "Metrics computed only from supplied human-judged records."}
