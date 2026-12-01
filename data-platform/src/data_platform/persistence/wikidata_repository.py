from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from data_platform.cmu.wikidata import WikidataMovieClaim
from data_platform.deduplication.scoring import normalize_search_text
from data_platform.persistence.ingestion_repository import IngestionRepository


class WikidataAssertionRepository:
    """Persist exact-QID sourced claims without conflating them with AI output."""

    def __init__(self, connection: Connection[Any]):
        self.connection = connection
        self.ingestion = IngestionRepository(connection)

    def exact_movie(self, qid: str) -> dict[str, str] | None:
        if not re.fullmatch(r"Q[1-9][0-9]*", qid):
            raise ValueError("Wikidata QID is invalid.")
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT mei.movie_id::text,sr.id::text AS source_record_id,cs.id::text AS source_id
                FROM movie_external_identifiers mei
                JOIN assertion_provenance ap ON ap.id=mei.provenance_id
                JOIN evidence_records er ON er.id=ap.evidence_record_id
                JOIN source_records sr ON sr.id=er.source_record_id
                JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.source_key='wikidata'
                JOIN movie_source_links msl ON msl.movie_id=mei.movie_id AND msl.source_record_id=sr.id
                WHERE mei.identifier_type='wikidata' AND mei.external_id=%s""", (qid,))
            rows = cur.fetchall()
        if len(rows) > 1:
            raise ValueError("Wikidata QID resolves to multiple source-linked movies; human review is required.")
        return dict(rows[0]) if rows else None

    def persist_movie_claims(self, qid: str, claims: list[WikidataMovieClaim], modified_at: str | None) -> dict[str, int | bool]:
        match = self.exact_movie(qid)
        if match is None:
            raise ValueError("Structured claims require an exact, source-linked Wikidata QID.")
        movie_id, source_record = match["movie_id"], match["source_record_id"]
        normalized_claims = sorted(claims, key=lambda c: (c.property_id, c.value_qid or "", c.value, c.statement_uri, c.reference_uris))
        snapshot = json.dumps({"qid": qid, "modified_at": modified_at,
            "claims": [{"property_id": c.property_id, "value": c.value, "value_qid": c.value_qid,
                "value_label": c.value_label, "statement_uri": c.statement_uri,
                "reference_uris": c.reference_uris, "time_precision": c.time_precision,
                "iso_code": c.iso_code, "quantity_amount": c.quantity_amount,
                "quantity_unit": c.quantity_unit} for c in normalized_claims]},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(snapshot.encode("utf-8")).digest()
        with self.connection.cursor() as cur:
            cur.execute("SELECT payload_sha256 FROM source_records WHERE id=%s FOR UPDATE", (source_record,))
            previous = cur.fetchone()
            if previous is None:
                raise ValueError("Exact Wikidata source record disappeared during claim persistence.")
            if previous[0] is not None and bytes(previous[0]) == digest:
                return {"unchanged": True, "release_dates": 0, "languages": 0, "runtimes": 0,
                        "countries": 0, "genres": 0, "directors": 0, "cast_skipped": 0,
                        "unsupported_dates": 0, "unsupported_values": 0}
            cur.execute("UPDATE source_records SET source_revision=%s,payload_sha256=%s,retrieved_at=now() WHERE id=%s",
                        (modified_at or digest.hex(), digest, source_record))
            self._close_prior_movie_assertions(movie_id, source_record)

        counts = {"release_dates": 0, "languages": 0, "runtimes": 0, "countries": 0,
                  "genres": 0, "directors": 0, "cast_skipped": 0,
                  "unsupported_dates": 0, "unsupported_values": 0}
        for claim in normalized_claims:
            provenance = self._claim_provenance(source_record, claim, digest.hex())
            if claim.property_id == "P577":
                parsed = self._exact_date(claim)
                if parsed is None:
                    counts["unsupported_dates"] += 1
                    continue
                self.connection.execute("""INSERT INTO movie_fact_assertions(movie_id,fact_key,value_date,provenance_id)
                    VALUES (%s,'RELEASE_DATE',%s,%s) ON CONFLICT(movie_id,fact_key,provenance_id) DO NOTHING""",
                    (movie_id, parsed, provenance))
                counts["release_dates"] += 1
            elif claim.property_id == "P364" and claim.iso_code and re.fullmatch(r"[a-z]{2,3}", claim.iso_code):
                self.connection.execute("""INSERT INTO movie_fact_assertions(movie_id,fact_key,value_text,provenance_id)
                    VALUES (%s,'ORIGINAL_LANGUAGE',%s,%s) ON CONFLICT(movie_id,fact_key,provenance_id) DO NOTHING""",
                    (movie_id, claim.iso_code, provenance))
                counts["languages"] += 1
            elif claim.property_id == "P2047":
                minutes = self._runtime_minutes(claim)
                if minutes is None:
                    counts["unsupported_values"] += 1
                    continue
                self.connection.execute("""INSERT INTO movie_fact_assertions(movie_id,fact_key,value_integer,provenance_id)
                    VALUES (%s,'RUNTIME_MINUTES',%s,%s) ON CONFLICT(movie_id,fact_key,provenance_id) DO NOTHING""",
                    (movie_id, minutes, provenance))
                counts["runtimes"] += 1
            elif claim.property_id == "P495" and claim.iso_code and re.fullmatch(r"[A-Z]{2}", claim.iso_code):
                self.connection.execute("""INSERT INTO movie_production_countries(movie_id,country_code,provenance_id)
                    VALUES (%s,%s,%s) ON CONFLICT(movie_id,country_code,provenance_id) DO NOTHING""",
                    (movie_id, claim.iso_code, provenance))
                counts["countries"] += 1
            elif claim.property_id == "P136" and claim.value_qid and claim.value_label:
                category = self.connection.execute("SELECT id FROM taxonomy_categories WHERE category_key='genre'").fetchone()
                if category is None:
                    counts["unsupported_values"] += 1
                    continue
                term_id = self.connection.execute("""INSERT INTO taxonomy_terms(category_id,term_key,display_name)
                    VALUES (%s,%s,%s) ON CONFLICT(category_id,term_key) DO UPDATE SET term_key=excluded.term_key
                    RETURNING id""", (category[0], f"wikidata-{claim.value_qid.lower()}", claim.value_label)).fetchone()[0]
                self.connection.execute("""INSERT INTO movie_taxonomy_assertions(movie_id,taxonomy_term_id,provenance_id)
                    VALUES (%s,%s,%s) ON CONFLICT(movie_id,taxonomy_term_id,provenance_id) DO NOTHING""",
                    (movie_id, term_id, provenance))
                counts["genres"] += 1
            elif claim.property_id == "P57" and claim.value_qid and claim.value_label:
                person_id, person_source = self._person(claim.value_qid, claim.value_label)
                self.connection.execute("""INSERT INTO movie_credits(movie_id,person_id,credit_type,job,provenance_id)
                    VALUES (%s,%s,'CREW','Director',%s)
                    ON CONFLICT DO NOTHING""", (movie_id, person_id, provenance))
                counts["directors"] += 1
            elif claim.property_id == "P161":
                # The current movie_credits contract requires a character name for
                # CAST rows. Do not invent one when Wikidata supplies only a person.
                counts["cast_skipped"] += 1
            else:
                counts["unsupported_values"] += 1
        return {"unchanged": False, **counts}

    def _claim_provenance(self, source_record: str, claim: WikidataMovieClaim, snapshot_hash: str) -> str:
        refs = ",".join(sorted(set(claim.reference_uris))) or "none"
        value_hash = hashlib.sha256(claim.value.encode("utf-8")).hexdigest()
        locator = (f"property={claim.property_id};statement={claim.statement_uri};references={refs};"
                   f"value_sha256={value_hash};entity_snapshot_sha256={snapshot_hash}")
        return self.ingestion._provenance(source_record, f"wikidata.{claim.property_id}", snapshot_hash,
                                          locator, origin="DATASET")

    def _close_prior_movie_assertions(self, movie_id: str, source_record: str) -> None:
        for table in ("movie_fact_assertions", "movie_taxonomy_assertions", "movie_production_countries", "movie_credits"):
            self.connection.execute(f"""UPDATE {table} SET valid_to=greatest(clock_timestamp(),valid_from+interval '1 microsecond')
                WHERE movie_id=%s AND valid_to IS NULL AND provenance_id IN
                (SELECT ap.id FROM assertion_provenance ap JOIN evidence_records er ON er.id=ap.evidence_record_id
                 WHERE er.source_record_id=%s)""", (movie_id, source_record))

    def _person(self, qid: str, name: str) -> tuple[str, str]:
        payload = json.dumps({"qid": qid, "name": name}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode("utf-8")).digest()
        with self.connection.cursor(row_factory=dict_row) as cur:
            cur.execute("""SELECT id::text FROM source_records WHERE catalog_source_id=(SELECT id FROM catalog_sources
                WHERE source_key='wikidata') AND entity_type='PERSON' AND external_id=%s FOR UPDATE""", (qid,))
            row = cur.fetchone()
            if row:
                person_source = row["id"]
                cur.execute("SELECT payload_sha256 FROM source_records WHERE id=%s", (person_source,))
                old_hash = cur.fetchone()["payload_sha256"]
                if old_hash is None or bytes(old_hash) != digest:
                    cur.execute("UPDATE source_records SET payload_sha256=%s,source_revision=%s,retrieved_at=now() WHERE id=%s",
                                (digest, digest.hex(), person_source))
                cur.execute("SELECT person_id::text FROM person_source_links WHERE source_record_id=%s", (person_source,))
                linked = cur.fetchone()
                person_id = linked["person_id"] if linked else None
            else:
                cur.execute("""INSERT INTO source_records(catalog_source_id,entity_type,external_id,source_uri,source_revision,payload_sha256)
                    VALUES ((SELECT id FROM catalog_sources WHERE source_key='wikidata'),'PERSON',%s,%s,%s,%s) RETURNING id::text""",
                    (qid, f"https://www.wikidata.org/entity/{qid}", digest.hex(), digest))
                person_source = cur.fetchone()["id"]
                person_id = None
            if person_id is None:
                cur.execute("INSERT INTO people DEFAULT VALUES RETURNING id::text")
                person_id = cur.fetchone()["id"]
            name_prov = self.ingestion._provenance(person_source, "person.name.wikidata", digest.hex(),
                f"entity={qid};label_sha256={hashlib.sha256(name.encode('utf-8')).hexdigest()}", origin="DATASET")
            normalized = normalize_search_text(name).lower()
            cur.execute("SELECT id FROM person_names WHERE person_id=%s AND locale='en' AND name_type='PRIMARY' FOR UPDATE",
                        (person_id,))
            existing_name = cur.fetchone()
            if existing_name:
                cur.execute("UPDATE person_names SET name=%s,normalized_name=%s,provenance_id=%s WHERE id=%s",
                            (name, normalized, name_prov, existing_name["id"]))
            else:
                cur.execute("""INSERT INTO person_names(person_id,name,normalized_name,locale,name_type,provenance_id)
                    VALUES (%s,%s,%s,'en','PRIMARY',%s)""", (person_id, name, normalized, name_prov))
            cur.execute("""INSERT INTO person_source_links(source_record_id,person_id,linked_by_provenance_id)
                VALUES (%s,%s,%s) ON CONFLICT(source_record_id) DO NOTHING""", (person_source, person_id, name_prov))
            return person_id, person_source

    @staticmethod
    def _exact_date(claim: WikidataMovieClaim) -> date | None:
        if claim.time_precision != 11:
            return None
        match = re.match(r"^[+-]?(\d{4}-\d{2}-\d{2})", claim.value)
        if not match:
            return None
        try:
            return date.fromisoformat(match.group(1))
        except ValueError:
            return None

    @staticmethod
    def _runtime_minutes(claim: WikidataMovieClaim) -> int | None:
        if not claim.quantity_amount or not claim.quantity_unit:
            return None
        unit = claim.quantity_unit.rstrip("/").rsplit("/", 1)[-1]
        try:
            amount = Decimal(claim.quantity_amount)
            if unit == "Q7727":  # minute
                minutes = amount
            elif unit == "Q11574":  # second
                minutes = amount / Decimal(60)
            else:
                return None
            rounded = int(minutes.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            return rounded if 1 <= rounded <= 1440 else None
        except (InvalidOperation, ValueError):
            return None
