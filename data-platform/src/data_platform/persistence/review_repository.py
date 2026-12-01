from __future__ import annotations

import hashlib
import json
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row


_ASSERTIONS = {
    "MOVIE_TITLE": {
        "table": "movie_titles", "value": "a.title", "kind": "a.title_type",
        "locale": "a.locale", "validity": "a.valid_to IS NULL AND a.valid_from<=now()",
    },
    "MOVIE_TEXT": {
        "table": "movie_text_assertions", "value": "a.text_value", "kind": "a.text_type",
        "locale": "a.locale", "validity": "a.valid_to IS NULL AND a.valid_from<=now()",
    },
    "MOVIE_TAXONOMY": {
        "table": "movie_taxonomy_assertions", "value": "tt.display_name", "kind": "tc.category_key",
        "locale": "NULL::text", "validity": "a.valid_to IS NULL AND a.valid_from<=now()",
    },
}
_DECISIONS = {"ACCEPT": "ACCEPTED", "REJECT": "REJECTED", "NEEDS_REVIEW": "UNREVIEWED"}
_PERMISSION_ASSERTION_TYPES = {"MOVIE_TEXT", "MOVIE_TITLE", "MOVIE_TAXONOMY", "MOVIE_FACT",
                               "MOVIE_CONTENT_ATTRIBUTE", "MOVIE_CREDIT", "PERSON_NAME"}


