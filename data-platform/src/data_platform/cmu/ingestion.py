from __future__ import annotations

from pathlib import Path
import json
import re
from typing import Any

from data_platform.cmu.corpus import CORPUS_URL, LICENSE_URL, README_URL, iter_records, inspect_archive, select_varied
from data_platform.cmu.wikidata import WikidataClient, match_status
from data_platform.database import database_connection
from data_platform.deduplication.scoring import candidate_score
from data_platform.persistence.ingestion_repository import IngestionRepository

ATTRIBUTION = "CMU Movie Summary Corpus by David Bamman, Brendan O'Connor, and Noah Smith; plot summaries extracted from Wikipedia and metadata from Freebase. CineSense modifications: deterministic selection, field normalization and provenance links. CC BY-SA 3.0 US."
SOURCE_SCOPE = {
    "source_license": "CC BY-SA 3.0 US, as stated by the CMU corpus page",
    "license_uri": LICENSE_URL,
    "attribution": ATTRIBUTION,
    "dataset_page": CORPUS_URL,
    "readme": README_URL,
    "processing_scope": "local canonical catalog storage and source provenance only",
    "ai_enrichment_permission": "not granted",
    "ai_embedding_permission": "not granted",
}


def prepare_corpus(archive: Path, data_dir: Path, limit: int = 50) -> tuple[list[Any], dict[str, Any]]:
    inspected = inspect_archive(archive, data_dir)
    files = inspected["files"]
    metadata = data_dir / "movie.metadata.tsv"
    summaries = data_dir / "plot_summaries.txt"
    records = select_varied(iter_records(metadata, summaries,
                           files["movie.metadata.tsv"]["sha256"],
                           files["plot_summaries.txt"]["sha256"], inspected["archive_sha256"]), limit)
    inspected["selected_records"] = len(records)
    inspected["unique_selected_wikipedia_ids"] = len({item.wiki_id for item in records})
    inspected["selection"] = "stable round-robin by decade and first genre; seed=cinesense-cmu-v1"
    return records, inspected


def _internal_duplicate(records: list[Any], movie: Any) -> bool:
    year = movie.release_date.year if movie.release_date else None
    for other in records:
        other_year = other.release_date.year if other.release_date else None
        score, signals = candidate_score(movie.title, year, other.title, other_year)
        if score >= 0.62 and signals["title_similarity"] >= 0.65:
            return True
    return False


def resolve_wikidata(prepared: list[tuple[Any, Any]]) -> tuple[dict[str, list[Any]], dict[str, Any]]:
    freebase_to_record = {record.freebase_id: (record, movie) for record, movie in prepared if record.freebase_id}
    client = WikidataClient()
    try:
        matches = client.exact_freebase_matches(list(freebase_to_record))
    except Exception:
        raise RuntimeError("Wikidata exact-ID lookup failed; no catalog write should proceed.") from None
    finally:
        client.close()
    items = []
    counts = {"queried": True, "freebase_ids": len(matches), "matches": 0, "ambiguous": 0, "unmatched": 0, "items": items}
    for freebase_id, rows in matches.items():
        status = match_status(rows)
        record, _movie = freebase_to_record[freebase_id]
        item: dict[str, Any] = {"freebase_id": freebase_id, "title": record.title, "status": status}
        if status == "MATCHED":
            item["qid"] = rows[0].qid
            item["statements"] = [{"statement": row.statement_uri, "reference": row.reference_uri} for row in rows]
            counts["matches"] += 1
        elif status == "AMBIGUOUS":
            item["candidates"] = [{"qid": row.qid, "statement": row.statement_uri, "reference": row.reference_uri} for row in rows]
            counts["ambiguous"] += 1
        else:
            counts["unmatched"] += 1
        items.append(item)
    return matches, counts


