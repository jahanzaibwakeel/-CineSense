from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from psycopg import Connection

MAX_OVERVIEW_CHARACTERS = 1200
MAX_CAST_MEMBERS = 5


def clean_field(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).split())


@dataclass
class SourceTrace:
    source_record_id: str
    catalog_source_id: str
    permission_id: str
    permission_updated_at: str
    source_policy: str
    usage_policy: str
    payload_sha256: str | None
    enrichment_permission_id: str | None = None
    enrichment_permission_updated_at: str | None = None
    source_policy_updated_at: str | None = None
    permission_snapshots: dict[str, dict[str, str]] = field(default_factory=dict)
    enrichment_permission_snapshots: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class DocumentInputs:
    movie_id: str
    locale: str
    title: str
    alternate_titles: list[str] = field(default_factory=list)
    release_year: int | None = None
    genres: list[str] = field(default_factory=list)
    taxonomy: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    content_attributes: list[tuple[str, str]] = field(default_factory=list)
    cast: list[tuple[str, str | None]] = field(default_factory=list)
    overview: str = ""
    evidence_ids: set[str] = field(default_factory=set)
    source_traces: dict[str, SourceTrace] = field(default_factory=dict)
    fingerprint_parts: set[str] = field(default_factory=set)
    assertion_traces: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)

    def add_source(self, row: dict[str, Any]) -> None:
        record_id = str(row["source_record_id"])
        existing = self.source_traces.get(record_id)
        trace = SourceTrace(
            source_record_id=record_id,
            catalog_source_id=str(row["catalog_source_id"]),
            permission_id=str(row["permission_id"]),
            permission_updated_at=str(row["permission_updated_at"]),
            source_policy=str(row["source_policy"]),
            usage_policy=str(row["usage_policy"]),
            payload_sha256=row.get("payload_sha256"),
            enrichment_permission_id=str(row["enrichment_permission_id"]) if row.get("enrichment_permission_id") else None,
            enrichment_permission_updated_at=str(row["enrichment_permission_updated_at"]) if row.get("enrichment_permission_updated_at") else None,
            source_policy_updated_at=str(row["source_policy_updated_at"]) if row.get("source_policy_updated_at") else None,
        )
        assertion_type = str(row.get("assertion_type") or "MOVIE_TEXT")
        trace.permission_snapshots[assertion_type] = {
            "id": str(row["permission_id"]), "updated_at": str(row["permission_updated_at"]),
        }
        if row.get("enrichment_permission_id"):
            trace.enrichment_permission_snapshots[assertion_type] = {
                "id": str(row["enrichment_permission_id"]),
                "updated_at": str(row["enrichment_permission_updated_at"]),
            }
        if existing is not None:
            if existing.catalog_source_id != trace.catalog_source_id:
                raise ValueError("A source record cannot belong to multiple catalog sources.")
            # Several assertions can trace to one source record. A provider-only row
            # must not erase the independent AI_ENRICHMENT permission captured by an
            # approved annotation row for the same source record.
            trace.enrichment_permission_id = trace.enrichment_permission_id or existing.enrichment_permission_id
            trace.enrichment_permission_updated_at = (trace.enrichment_permission_updated_at
                or existing.enrichment_permission_updated_at)
            trace.permission_snapshots = {**existing.permission_snapshots, **trace.permission_snapshots}
            trace.enrichment_permission_snapshots = {
                **existing.enrichment_permission_snapshots, **trace.enrichment_permission_snapshots}
        self.source_traces[record_id] = trace
        self.evidence_ids.add(str(row["evidence_record_id"]))
        self.fingerprint_parts.add(str(row.get("claim_id", row["evidence_record_id"])))
        if row.get("provenance_id") and row.get("origin") and row.get("review_state"):
            assertion_type = str(row.get("claim_type") or row.get("assertion_type") or "MOVIE_TEXT")
            assertion_id = str(row.get("claim_id", ""))
            if assertion_id:
                self.assertion_traces[(assertion_type, assertion_id)] = {
                    "assertion_type": assertion_type, "assertion_id": assertion_id,
                    "provenance_id": str(row["provenance_id"]),
                    "evidence_record_id": str(row["evidence_record_id"]),
                    "source_record_id": record_id, "origin": str(row["origin"]),
                    "review_state": str(row["review_state"]),
                }
        if row.get("source_claim_id") and row.get("source_provenance_id"):
            source_type = "MOVIE_TEXT"
            source_id = str(row["source_claim_id"])
            self.assertion_traces[(source_type, source_id)] = {
                "assertion_type": source_type, "assertion_id": source_id,
                "provenance_id": str(row["source_provenance_id"]),
                "evidence_record_id": str(row["evidence_record_id"]),
                "source_record_id": record_id, "origin": str(row["source_origin"]),
                "review_state": str(row["source_review_state"]),
            }