class AssertionReviewRepository:
    """Human review for evidence-linked catalog assertions; decisions never grant AI use."""

    def __init__(self, connection: Connection[Any]):
        self.connection = connection

    @staticmethod
    def _target_sql(assertion_type: str, *, lock: bool = False) -> str:
        spec = _ASSERTIONS.get(assertion_type)
        if spec is None:
            raise ValueError("unsupported assertion type")
        taxonomy = "JOIN taxonomy_terms tt ON tt.id=a.taxonomy_term_id JOIN taxonomy_categories tc ON tc.id=tt.category_id" if assertion_type == "MOVIE_TAXONOMY" else "LEFT JOIN taxonomy_terms tt ON false LEFT JOIN taxonomy_categories tc ON false"
        return f"""SELECT a.id::text AS assertion_id,a.movie_id::text AS movie_id,a.provenance_id::text AS provenance_id,
            ap.origin,ap.review_state,ap.reviewer AS previous_reviewer,{spec['value']} AS assertion_value,
            {spec['kind']} AS assertion_kind,{spec['locale']} AS locale,ap.evidence_record_id::text AS evidence_record_id,
            er.source_record_id::text AS source_record_id,sr.catalog_source_id::text AS catalog_source_id,
            cs.source_key,cs.display_name AS source_name,sr.external_id AS source_external_id,sr.source_uri,
            er.evidence_key,er.locator,er.excerpt,er.observed_at,
            encode(sr.payload_sha256,'hex') AS source_payload_sha256
          FROM {spec['table']} a JOIN assertion_provenance ap ON ap.id=a.provenance_id
          JOIN evidence_records er ON er.id=ap.evidence_record_id
          JOIN source_records sr ON sr.id=er.source_record_id
          JOIN movie_source_links msl ON msl.movie_id=a.movie_id AND msl.source_record_id=sr.id
          JOIN catalog_sources cs ON cs.id=sr.catalog_source_id
          {taxonomy}
          WHERE a.id=%s AND {spec['validity']}""" + (" FOR UPDATE OF ap" if lock else "")

    def pending(self, limit: int, offset: int = 0, source: str | None = None,
                assertion_type: str | None = None) -> list[dict[str, Any]]:
        families = tuple(_ASSERTIONS) if assertion_type is None else (assertion_type,)
        branches, params = [], []
        for family in families:
            query = self._target_sql(family).replace("WHERE a.id=%s AND", "WHERE")
            query += " AND ap.origin='DATASET' AND ap.review_state IN ('UNREVIEWED','DISPUTED')"
            if source:
                query += " AND cs.source_key=%s"
                params.append(source)
            branches.append(f"SELECT '{family}'::text AS assertion_type,item.* FROM ({query}) item")
        sql = "SELECT * FROM (" + " UNION ALL ".join(branches) + ") candidates " \
            "ORDER BY source_key,movie_id,assertion_type,assertion_id LIMIT %s OFFSET %s"
        params.extend((limit, offset))
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, tuple(params))
            return list(cur.fetchall())

    def inspect(self, assertion_id: str) -> dict[str, Any]:
        found = self._find(assertion_id)
        if found is None:
            raise ValueError("current assertion was not found")
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT id::text,request_fingerprint,assertion_type,assertion_id::text,movie_id::text,
                provenance_id::text,evidence_record_id::text,source_record_id::text,decision,previous_state,new_state,
                reviewer,rationale,reviewed_at FROM assertion_review_events
                WHERE assertion_id=%s ORDER BY reviewed_at,id""", (assertion_id,))
            history = list(cur.fetchall())
        return {**found[1], "assertion_type": found[0], "review_history": history}

    def history(self, assertion_id: str) -> list[dict[str, Any]]:
        found = self._find(assertion_id)
        if found is None:
            raise ValueError("current assertion was not found")
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT id::text,assertion_type,assertion_id::text,movie_id::text,provenance_id::text,
                evidence_record_id::text,source_record_id::text,decision,previous_state,new_state,reviewer,rationale,reviewed_at
                FROM assertion_review_events WHERE assertion_id=%s ORDER BY reviewed_at,id""", (assertion_id,))
            return list(cur.fetchall())

    def review(self, assertion_id: str, decision: str, reviewer: str, rationale: str) -> dict[str, Any]:
        decision = decision.strip().upper()
        reviewer, rationale = reviewer.strip(), rationale.strip()
        if decision not in _DECISIONS:
            raise ValueError("decision must be ACCEPT, REJECT, or NEEDS_REVIEW")
        if not reviewer:
            raise ValueError("reviewer must not be blank")
        if len(reviewer) > 200:
            raise ValueError("reviewer must be at most 200 characters")
        if len(rationale) < 8 or len(rationale) > 2000:
            raise ValueError("rationale must contain 8 to 2000 characters")
        found = self._find(assertion_id, lock=True)
        if found is None:
            raise ValueError("current evidence-linked assertion was not found")
        assertion_type, row = found
        previous, new_state = row["review_state"], _DECISIONS[decision]
        fingerprint = hashlib.sha256(json.dumps(
            [assertion_type, assertion_id, decision, previous, reviewer, rationale],
            separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT id::text,decision,reviewer,rationale,new_state FROM assertion_review_events
                WHERE assertion_type=%s AND assertion_id=%s ORDER BY reviewed_at DESC,id DESC LIMIT 1""",
                (assertion_type, assertion_id))
            latest = cur.fetchone()
            if latest and (latest["decision"], latest["reviewer"], latest["rationale"], latest["new_state"]) == (
                decision, reviewer, rationale, new_state):
                return {"event_id": latest["id"], "idempotent": True, "previous_state": previous, "new_state": new_state}
            cur.execute("SELECT id::text FROM assertion_review_events WHERE request_fingerprint=%s", (fingerprint,))
            existing = cur.fetchone()
            if existing:
                return {"event_id": existing["id"], "idempotent": True, "previous_state": previous, "new_state": new_state}
            # Provenance is the existing canonical review-state field. Avoid changing
            # unrelated claims in the unlikely event that it is shared by multiple rows.
            cur.execute("""SELECT
                (SELECT count(*) FROM movie_titles WHERE provenance_id=%s)+
                (SELECT count(*) FROM movie_text_assertions WHERE provenance_id=%s)+
                (SELECT count(*) FROM movie_taxonomy_assertions WHERE provenance_id=%s)+
                (SELECT count(*) FROM enrichment_candidates WHERE provenance_id=%s) AS count""",
                (row["provenance_id"],) * 4)
            if cur.fetchone()["count"] != 1:
                raise ValueError("assertion provenance is shared; review requires manual resolution")
            cur.execute("UPDATE assertion_provenance SET review_state=%s,reviewer=%s WHERE id=%s",
                        (new_state, reviewer, row["provenance_id"]))
            cur.execute("""INSERT INTO assertion_review_events(request_fingerprint,assertion_type,assertion_id,movie_id,
                provenance_id,evidence_record_id,source_record_id,decision,previous_state,new_state,reviewer,rationale)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id::text""",
                (fingerprint, assertion_type, assertion_id, row["movie_id"], row["provenance_id"],
                 row["evidence_record_id"], row["source_record_id"], decision, previous, new_state, reviewer, rationale))
            event_id = cur.fetchone()["id"]
        return {"event_id": event_id, "idempotent": False, "previous_state": previous, "new_state": new_state}

    def summary(self) -> list[dict[str, Any]]:
        results = []
        for family, spec in _ASSERTIONS.items():
            with self.connection.cursor(row_factory=dict_row) as cur:
                cur.execute(f"""SELECT cs.source_key,{spec['kind']} AS assertion_kind,ap.review_state,count(*) AS count
                    FROM {spec['table']} a JOIN assertion_provenance ap ON ap.id=a.provenance_id
                    JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
                    JOIN catalog_sources cs ON cs.id=sr.catalog_source_id {self._taxonomy_suffix(family)}
                    WHERE {spec['validity']} GROUP BY cs.source_key,{spec['kind']},ap.review_state
                    ORDER BY cs.source_key,assertion_kind,ap.review_state""")
                results.extend({"assertion_type": family, **row} for row in cur.fetchall())
        return results

    @staticmethod
    def _taxonomy_suffix(family: str) -> str:
        return "JOIN taxonomy_terms tt ON tt.id=a.taxonomy_term_id JOIN taxonomy_categories tc ON tc.id=tt.category_id" if family == "MOVIE_TAXONOMY" else "LEFT JOIN taxonomy_terms tt ON false LEFT JOIN taxonomy_categories tc ON false"

    def _find(self, assertion_id: str, *, lock: bool = False) -> tuple[str, dict[str, Any]] | None:
        for family in _ASSERTIONS:
            with self.connection.cursor(row_factory=dict_row) as cur:
                cur.execute(self._target_sql(family, lock=lock), (assertion_id,))
                row = cur.fetchone()
                if row is not None:
                    return family, row
        return None


class PermissionDecisionRepository:
    """Audited, scoped source-purpose decisions. This records decisions; it makes none."""

    def __init__(self, connection: Connection[Any]):
        self.connection = connection

    def decide(self, *, source_key: str, purpose: str, policy: str, scope_type: str,
               reviewer: str, rationale: str, source_record_id: str | None = None,
               movie_id: str | None = None, assertion_type: str | None = None) -> dict[str, Any]:
        purpose, policy, scope_type = purpose.upper(), policy.upper(), scope_type.upper()
        reviewer, rationale = reviewer.strip(), rationale.strip()
        if purpose not in {"AI_ENRICHMENT", "AI_EMBEDDING"}:
            raise ValueError("unsupported AI-use purpose")
        if policy not in {"PERMITTED", "PROHIBITED", "UNKNOWN"}:
            raise ValueError("policy must be PERMITTED, PROHIBITED, or UNKNOWN")
        if scope_type not in {"CATALOG_SOURCE", "SOURCE_RECORD", "MOVIE", "ASSERTION_TYPE"}:
            raise ValueError("unsupported permission scope")
        if not reviewer or len(reviewer) > 200 or len(rationale) < 8 or len(rationale) > 2000:
            raise ValueError("reviewer and a rationale of 8–2000 characters are required")
        if assertion_type and assertion_type.strip().upper() not in _PERMISSION_ASSERTION_TYPES:
            raise ValueError("unsupported assertion type for permission scope")
        expected = {
            "CATALOG_SOURCE": (None, None, None),
            "SOURCE_RECORD": (source_record_id, None, None),
            "MOVIE": (None, movie_id, None),
            "ASSERTION_TYPE": (None, None, assertion_type.strip().upper() if assertion_type else None),
        }[scope_type]
        if (scope_type == "SOURCE_RECORD" and not source_record_id) or (scope_type == "MOVIE" and not movie_id) or (scope_type == "ASSERTION_TYPE" and not expected[2]):
            raise ValueError("scope requires its matching source record, movie, or assertion type identifier")
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT id::text FROM catalog_sources WHERE source_key=%s FOR UPDATE", (source_key,))
            source = cur.fetchone()
            if source is None:
                raise ValueError("catalog source was not found")
            cur.execute("""SELECT id::text,policy,reviewed_by,rationale FROM source_usage_permissions WHERE catalog_source_id=%s AND purpose=%s
                AND scope_type=%s AND source_record_id IS NOT DISTINCT FROM %s::uuid
                AND movie_id IS NOT DISTINCT FROM %s::uuid AND assertion_type IS NOT DISTINCT FROM %s FOR UPDATE""",
                (source["id"], purpose, scope_type, expected[0], expected[1], expected[2]))
            current = cur.fetchone()
            if current and (current["policy"], current["reviewed_by"], current["rationale"]) == (policy, reviewer, rationale):
                cur.execute("SELECT id::text FROM source_usage_permission_events WHERE permission_id=%s ORDER BY decided_at DESC,id DESC LIMIT 1", (current["id"],))
                event = cur.fetchone()
                return {"permission_id": current["id"], "previous_policy": policy, "policy": policy,
                        "audit_event_id": event["id"] if event else None, "idempotent": True}
            if current:
                cur.execute("""UPDATE source_usage_permissions SET policy=%s,reviewed_on=current_date,
                    reviewed_by=%s,rationale=%s,updated_at=clock_timestamp() WHERE id=%s RETURNING id::text""",
                    (policy, reviewer, rationale, current["id"]))
                permission_id = cur.fetchone()["id"]
                previous = current["policy"]
            else:
                cur.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,scope_type,
                    source_record_id,movie_id,assertion_type,reviewed_on,reviewed_by,rationale)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,current_date,%s,%s) RETURNING id::text""",
                    (source["id"], purpose, policy, scope_type, *expected, reviewer, rationale))
                permission_id, previous = cur.fetchone()["id"], None
            cur.execute("SELECT id::text,previous_policy,new_policy,reviewer,rationale,decided_at FROM source_usage_permission_events WHERE permission_id=%s ORDER BY decided_at DESC,id LIMIT 1", (permission_id,))
            event = cur.fetchone()
            return {"permission_id": permission_id, "previous_policy": previous, "policy": policy, "audit_event": event}