def _load_distinct_manifest(path: str | None, archive_sha256: str, records: list[Any]) -> dict[str, dict[str, Any]]:
    if not path:
        return {}
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("archive_sha256") != archive_sha256:
        raise ValueError("Reviewed-distinct manifest archive fingerprint does not match the CMU archive.")
    if payload.get("decision_basis") != "exact_freebase_to_unique_wikidata_qid_and_distinct_existing_qid":
        raise ValueError("Reviewed-distinct manifest is missing its exact-ID decision basis.")
    selected = {record.wiki_id: record for record in records}
    decisions: dict[str, dict[str, Any]] = {}
    for item in payload.get("decisions", []):
        wiki_id = str(item.get("wikipedia_id", ""))
        record = selected.get(wiki_id)
        if not record or not record.freebase_id or item.get("freebase_id") != record.freebase_id:
            raise ValueError(f"Reviewed-distinct decision {wiki_id!r} is not an exact record in this selection.")
        for key in ("wikidata_qid", "candidate_qid"):
            if not re.fullmatch(r"Q[1-9][0-9]*", str(item.get(key, ""))):
                raise ValueError(f"Reviewed-distinct decision {wiki_id!r} has an invalid {key}.")
        if item["wikidata_qid"] == item["candidate_qid"] or not str(item.get("rationale", "")).strip():
            raise ValueError(f"Reviewed-distinct decision {wiki_id!r} lacks distinct exact identities or rationale.")
        if wiki_id in decisions:
            raise ValueError(f"Reviewed-distinct decision {wiki_id!r} is duplicated.")
        decisions[wiki_id] = item
    return decisions


def _verify_distinct_candidate(connection: Any, preview: dict[str, Any], decision: dict[str, Any], exact_matches: dict[str, list[Any]], freebase_id: str) -> str:
    rows = exact_matches.get(freebase_id, [])
    unique_qids = {row.qid for row in rows}
    if len(unique_qids) != 1 or next(iter(unique_qids)) != decision["wikidata_qid"]:
        raise ValueError("Reviewed-distinct record does not have the declared unique exact Wikidata match.")
    with connection.cursor() as cur:
        cur.execute("""SELECT DISTINCT mei.movie_id::text
            FROM movie_external_identifiers mei
            JOIN assertion_provenance ap ON ap.id=mei.provenance_id
            JOIN evidence_records er ON er.id=ap.evidence_record_id
            JOIN source_records sr ON sr.id=er.source_record_id
            JOIN movie_source_links msl ON msl.movie_id=mei.movie_id AND msl.source_record_id=sr.id
            JOIN movie_titles mt ON mt.movie_id=mei.movie_id AND mt.title_type='PRIMARY' AND mt.valid_to IS NULL AND mt.valid_from<=now()
            WHERE mei.identifier_type='wikidata' AND mei.external_id=%s AND mt.title=%s
              AND sr.external_id=mei.external_id
              AND (%s::integer IS NULL OR EXISTS (SELECT 1 FROM movie_fact_assertions f WHERE f.movie_id=mei.movie_id
                   AND f.fact_key='RELEASE_DATE' AND f.valid_to IS NULL AND f.valid_from<=now()
                   AND extract(year from f.value_date)::integer=%s))""",
            (decision["candidate_qid"], decision["candidate_title"], decision.get("candidate_release_year"), decision.get("candidate_release_year")))
        candidate_ids = [row[0] for row in cur.fetchall()]
    if len(candidate_ids) != 1:
        raise ValueError("Declared existing candidate QID/title/year does not resolve to one current canonical movie.")
    candidate_id = candidate_ids[0]
    duplicate_ids = {row["movie_id"] for row in preview.get("duplicate_candidates", [])}
    if candidate_id not in duplicate_ids:
        raise ValueError("Declared exact-ID candidate is not one of the repository's current duplicate candidates.")
    if len(duplicate_ids) != 1:
        raise ValueError("More than one fuzzy candidate exists; the reviewed-distinct decision is insufficient.")
    return candidate_id