@dataclass(frozen=True)
class SemanticDocument:
    movie_id: str
    locale: str
    template_version: str
    document_text: str
    content_sha256: str
    document_fingerprint: str
    evidence_ids: tuple[str, ...]
    sources: tuple[SourceTrace, ...]
    assertions: tuple[dict[str, str], ...]


class SemanticDocumentBuilder:
    """Build a stable narrative representation; it does not infer or summarize facts."""

    def __init__(self, template_version: str):
        if not template_version.strip():
            raise ValueError("A document template version is required.")
        self.template_version = template_version

    def build(self, inputs: DocumentInputs) -> SemanticDocument:
        title = clean_field(inputs.title)
        overview = clean_field(inputs.overview)
        if not title or not overview:
            raise ValueError("A permitted title and overview are required for a narrative document.")
        lines = [f"Movie: {title}"]
        if inputs.release_year is not None:
            lines.append(f"Release Year: {inputs.release_year}")

        def section(label: str, values: list[str]) -> None:
            cleaned = sorted({clean_field(value) for value in values if clean_field(value)}, key=str.casefold)
            if cleaned:
                lines.extend(["", f"{label}:", *cleaned])

        section("Alternate Titles", inputs.alternate_titles)
        section("Genres", inputs.genres)
        category_labels = {
            "theme": "Themes",
            "relationship_dynamic": "Relationship Dynamics",
            "plot_element": "Plot Elements",
            "activity": "Activities",
            "psychological_element": "Psychological Elements",
            "narrative_trait": "Narrative Characteristics",
        }
        for category in category_labels:
            terms = sorted({(clean_field(term), polarity) for term, polarity in inputs.taxonomy.get(category, [])}, key=lambda item: (item[0].casefold(), item[1]))
            if terms:
                lines.extend(["", f"{category_labels[category]}:"])
                lines.extend([term if polarity == "PRESENT" else f"{term} [{polarity}]" for term, polarity in terms])
        attributes = sorted({(clean_field(name), clean_field(level)) for name, level in inputs.content_attributes}, key=lambda item: item[0].casefold())
        if attributes:
            lines.extend(["", "Approved Content Attributes:"])
            lines.extend([f"{name}: {level}" for name, level in attributes])
        # Inputs are already ordered by provider billing order. Stable deduplication
        # keeps that order instead of biasing the document toward alphabetic names.
        cast = list(dict.fromkeys((clean_field(name), clean_field(character)) for name, character in inputs.cast if clean_field(name)))[:MAX_CAST_MEMBERS]
        if cast:
            lines.extend(["", "Cast and Characters:"])
            lines.extend([f"{name} as {character}" if character else name for name, character in cast])
        synopsis = overview[:MAX_OVERVIEW_CHARACTERS].rstrip()
        if len(overview) > MAX_OVERVIEW_CHARACTERS:
            synopsis = synopsis.rstrip(" ,;:") + "…"
        lines.extend(["", "Synopsis:", synopsis])
        document_text = "\n".join(lines)
        content_hash = hashlib.sha256(document_text.encode("utf-8")).hexdigest()
        trace = sorted(inputs.source_traces.values(), key=lambda item: item.source_record_id)
        identity = {
            "movie_id": inputs.movie_id,
            "template_version": self.template_version,
            "locale": inputs.locale,
            "content_sha256": content_hash,
            "evidence_ids": sorted(inputs.evidence_ids),
            "fingerprint_parts": sorted(inputs.fingerprint_parts),
            "assertions": sorted(inputs.assertion_traces.values(), key=lambda item: (item["assertion_type"], item["assertion_id"])),
            "sources": [{"source_record_id": item.source_record_id, "catalog_source_id": item.catalog_source_id,
                         "permission_id": item.permission_id, "source_policy": item.source_policy,
                         "usage_policy": item.usage_policy,
                         "source_policy_updated_at": item.source_policy_updated_at,
                         "permission_updated_at": item.permission_updated_at, "payload_sha256": item.payload_sha256,
                         "enrichment_permission_id": item.enrichment_permission_id,
                         "enrichment_permission_updated_at": item.enrichment_permission_updated_at,
                         "permission_snapshots": item.permission_snapshots,
                         "enrichment_permission_snapshots": item.enrichment_permission_snapshots}
                        for item in trace],
        }
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return SemanticDocument(
            movie_id=inputs.movie_id,
            locale=inputs.locale,
            template_version=self.template_version,
            document_text=document_text,
            content_sha256=content_hash,
            document_fingerprint=fingerprint,
            evidence_ids=tuple(sorted(inputs.evidence_ids)),
            sources=tuple(trace),
            assertions=tuple(sorted(inputs.assertion_traces.values(), key=lambda item: (item["assertion_type"], item["assertion_id"]))),
        )