def run_cmu_ingestion(args: Any) -> dict[str, Any]:
    archive = Path(args.archive).resolve()
    data_dir = Path(args.data_dir).resolve()
    records, inspection = prepare_corpus(archive, data_dir, args.limit)
    archive_sha256 = str(inspection["archive_sha256"])
    decisions = _load_distinct_manifest(getattr(args, "reviewed_distinct_manifest", None), archive_sha256, records)
    readme = archive.parent / "README.txt"
    if readme.is_file():
        from data_platform.cmu.corpus import _sha_file
        readme_sha256 = _sha_file(readme)
    else:
        readme_sha256 = None
    prepared: list[tuple[Any, Any]] = []
    duplicates = []
    for record in records:
        movie = record.normalized()
        if _internal_duplicate([prior for prior, _ in prepared], movie) and record.wiki_id not in decisions:
            duplicates.append({"wikipedia_id": record.wiki_id, "reason": "possible duplicate title/year; human review required"})
            continue
        prepared.append((record, movie))

    wikidata_matches: dict[str, list[Any]] = {}
    wiki_results: dict[str, Any] = {"queried": False, "matches": 0, "ambiguous": 0, "unmatched": 0}
    if args.wikidata or decisions:
        wikidata_matches, wiki_results = resolve_wikidata(prepared)

    for record, movie in prepared:
        decision = decisions.get(record.wiki_id)
        if decision and (match_status(wikidata_matches.get(record.freebase_id or "", [])) != "MATCHED" or
                         wikidata_matches[record.freebase_id][0].qid != decision["wikidata_qid"]):
            raise ValueError(f"Reviewed-distinct record {record.wiki_id} no longer matches its reviewed exact QID.")

    if args.offline:
        return {"provider": "cmu", "operation": "ingest", "mode": "offline-dry-run",
                "archive_sha256": archive_sha256, "readme_sha256": readme_sha256,
                "selected": len(records), "eligible_after_local_duplicate_screen": len(prepared),
                "duplicate_review_candidates": duplicates,
                "records": [{"wikipedia_id": record.wiki_id, "title": movie.title,
                             "release_year": movie.release_date.year if movie.release_date else None,
                             "genre_count": len(movie.genres), "overview_sha256": movie.overview_payload_sha256,
                             "overview_characters": len(movie.overview or ""), "database_check": "NOT RUN"}
                            for record, movie in prepared],
                "writes": 0, "database_check": "NOT RUN; offline mode", "ai_permissions_added": 0,
                "wikidata_reconciliation": wiki_results}

    try:
        connection = database_connection()
    except Exception:
        raise RuntimeError("Database connection failed; no catalog data was written. Provide a usable CINESENSE_DATABASE_URL in the current PowerShell session, then retry.") from None
    try:
        repo = IngestionRepository(connection)
        if not args.execute:
            previews = []
            for record, movie in prepared:
                preview = repo.preview_movie(movie)
                decision = decisions.get(record.wiki_id)
                distinct_candidate_id = _verify_distinct_candidate(connection, preview, decision, wikidata_matches, record.freebase_id) if decision else None
                previews.append({"wikipedia_id": record.wiki_id, "title": movie.title,
                                 "overview_sha256": movie.overview_payload_sha256,
                                 "overview_characters": len(movie.overview or ""),
                                 "reviewed_distinct_candidate_id": distinct_candidate_id, **preview})
            return {"provider": "cmu", "operation": "ingest", "mode": "dry-run", "archive_sha256": archive_sha256,
                "readme_sha256": readme_sha256,
                    "selected": len(records), "eligible_after_local_duplicate_screen": len(prepared),
                    "duplicate_review_candidates": duplicates, "records": previews,
                    "writes": 0, "ai_permissions_added": 0,
                    "wikidata_reconciliation": wiki_results}

        with connection.transaction():
            source_id = repo.ensure_cmu_source()
            resumed_counts = None
            if args.resume:
                with connection.cursor() as cur:
                    cur.execute("""SELECT id::text,records_inserted,records_updated,records_skipped,records_failed
                        FROM ingestion_runs WHERE catalog_source_id=%s AND job_type='DATASET_IMPORT'
                          AND status='RUNNING' AND requested_scope->>'archive_sha256'=%s
                        ORDER BY started_at DESC,id DESC LIMIT 1 FOR UPDATE""",
                        (source_id, archive_sha256))
                    running_run = cur.fetchone()
                if running_run:
                    run_id = running_run[0]
                    resumed_counts = tuple(int(value) for value in running_run[1:])
                else:
                    run_id = repo.create_run(source_id, "DATASET_IMPORT", {**SOURCE_SCOPE, "archive_sha256": archive_sha256,
                        "readme_sha256": readme_sha256, "records_selected": len(records), "limit": args.limit,
                        "dataset_readme_url": README_URL})
            else:
                run_id = repo.create_run(source_id, "DATASET_IMPORT", {**SOURCE_SCOPE, "archive_sha256": archive_sha256,
                    "readme_sha256": readme_sha256, "records_selected": len(records), "limit": args.limit,
                    "dataset_readme_url": README_URL})
        inserted, updated, skipped, failed = resumed_counts or (0, 0, 0, 0)
        job_key = f"cmu-initial-catalog-v1:{archive_sha256}"
        start_index = 0
        if args.resume:
            with connection.transaction():
                with connection.cursor() as cur:
                    cur.execute("SELECT cursor_state->>'page' FROM ingestion_checkpoints WHERE catalog_source_id=%s AND job_key=%s", (source_id, job_key))
                    row = cur.fetchone()
                    if row and row[0]:
                        start_index = int(row[0])
        for index, (record, movie) in enumerate(prepared[start_index:], start=start_index):
            try:
                # Keep preview reads inside the same top-level transaction as the
                # record writes and checkpoint. Otherwise a SELECT opens an
                # implicit transaction and this block becomes only a savepoint.
                with connection.transaction():
                    preview = repo.preview_movie(movie)
                    decision = decisions.get(record.wiki_id)
                    distinct_candidate_id = (_verify_distinct_candidate(connection, preview, decision,
                        wikidata_matches, record.freebase_id) if decision else None)
                    match_args = {}
                    if preview["would"] == "link":
                        locator = f"exact external identifier {preview['match_identifier_type']}={preview['match_identifier_value']}"
                        match_args = {"matched_movie_id": preview["existing_movie_id"],
                                      "match_identifier_type": preview["match_identifier_type"],
                                      "match_identifier_value": preview["match_identifier_value"], "match_locator": locator}
                    elif preview["would"] in {"update", "skip"}:
                        if preview["would"] == "update":
                            match_args = {"matched_movie_id": preview["existing_movie_id"]}
                        else:
                            match_args = None
                    elif preview["would"] == "identity_conflict":
                        raise ValueError("Incoming external identifiers point to different canonical movies; human review required.")
                    elif preview["duplicate_candidates"] and not decision:
                        raise ValueError("Potential canonical match requires human identity review; title-only merging is disabled.")
                    else:
                        match_args = {}
                    # Movie/source/assertion persistence and the corresponding
                    # cursor advance commit together, including preview reads.
                    if match_args is None:
                        outcome = "skipped"
                    else:
                        outcome = repo.ingest_movie(source_id, movie, **match_args)
                    if distinct_candidate_id:
                        with connection.cursor() as cur:
                            cur.execute("""SELECT sr.id FROM source_records sr WHERE sr.catalog_source_id=%s
                                AND sr.entity_type='MOVIE' AND sr.external_id=%s""", (source_id, movie.provider_movie_id))
                            incoming_source_id = cur.fetchone()[0]
                            cur.execute("""UPDATE identity_match_candidates SET review_status='DISMISSED',reviewed_at=now(),
                                match_signals=match_signals || jsonb_build_object('identity_resolution',%s::jsonb)
                                WHERE incoming_source_record_id=%s AND candidate_movie_id=%s""",
                                (json.dumps({"decision_basis":"distinct exact source identities", "incoming_wikidata_qid":decision["wikidata_qid"],
                                    "candidate_wikidata_qid":decision["candidate_qid"], "rationale":decision["rationale"]}), incoming_source_id, distinct_candidate_id))
                            if cur.rowcount != 1:
                                raise ValueError("The exact reviewed identity candidate was not recorded; transaction will roll back.")
                    repo.save_checkpoint(source_id, job_key, index + 1, run_id, record.wiki_id)
                    repo.add_quality_metrics(run_id, {"records_accepted": int(outcome == "inserted"),
                        "records_updated": int(outcome == "updated"), "records_skipped": int(outcome == "skipped")})
                    connection.execute("UPDATE ingestion_runs SET pages_processed=pages_processed+1,records_discovered=records_discovered+1,records_inserted=records_inserted+%s,records_updated=records_updated+%s,records_skipped=records_skipped+%s WHERE id=%s",
                                       (int(outcome == "inserted"), int(outcome == "updated"), int(outcome == "skipped"), run_id))
                    connection.execute("UPDATE ingestion_failures SET status='RESOLVED',resolved_at=now(),attempt_count=attempt_count+1 WHERE catalog_source_id=%s AND provider_external_id=%s AND status='OPEN'",
                                       (source_id, record.wiki_id))
                inserted += outcome == "inserted"
                updated += outcome == "updated"
                skipped += outcome == "skipped"
            except Exception as exc:
                failed += 1
                with connection.transaction():
                    connection.execute("INSERT INTO ingestion_failures(run_id,catalog_source_id,provider_external_id,processing_stage,failure_category,error_summary,retryable) VALUES (%s,%s,%s,'dataset-import','VALIDATION',%s,false)",
                                       (run_id, source_id, record.wiki_id, type(exc).__name__))
                    connection.execute("UPDATE ingestion_runs SET records_failed=records_failed+1 WHERE id=%s", (run_id,))
                # Leave the checkpoint before this record so --resume retries this exact record first.
                break
        with connection.transaction():
            repo.finish_run(run_id, status="PARTIAL" if failed else "COMPLETED", pages=len(prepared),
                            discovered=len(prepared), inserted=inserted, updated=updated, skipped=skipped,
                            failed=failed, failure_summary="One or more dataset rows failed; see ingestion_failures." if failed else None)

        # Persist unique exact matches only after the catalog source records exist.
        wikidata_source = None
        for freebase_id, rows in wikidata_matches.items():
            if match_status(rows) != "MATCHED":
                continue
            record = next(record for record, _movie in prepared if record.freebase_id == freebase_id)
            # Include the lookup in the transaction so it cannot leave an
            # implicit outer transaction that would roll back source evidence.
            with connection.transaction():
                with connection.cursor() as cur:
                    cur.execute("SELECT movie_id::text FROM movie_source_links msl JOIN source_records sr ON sr.id=msl.source_record_id JOIN catalog_sources cs ON cs.id=sr.catalog_source_id WHERE cs.source_key='cmu-movie-summary-corpus' AND sr.external_id=%s", (record.wiki_id,))
                    found = cur.fetchone()
                if found:
                    if wikidata_source is None:
                        wikidata_source = repo.ensure_wikidata_source()
                    distinct_evidence = sorted({(item.statement_uri, item.reference_uri) for item in rows})
                    repo.attach_wikidata_matches(wikidata_source, found[0], freebase_id, rows[0].qid, distinct_evidence)
        return {"provider": "cmu", "operation": "ingest", "mode": "execute", "archive_sha256": archive_sha256,
                "readme_sha256": readme_sha256,
                "selected": len(records), "eligible_after_local_duplicate_screen": len(prepared),
                "duplicate_review_candidates": duplicates, "inserted": inserted, "updated": updated,
                "skipped": skipped, "failed": failed, "run_id": run_id,
                "wikidata_reconciliation": wiki_results, "ai_permissions_added": 0,
                "source_scope": SOURCE_SCOPE}
    finally:
        connection.close()