class SemanticDocumentRepository:
    """Loads permitted source claims and approved, evidence-linked annotations.

    Imported DATASET claims may remain UNREVIEWED for embedding when the source has
    an explicit AI_EMBEDDING decision. They remain provenance-labeled and rejected
    claims are never selected. AI enrichment still requires ACCEPTED source text.
    """

    def __init__(self, connection: Connection[Any]):
        self.connection = connection

    def eligible_keys(self, limit: int, *, locale: str = "*", offset: int = 0) -> list[tuple[str, str]]:
        if offset < 0:
            raise ValueError("offset must be non-negative")
        rows = self.connection.execute("""SELECT mta.movie_id::text,mta.locale
            FROM movie_text_assertions mta
            JOIN assertion_provenance ap ON ap.id=mta.provenance_id
              AND ((ap.origin='PROVIDER' AND ap.review_state<>'REJECTED') OR ap.review_state='ACCEPTED'
                OR (ap.origin='DATASET' AND ap.review_state='UNREVIEWED'))
            JOIN evidence_records er ON er.id=ap.evidence_record_id
            JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=mta.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,mta.movie_id,'MOVIE_TEXT') sup ON sup.policy='PERMITTED'
            WHERE mta.text_type='OVERVIEW' AND mta.valid_to IS NULL AND mta.valid_from<=now() AND (%s='*' OR mta.locale=%s)
              AND EXISTS (SELECT 1 FROM movie_titles mt JOIN assertion_provenance tap ON tap.id=mt.provenance_id
                  JOIN evidence_records ter ON ter.id=tap.evidence_record_id JOIN source_records tsr ON tsr.id=ter.source_record_id
                  JOIN movie_source_links tmsl ON tmsl.movie_id=mt.movie_id AND tmsl.source_record_id=tsr.id
                  JOIN catalog_sources tcs ON tcs.id=tsr.catalog_source_id AND tcs.content_policy='PERMITTED'
                  JOIN LATERAL cinesense_effective_usage_permission(tcs.id,'AI_EMBEDDING',tsr.id,mt.movie_id,'MOVIE_TITLE') tsp ON tsp.policy='PERMITTED'
                  WHERE mt.movie_id=mta.movie_id AND mt.locale=mta.locale AND mt.title_type='PRIMARY' AND mt.valid_to IS NULL AND mt.valid_from<=now()
                    AND ((tap.origin='PROVIDER' AND tap.review_state<>'REJECTED') OR tap.review_state='ACCEPTED'
                      OR (tap.origin='DATASET' AND tap.review_state='UNREVIEWED')))
            GROUP BY mta.movie_id,mta.locale ORDER BY mta.movie_id,mta.locale LIMIT %s OFFSET %s""", (locale, locale, limit, offset)).fetchall()
        return [(str(row[0]), str(row[1])) for row in rows]

    def permission_skips(self, limit: int, *, locale: str = "*", offset: int = 0) -> int:
        if offset < 0:
            raise ValueError("offset must be non-negative")
        return self.connection.execute("""SELECT count(*) FROM (
            SELECT DISTINCT mta.movie_id,mta.locale
            FROM movie_text_assertions mta JOIN assertion_provenance ap ON ap.id=mta.provenance_id
              AND ((ap.origin='PROVIDER' AND ap.review_state<>'REJECTED') OR ap.review_state='ACCEPTED'
                OR (ap.origin='DATASET' AND ap.review_state='UNREVIEWED'))
            JOIN evidence_records er ON er.id=ap.evidence_record_id
            JOIN source_records sr ON sr.id=er.source_record_id JOIN catalog_sources cs ON cs.id=sr.catalog_source_id
            JOIN movie_source_links msl ON msl.movie_id=mta.movie_id AND msl.source_record_id=sr.id
            WHERE mta.text_type='OVERVIEW' AND mta.valid_to IS NULL AND mta.valid_from<=now() AND (%s='*' OR mta.locale=%s) AND (
              cs.content_policy<>'PERMITTED' OR NOT EXISTS (SELECT 1 FROM cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,mta.movie_id,'MOVIE_TEXT') sup
                WHERE sup.policy='PERMITTED')
              OR NOT EXISTS (SELECT 1 FROM movie_titles mt JOIN assertion_provenance tp ON tp.id=mt.provenance_id
                JOIN evidence_records te ON te.id=tp.evidence_record_id JOIN source_records tsr ON tsr.id=te.source_record_id
                JOIN movie_source_links tmsl ON tmsl.movie_id=mt.movie_id AND tmsl.source_record_id=tsr.id
                JOIN catalog_sources tcs ON tcs.id=tsr.catalog_source_id AND tcs.content_policy='PERMITTED'
                JOIN LATERAL cinesense_effective_usage_permission(tcs.id,'AI_EMBEDDING',tsr.id,mt.movie_id,'MOVIE_TITLE') tsp ON tsp.policy='PERMITTED'
                WHERE mt.movie_id=mta.movie_id AND mt.locale=mta.locale AND mt.title_type='PRIMARY' AND mt.valid_to IS NULL AND mt.valid_from<=now()
                  AND ((tp.origin='PROVIDER' AND tp.review_state<>'REJECTED') OR tp.review_state='ACCEPTED'
                    OR (tp.origin='DATASET' AND tp.review_state='UNREVIEWED')))
            ) ORDER BY mta.movie_id,mta.locale LIMIT %s OFFSET %s) denied""", (locale, locale, limit, offset)).fetchone()[0]

    def build_one(self, movie_id: str, locale: str, template_version: str) -> SemanticDocument | None:
        inputs = DocumentInputs(movie_id=movie_id, locale=locale, title="")
        overview_rows = self._rows("""SELECT mta.id::text AS claim_id,mta.text_value,ap.id::text AS provenance_id,ap.origin,ap.review_state,er.id::text AS evidence_record_id,
            sr.id::text AS source_record_id,sr.catalog_source_id::text,sup.id::text AS permission_id,
            sup.updated_at::text AS permission_updated_at,cs.content_policy AS source_policy,sup.policy AS usage_policy,
            encode(sr.payload_sha256,'hex') AS payload_sha256,cs.updated_at::text AS source_policy_updated_at,'MOVIE_TEXT' AS assertion_type
            FROM movie_text_assertions mta JOIN assertion_provenance ap ON ap.id=mta.provenance_id
              AND ((ap.origin='PROVIDER' AND ap.review_state<>'REJECTED') OR ap.review_state='ACCEPTED'
                OR (ap.origin='DATASET' AND ap.review_state='UNREVIEWED'))
            JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=mta.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,mta.movie_id,'MOVIE_TEXT') sup ON sup.policy='PERMITTED'
            WHERE mta.movie_id=%s AND mta.locale=%s AND mta.text_type='OVERVIEW' AND mta.valid_to IS NULL AND mta.valid_from<=now()
            ORDER BY mta.valid_from DESC,mta.id LIMIT 1""", (movie_id, locale))
        if not overview_rows:
            return None
        overview = overview_rows[0]
        inputs.overview = str(overview["text_value"])
        inputs.add_source(overview)

        titles = self._rows("""SELECT mt.id::text AS claim_id,mt.title,mt.title_type,ap.id::text AS provenance_id,ap.origin,ap.review_state,er.id::text AS evidence_record_id,
            sr.id::text AS source_record_id,sr.catalog_source_id::text,sup.id::text AS permission_id,
            sup.updated_at::text AS permission_updated_at,cs.content_policy AS source_policy,sup.policy AS usage_policy,
            encode(sr.payload_sha256,'hex') AS payload_sha256,cs.updated_at::text AS source_policy_updated_at,'MOVIE_TITLE' AS assertion_type
            FROM movie_titles mt JOIN assertion_provenance ap ON ap.id=mt.provenance_id
              AND ((ap.origin='PROVIDER' AND ap.review_state<>'REJECTED') OR ap.review_state='ACCEPTED'
                OR (ap.origin='DATASET' AND ap.review_state='UNREVIEWED'))
            JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=mt.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,mt.movie_id,'MOVIE_TITLE') sup ON sup.policy='PERMITTED'
            WHERE mt.movie_id=%s AND mt.locale=%s AND mt.valid_to IS NULL AND mt.valid_from<=now() ORDER BY CASE mt.title_type WHEN 'PRIMARY' THEN 0 WHEN 'ORIGINAL' THEN 1 ELSE 2 END,mt.normalized_title,mt.id""", (movie_id, locale))
        primary = next((row for row in titles if row["title_type"] == "PRIMARY"), None)
        if primary is None:
            return None
        inputs.title = primary["title"]
        for row in titles:
            inputs.add_source(row)
            if row["title_type"] != "PRIMARY":
                inputs.alternate_titles.append(row["title"])

        year_rows = self._rows("""SELECT mf.id::text AS claim_id,mf.value_date,ap.id::text AS provenance_id,ap.origin,ap.review_state,er.id::text AS evidence_record_id,
            sr.id::text AS source_record_id,sr.catalog_source_id::text,sup.id::text AS permission_id,
            sup.updated_at::text AS permission_updated_at,cs.content_policy AS source_policy,sup.policy AS usage_policy,
            encode(sr.payload_sha256,'hex') AS payload_sha256,cs.updated_at::text AS source_policy_updated_at,'MOVIE_FACT' AS assertion_type
            FROM movie_fact_assertions mf JOIN assertion_provenance ap ON ap.id=mf.provenance_id
              AND ((ap.origin='PROVIDER' AND ap.review_state<>'REJECTED') OR ap.review_state='ACCEPTED'
                OR (ap.origin='DATASET' AND ap.review_state='UNREVIEWED'))
            JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=mf.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,mf.movie_id,'MOVIE_FACT') sup ON sup.policy='PERMITTED'
            WHERE mf.movie_id=%s AND mf.fact_key='RELEASE_DATE' AND mf.valid_to IS NULL AND mf.valid_from<=now()
            ORDER BY mf.valid_from DESC,mf.id LIMIT 1""", (movie_id,))
        if year_rows:
            year_row = year_rows[0]
            inputs.release_year = year_row["value_date"].year
            inputs.add_source(year_row)

        for row in self._taxonomy_rows(movie_id):
            if row["category_key"] == "genre":
                inputs.genres.append(row["display_name"])
            else:
                inputs.taxonomy.setdefault(row["category_key"], []).append((row["display_name"], row["polarity"]))
            inputs.add_source(row)
        for row in self._content_rows(movie_id):
            inputs.content_attributes.append((row["dimension_name"], row["intensity"]))
            inputs.add_source(row)
        for row in self._cast_rows(movie_id, locale):
            inputs.cast.append((row["name"], row["character_name"]))
            inputs.add_source(row)
            inputs.add_source({
                "source_record_id": row["name_source_record_id"],
                "catalog_source_id": row["name_catalog_source_id"],
                "permission_id": row["name_permission_id"],
                "permission_updated_at": row["name_permission_updated_at"],
                "source_policy": row["name_source_policy"],
                "usage_policy": row["name_usage_policy"],
                "source_policy_updated_at": row["name_source_policy_updated_at"],
                "payload_sha256": row["name_payload_sha256"],
                "evidence_record_id": row["name_evidence_record_id"],
                "claim_id": row["name_claim_id"],
                "assertion_type": row["name_assertion_type"],
                "provenance_id": row["name_provenance_id"],
                "origin": row["name_origin"],
                "review_state": row["name_review_state"],
            })
        return SemanticDocumentBuilder(template_version).build(inputs)

    def _rows(self, query: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        with self.connection.cursor() as cur:
            cur.execute(query, params)
            names = [column.name for column in cur.description]
            return [dict(zip(names, row)) for row in cur.fetchall()]

    def _taxonomy_rows(self, movie_id: str) -> list[dict[str, Any]]:
        return self._rows("""WITH permitted_claims AS (
            SELECT mta.id::text AS claim_id,c.category_key,t.display_name,mta.polarity,ap.id::text AS provenance_id,ap.origin,ap.review_state,er.id::text AS evidence_record_id,
              sr.id::text AS source_record_id,sr.catalog_source_id::text,sup.id::text AS permission_id,
              sup.updated_at::text AS permission_updated_at,cs.content_policy AS source_policy,sup.policy AS usage_policy,
              encode(sr.payload_sha256,'hex') AS payload_sha256,cs.updated_at::text AS source_policy_updated_at,NULL::text AS enrichment_permission_id,NULL::text AS enrichment_permission_updated_at,'MOVIE_TAXONOMY' AS assertion_type,
              NULL::text AS source_claim_id,NULL::text AS source_provenance_id,NULL::text AS source_origin,NULL::text AS source_review_state,'MOVIE_TAXONOMY' AS claim_type
            FROM movie_taxonomy_assertions mta JOIN assertion_provenance ap ON ap.id=mta.provenance_id
            JOIN taxonomy_terms t ON t.id=mta.taxonomy_term_id JOIN taxonomy_categories c ON c.id=t.category_id
            JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=mta.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,mta.movie_id,'MOVIE_TAXONOMY') sup ON sup.policy='PERMITTED'
            WHERE mta.movie_id=%s AND mta.valid_to IS NULL AND mta.valid_from<=now()
              AND ((ap.origin='PROVIDER' AND ap.review_state<>'REJECTED')
                OR (ap.origin='DATASET' AND ap.review_state IN ('UNREVIEWED','ACCEPTED')))
            UNION ALL
            SELECT mta.id::text,c.category_key,t.display_name,mta.polarity,ap.id::text,ap.origin,ap.review_state,er.id::text,sr.id::text,sr.catalog_source_id::text,
              sup.id::text,sup.updated_at::text,cs.content_policy,sup.policy,encode(sr.payload_sha256,'hex'),cs.updated_at::text,enrich_sup.id::text,enrich_sup.updated_at::text,'MOVIE_TEXT' AS assertion_type,
              source_text.id::text,tap.id::text,tap.origin,tap.review_state,'MOVIE_TAXONOMY' AS claim_type
            FROM movie_taxonomy_assertions mta JOIN assertion_provenance ap ON ap.id=mta.provenance_id AND ap.review_state='ACCEPTED'
            JOIN enrichment_candidates ec ON ec.provenance_id=ap.id AND ec.status='APPROVED'
            JOIN enrichment_generations eg ON eg.id=ec.generation_id
            JOIN enrichment_candidate_evidence ece ON ece.candidate_id=ec.id
            JOIN movie_text_assertions source_text ON source_text.id=ece.movie_text_assertion_id
            JOIN assertion_provenance tap ON tap.id=source_text.provenance_id
            JOIN evidence_records er ON er.id=tap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=source_text.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,source_text.movie_id,'MOVIE_TEXT') sup ON sup.policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_ENRICHMENT',sr.id,source_text.movie_id,'MOVIE_TEXT') enrich_sup ON enrich_sup.policy='PERMITTED'
            JOIN taxonomy_terms t ON t.id=mta.taxonomy_term_id JOIN taxonomy_categories c ON c.id=t.category_id
            WHERE mta.movie_id=%s AND mta.valid_to IS NULL AND mta.valid_from<=now() AND source_text.text_type='OVERVIEW' AND source_text.valid_to IS NULL AND source_text.valid_from<=now() AND ((tap.origin='PROVIDER' AND tap.review_state<>'REJECTED') OR tap.review_state='ACCEPTED') AND ap.evidence_record_id IS NULL
              AND (eg.permission_snapshots->(source_text.id::text))->>'source_record_id'=sr.id::text
              AND (eg.permission_snapshots->(source_text.id::text))->>'source_payload_sha256'=encode(sr.payload_sha256,'hex')
              AND (eg.permission_snapshots->(source_text.id::text))->>'permission_id'=enrich_sup.id::text
              AND (eg.permission_snapshots->(source_text.id::text))->>'permission_updated_at'=enrich_sup.updated_at::text
        ) SELECT DISTINCT ON (claim_id,source_record_id) * FROM permitted_claims ORDER BY claim_id,source_record_id""", (movie_id, movie_id))

    def _content_rows(self, movie_id: str) -> list[dict[str, Any]]:
        return self._rows("""WITH permitted_claims AS (
            SELECT ca.id::text AS claim_id,cd.display_name AS dimension_name,ca.intensity,ap.id::text AS provenance_id,ap.origin,ap.review_state,er.id::text AS evidence_record_id,
              sr.id::text AS source_record_id,sr.catalog_source_id::text,sup.id::text AS permission_id,
              sup.updated_at::text AS permission_updated_at,cs.content_policy AS source_policy,sup.policy AS usage_policy,
              encode(sr.payload_sha256,'hex') AS payload_sha256,cs.updated_at::text AS source_policy_updated_at,NULL::text AS enrichment_permission_id,NULL::text AS enrichment_permission_updated_at,'MOVIE_CONTENT_ATTRIBUTE' AS assertion_type,
              NULL::text AS source_claim_id,NULL::text AS source_provenance_id,NULL::text AS source_origin,NULL::text AS source_review_state,'MOVIE_CONTENT_ATTRIBUTE' AS claim_type
            FROM content_attribute_assertions ca JOIN assertion_provenance ap ON ap.id=ca.provenance_id AND ap.review_state='ACCEPTED'
            JOIN content_dimensions cd ON cd.id=ca.content_dimension_id
            JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=ca.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,ca.movie_id,'MOVIE_CONTENT_ATTRIBUTE') sup ON sup.policy='PERMITTED'
            WHERE ca.movie_id=%s AND ca.valid_to IS NULL AND ca.valid_from<=now()
            UNION ALL
            SELECT ca.id::text,cd.display_name,ca.intensity,ap.id::text,ap.origin,ap.review_state,er.id::text,sr.id::text,sr.catalog_source_id::text,
              sup.id::text,sup.updated_at::text,cs.content_policy,sup.policy,encode(sr.payload_sha256,'hex'),cs.updated_at::text,enrich_sup.id::text,enrich_sup.updated_at::text,'MOVIE_TEXT' AS assertion_type,
              source_text.id::text,tap.id::text,tap.origin,tap.review_state,'MOVIE_CONTENT_ATTRIBUTE' AS claim_type
            FROM content_attribute_assertions ca JOIN assertion_provenance ap ON ap.id=ca.provenance_id AND ap.review_state='ACCEPTED'
            JOIN enrichment_candidates ec ON ec.provenance_id=ap.id AND ec.status='APPROVED'
            JOIN enrichment_generations eg ON eg.id=ec.generation_id
            JOIN enrichment_candidate_evidence ece ON ece.candidate_id=ec.id
            JOIN movie_text_assertions source_text ON source_text.id=ece.movie_text_assertion_id
            JOIN assertion_provenance tap ON tap.id=source_text.provenance_id
            JOIN evidence_records er ON er.id=tap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=source_text.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,source_text.movie_id,'MOVIE_TEXT') sup ON sup.policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_ENRICHMENT',sr.id,source_text.movie_id,'MOVIE_TEXT') enrich_sup ON enrich_sup.policy='PERMITTED'
            JOIN content_dimensions cd ON cd.id=ca.content_dimension_id
            WHERE ca.movie_id=%s AND ca.valid_to IS NULL AND ca.valid_from<=now() AND source_text.text_type='OVERVIEW' AND source_text.valid_to IS NULL AND source_text.valid_from<=now() AND ((tap.origin='PROVIDER' AND tap.review_state<>'REJECTED') OR tap.review_state='ACCEPTED') AND ap.evidence_record_id IS NULL
              AND (eg.permission_snapshots->(source_text.id::text))->>'source_record_id'=sr.id::text
              AND (eg.permission_snapshots->(source_text.id::text))->>'source_payload_sha256'=encode(sr.payload_sha256,'hex')
              AND (eg.permission_snapshots->(source_text.id::text))->>'permission_id'=enrich_sup.id::text
              AND (eg.permission_snapshots->(source_text.id::text))->>'permission_updated_at'=enrich_sup.updated_at::text
        ) SELECT DISTINCT ON (claim_id,source_record_id) * FROM permitted_claims ORDER BY claim_id,source_record_id""", (movie_id, movie_id))

    def _cast_rows(self, movie_id: str, locale: str) -> list[dict[str, Any]]:
        return self._rows("""SELECT DISTINCT mc.id::text AS claim_id,pn.name,mc.character_name,mc.billing_order,mc.id,pn.id,pn.locale,
            cap.id::text AS provenance_id,cap.origin,cap.review_state,
            er.id::text AS evidence_record_id,sr.id::text AS source_record_id,sr.catalog_source_id::text,
            sup.id::text AS permission_id,sup.updated_at::text AS permission_updated_at,
            cs.content_policy AS source_policy,sup.policy AS usage_policy,encode(sr.payload_sha256,'hex') AS payload_sha256,cs.updated_at::text AS source_policy_updated_at,
            pn.id::text AS name_claim_id,nap.id::text AS name_provenance_id,nap.origin AS name_origin,nap.review_state AS name_review_state,
            ner.id::text AS name_evidence_record_id,nsr.id::text AS name_source_record_id,
            nsr.catalog_source_id::text AS name_catalog_source_id,nsp.id::text AS name_permission_id,
            nsp.updated_at::text AS name_permission_updated_at,ncs.content_policy AS name_source_policy,
            nsp.policy AS name_usage_policy,encode(nsr.payload_sha256,'hex') AS name_payload_sha256,ncs.updated_at::text AS name_source_policy_updated_at,
            'MOVIE_CREDIT' AS assertion_type,'PERSON_NAME' AS name_assertion_type
            FROM movie_credits mc JOIN assertion_provenance cap ON cap.id=mc.provenance_id
            JOIN evidence_records er ON er.id=cap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=mc.movie_id AND msl.source_record_id=sr.id
            JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,mc.movie_id,'MOVIE_CREDIT') sup ON sup.policy='PERMITTED'
            JOIN person_names pn ON pn.person_id=mc.person_id AND pn.name_type='PRIMARY' AND pn.locale IN (%s,'und')
            JOIN assertion_provenance nap ON nap.id=pn.provenance_id
            JOIN evidence_records ner ON ner.id=nap.evidence_record_id JOIN source_records nsr ON nsr.id=ner.source_record_id
            JOIN person_source_links psl ON psl.person_id=pn.person_id AND psl.source_record_id=nsr.id
            JOIN catalog_sources ncs ON ncs.id=nsr.catalog_source_id AND ncs.content_policy='PERMITTED'
            JOIN LATERAL cinesense_effective_usage_permission(ncs.id,'AI_EMBEDDING',nsr.id,mc.movie_id,'PERSON_NAME') nsp ON nsp.policy='PERMITTED'
            WHERE mc.movie_id=%s AND mc.credit_type='CAST' AND mc.valid_to IS NULL AND mc.valid_from<=now() AND pn.valid_to IS NULL AND pn.valid_from<=now()
              AND ((cap.origin='PROVIDER' AND cap.review_state<>'REJECTED') OR cap.review_state='ACCEPTED')
              AND ((nap.origin='PROVIDER' AND nap.review_state<>'REJECTED') OR nap.review_state='ACCEPTED')
            ORDER BY mc.billing_order NULLS LAST,mc.id,pn.id,pn.locale LIMIT 25""", (locale, movie_id))
