from __future__ import annotations

import argparse
import json
import os
import sys

from data_platform.normalization.tmdb import NormalizationError, normalize_movie
from data_platform.policy import PolicyError, require_provider_access, require_persistence
from data_platform.providers.tmdb.client import TmdbConfig, TmdbProvider
from data_platform.database import database_connection
from data_platform.persistence.ingestion_repository import IngestionRepository
from data_platform.persistence.review_repository import AssertionReviewRepository, PermissionDecisionRepository
from data_platform.persistence.wikidata_repository import WikidataAssertionRepository
from data_platform.cmu.wikidata import WikidataClient
from data_platform.enrichment.providers import ModelSettings, TransformersProvider
from data_platform.enrichment.service import EnrichmentRepository, evaluation_report
from data_platform.embeddings.config import EmbeddingSettings
from data_platform.embeddings.pipeline import EmbeddingIndexPipeline
from data_platform.embeddings.providers import TransformersEmbeddingProvider
from data_platform.embeddings.repository import EmbeddingRepository
from data_platform.retrieval.contracts import RetrievalRequest
from data_platform.retrieval.evaluation import evaluate_file
from data_platform.retrieval.service import RetrievalService
from data_platform.cmu.ingestion import run_cmu_ingestion


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="cinesense-data", description="Bounded CineSense movie catalog ingestion")
    commands = root.add_subparsers(dest="provider", required=True)
    cmu = commands.add_parser("cmu", help="Import a bounded, attributed selection from the CMU Movie Summary Corpus")
    cmu_ops = cmu.add_subparsers(dest="cmu_operation", required=True)
    cmu_ingest = cmu_ops.add_parser("ingest", help="Inspect or explicitly persist a reproducible CMU catalog selection")
    cmu_ingest.add_argument("--archive", required=True, help="Official MovieSummaries.tar.gz path")
    cmu_ingest.add_argument("--data-dir", default="data-platform/.cache/cmu_movie_summary_corpus/extracted")
    cmu_ingest.add_argument("--limit", type=int, default=50)
    cmu_ingest.add_argument("--execute", action="store_true", help="Persist the bounded selection; default is read-only dry-run")
    cmu_ingest.add_argument("--offline", action="store_true", help="Run local-only dry-run without any database connection")
    cmu_ingest.add_argument("--resume", action="store_true", help="Resume from the dataset checkpoint for this archive hash")
    cmu_ingest.add_argument("--wikidata", action="store_true", help="Resolve exact Freebase IDs to Wikidata QIDs")
    cmu_ingest.add_argument("--reviewed-distinct-manifest", help="Apply only explicit exact-ID decisions for selected title-similarity candidates")
    wikidata = commands.add_parser("wikidata", help="Import source-backed Wikidata movie claims by exact linked QID")
    wikidata_ops = wikidata.add_subparsers(dest="wikidata_operation", required=True)
    wikidata_enrich = wikidata_ops.add_parser("enrich", help="Inspect or persist supported structured claims")
    wikidata_enrich.add_argument("--limit", type=int, default=50)
    wikidata_enrich.add_argument("--offset", type=int, default=0)
    wikidata_enrich.add_argument("--execute", action="store_true", help="Persist claims; default is read-only")
    wikidata_enrich.add_argument("--resume", action="store_true", help="Resume this bounded QID page after interruption")
    tmdb = commands.add_parser("tmdb", help="Use The Movie Database API")
    operations = tmdb.add_subparsers(dest="operation", required=True)
    for name in ("discover", "search"):
        command = operations.add_parser(name)
        command.add_argument("--limit", type=int, default=20)
        command.add_argument("--page", type=int, default=1)
        command.add_argument("--language", default="en-US")
        if name == "search":
            command.add_argument("--query", required=True)
        command.add_argument("--execute", action="store_true", help="Persist records after the source-policy gate passes")
        command.add_argument("--dry-run", action="store_true", help="Explicitly select read-only planning mode (the default)")
    genres = operations.add_parser("genres")
    genres.add_argument("--language", default="en")
    genres.add_argument("--execute", action="store_true")
    genres.add_argument("--dry-run", action="store_true")
    retry = operations.add_parser("retry-failures")
    retry.add_argument("--limit", type=int, default=20)
    retry.add_argument("--execute", action="store_true")
    retry.add_argument("--dry-run", action="store_true")
    enrich = commands.add_parser("enrich", help="Generate evidence-linked movie annotation candidates")
    enrichment_ops = enrich.add_subparsers(dest="enrichment_operation", required=True)
    inspect = enrichment_ops.add_parser("inspect", help="Inspect evidence eligibility and prior generations")
    inspect.add_argument("--movie-id", required=True)
    enrichment_run = enrichment_ops.add_parser("run", help="Plan or explicitly execute metadata enrichment")
    enrichment_run.add_argument("--limit", type=int, default=20)
    run_mode = enrichment_run.add_mutually_exclusive_group(required=True)
    run_mode.add_argument("--dry-run", action="store_true")
    run_mode.add_argument("--execute", action="store_true")
    candidates = enrichment_ops.add_parser("candidates", help="List reviewable annotation candidates")
    candidates.add_argument("--status", choices=("PENDING_REVIEW", "NEEDS_MAPPING", "APPROVED", "REJECTED", "ALL"), default="PENDING_REVIEW")
    candidates.add_argument("--limit", type=int, default=50)
    review = enrichment_ops.add_parser("review", help="Approve or reject a candidate with an audit record")
    review.add_argument("decision", choices=("approve", "reject"))
    review.add_argument("--candidate-id", required=True)
    review.add_argument("--reviewer", required=True)
    review.add_argument("--rationale")
    evaluate = enrichment_ops.add_parser("evaluate", help="Report metrics from an explicitly human-judged JSONL file")
    evaluate.add_argument("--labels", required=True)
    assertions = commands.add_parser("assertions", help="Review evidence-linked imported catalog assertions")
    assertion_ops = assertions.add_subparsers(dest="assertion_operation", required=True)
    pending = assertion_ops.add_parser("pending", help="List pending imported assertions")
    pending.add_argument("--source")
    pending.add_argument("--assertion-type", choices=("MOVIE_TITLE", "MOVIE_TEXT", "MOVIE_TAXONOMY"))
    pending.add_argument("--limit", type=int, default=25)
    pending.add_argument("--offset", type=int, default=0)
    inspect_assertion = assertion_ops.add_parser("inspect", help="Inspect assertion, evidence and source provenance")
    inspect_assertion.add_argument("--assertion-id", required=True)
    review_assertion = assertion_ops.add_parser("review", help="Record one explicit assertion decision")
    review_assertion.add_argument("--assertion-id", required=True)
    review_assertion.add_argument("--decision", required=True, choices=("ACCEPT", "REJECT", "NEEDS_REVIEW"))
    review_assertion.add_argument("--reviewer", required=True)
    review_assertion.add_argument("--rationale", required=True)
    history_assertion = assertion_ops.add_parser("history", help="Show append-only review history")
    history_assertion.add_argument("--assertion-id", required=True)
    assertion_ops.add_parser("summary", help="Summarize assertion review states by source, type and state")
    permissions = commands.add_parser("permissions", help="Record auditable, independently scoped AI-use decisions")
    permission_ops = permissions.add_subparsers(dest="permission_operation", required=True)
    decide_permission = permission_ops.add_parser("decide", help="Record one source-purpose permission decision")
    decide_permission.add_argument("--source-key", required=True)
    decide_permission.add_argument("--purpose", required=True, choices=("AI_ENRICHMENT", "AI_EMBEDDING"))
    decide_permission.add_argument("--policy", required=True, choices=("PERMITTED", "PROHIBITED", "UNKNOWN"))
    decide_permission.add_argument("--scope", dest="scope_type", required=True,
        choices=("CATALOG_SOURCE", "SOURCE_RECORD", "MOVIE", "ASSERTION_TYPE"))
    decide_permission.add_argument("--source-record-id")
    decide_permission.add_argument("--movie-id")
    decide_permission.add_argument("--assertion-type")
    decide_permission.add_argument("--reviewer", required=True)
    decide_permission.add_argument("--rationale", required=True)
    permission_history = permission_ops.add_parser("history", help="Show source-purpose permission decision history")
    permission_history.add_argument("--source-key", required=True)
    permission_history.add_argument("--purpose", choices=("AI_ENRICHMENT", "AI_EMBEDDING"))
    embeddings = commands.add_parser("embeddings", help="Versioned semantic document indexing and retrieval")
    embedding_ops = embeddings.add_subparsers(dest="embedding_operation", required=True)
    spaces = embedding_ops.add_parser("spaces", help="List, create, or activate an embedding space")
    space_ops = spaces.add_subparsers(dest="space_operation", required=True)
    space_ops.add_parser("list")
    create_space = space_ops.add_parser("create")
    create_space.add_argument("--activate", action="store_true", help="Explicitly make this planned space active")
    activate_space = space_ops.add_parser("activate")
    activate_space.add_argument("--space-id", required=True)
    index = embedding_ops.add_parser("index", help="Build permitted semantic documents and vectors")
    index.add_argument("--space-id", required=True)
    index.add_argument("--limit", type=int, default=50)
    index.add_argument("--offset", type=int, default=0, help="Skip this many eligible documents for bounded page processing")
    index_mode = index.add_mutually_exclusive_group(required=True)
    index_mode.add_argument("--dry-run", action="store_true")
    index_mode.add_argument("--execute", action="store_true")
    index.add_argument("--retry-failures", action="store_true")
    retrieve = embedding_ops.add_parser("retrieve", help="Run lexical, semantic, or hybrid retrieval")
    retrieve.add_argument("--space-id", required=True)
    retrieve.add_argument("--query", required=True)
    retrieve.add_argument("--limit", type=int, default=20)
    retrieve.add_argument("--mode", choices=("semantic", "lexical", "hybrid"), default="hybrid")
    eval_retrieval = embedding_ops.add_parser("evaluate", help="Evaluate using a human-judged JSONL dataset")
    eval_retrieval.add_argument("--space-id", required=True)
    eval_retrieval.add_argument("--judgments", required=True)
    eval_retrieval.add_argument("--k", type=int, default=10)
    return root


def _limit(value: int) -> None:
    if not 1 <= value <= 250:
        raise ValueError("--limit must be between 1 and 250.")


def run(args: argparse.Namespace) -> dict[str, object]:
    if getattr(args, "provider", None) == "cmu":
        if not 1 <= args.limit <= 500:
            raise ValueError("CMU catalog import --limit must be between 1 and 500.")
        if args.execute and args.offline:
            raise ValueError("--offline is only valid for a dry run.")
        return run_cmu_ingestion(args)
    if getattr(args, "provider", None) == "wikidata":
        return run_wikidata(args)
    if getattr(args, "provider", None) == "enrich":
        return run_enrichment(args)
    if getattr(args, "provider", None) == "assertions":
        return run_assertions(args)
    if getattr(args, "provider", None) == "permissions":
        return run_permissions(args)
    if getattr(args, "provider", None) == "embeddings":
        return run_embeddings(args)
    _limit(args.limit) if hasattr(args, "limit") else None
    if args.operation == "retry-failures":
        require_provider_access()
        if not args.execute:
            return {"operation": "retry-failures", "mode": "dry-run", "failures": 0,
                    "message": "No database reads or writes in dry-run mode; failure count not assessed."}
        policy=require_persistence()
        config=TmdbConfig.from_environment()
        provider=TmdbProvider(config)
        connection=database_connection()
        try:
            repo=IngestionRepository(connection)
            with connection.transaction():
                source=repo.ensure_source(policy="PERMITTED",attribution=policy.attribution,terms_url=policy.terms_uri)
                run_id=repo.create_run(source,"RETRY_FAILURES",{"limit":args.limit,"terms_uri":policy.terms_uri,"policy_reviewed_on":policy.policy_reviewed_on})
                with connection.cursor() as cursor:
                    cursor.execute("SELECT DISTINCT provider_external_id FROM ingestion_failures WHERE catalog_source_id=%s AND status='OPEN' AND retryable AND provider_external_id IS NOT NULL ORDER BY provider_external_id LIMIT %s",(source,args.limit))
                    external_ids=[row[0] for row in cursor.fetchall()]
            succeeded=failed=inserted=updated=skipped=0
            for external_id in external_ids:
                try:
                    detail=provider.get_movie(external_id)
                    credits=provider.get_credits(external_id)
                    ids=provider.get_external_ids(external_id)
                    movie,_=normalize_movie(detail,credits,ids,requested_locale="en-US")
                    with connection.transaction():
                        result=repo.ingest_movie(source,movie)
                        connection.execute("UPDATE ingestion_failures SET status='RESOLVED',resolved_at=now(),attempt_count=attempt_count+1 WHERE catalog_source_id=%s AND provider_external_id=%s AND status='OPEN' AND retryable",(source,external_id))
                    inserted += result == "inserted"
                    updated += result == "updated"
                    skipped += result == "skipped"
                    succeeded+=1
                except Exception as exc:
                    with connection.transaction():
                        connection.execute("UPDATE ingestion_failures SET attempt_count=attempt_count+1,error_summary=%s WHERE catalog_source_id=%s AND provider_external_id=%s AND status='OPEN' AND retryable",(str(exc)[:1000],source,external_id))
                    failed+=1
            with connection.transaction():
                repo.finish_run(run_id,status="PARTIAL" if failed else "COMPLETED",pages=0,discovered=len(external_ids),inserted=inserted,updated=updated,skipped=skipped,failed=failed)
            return {"provider":"tmdb","operation":"retry-failures","mode":"execute","attempted":len(external_ids),"succeeded":succeeded,"failed":failed,"run_id":run_id}
        finally:
            provider.close()
            connection.close()
    require_provider_access()
    config = TmdbConfig.from_environment()
    if args.execute:
        policy = require_persistence()
        connection = database_connection()
    else:
        policy = None
        connection = None
        if any(os.getenv(key) for key in ("CINESENSE_DATABASE_URL","DATABASE_URL","SPRING_DATASOURCE_URL")):
            try:
                connection=database_connection()
                connection.execute("SET default_transaction_read_only=on")
            except Exception:
                if connection is not None:
                    connection.close()
                connection=None

    provider = TmdbProvider(config)
    repository = IngestionRepository(connection) if connection is not None else None
    source_id = run_id = None
    pages = inserted = updated = skipped = failed = 0
    job_key = f"{args.operation}:{getattr(args, 'query', '')}:{args.language}"
    if repository and policy:
        with connection.transaction():
            source_id = repository.ensure_source(policy="PERMITTED", attribution=policy.attribution, terms_url=policy.terms_uri)
            job_type = {"discover":"DISCOVER","search":"SEARCH","genres":"GENRES"}[args.operation]
            run_id = repository.create_run(source_id, job_type, {"limit":getattr(args,"limit",None),"page":getattr(args,"page",None),"language":args.language,"usage_scope":policy.usage_scope,"terms_uri":policy.terms_uri,"policy_reviewed_on":policy.policy_reviewed_on})
            with connection.cursor() as cursor:
                cursor.execute("SELECT cursor_state->>'page' FROM ingestion_checkpoints WHERE catalog_source_id=%s AND job_key=%s",(source_id,job_key))
                checkpoint = cursor.fetchone()
                if checkpoint and checkpoint[0]:
                    args.page = max(args.page, int(checkpoint[0]))
    try:
        if args.operation == "genres":
            genres = provider.get_genres(language=args.language)
            if repository and run_id and source_id:
                with connection.transaction():
                    count=repository.ingest_genres(source_id,genres,args.language)
                    repository.add_quality_metrics(run_id,{"records_discovered":len(genres),"records_accepted":count})
                    repository.finish_run(run_id,status="COMPLETED",pages=1,discovered=len(genres),inserted=count,updated=0,skipped=0,failed=len(genres)-count)
            return {"provider": "tmdb", "operation": "genres", "mode": "execute" if args.execute else "dry-run", "fetched": len(genres),
                    "genres": [{"id": row.get("id"), "name": row.get("name")} for row in genres],"persisted":bool(args.execute),"run_id":run_id}
        page = args.page
        remaining = args.limit
        results: list[dict[str, object]] = []
        seen_movie_ids: set[str] = set()
        total_pages: int | None = None
        while remaining > 0 and (total_pages is None or page <= total_pages):
            batch = provider.discover_movies(page=page, language=args.language) if args.operation == "discover" else provider.search_movies(query=args.query, page=page, language=args.language)
            total_pages = batch.total_pages
            candidates = batch.results[:remaining]
            normalized_movies = []
            page_failures = []
            page_duplicate_count=0
            for candidate in candidates:
                raw_id = candidate.get("id")
                if raw_id is None:
                    results.append({"id": None, "status": "rejected", "reason": "missing provider movie id"})
                    page_failures.append((None,"VALIDATION","missing provider movie id",False))
                    continue
                if str(raw_id) in seen_movie_ids:
                    results.append({"id":str(raw_id),"status":"potential_duplicate","reason":"duplicate provider ID in fetched pages"})
                    page_duplicate_count+=1
                    continue
                seen_movie_ids.add(str(raw_id))
                try:
                    movie_id = str(raw_id)
                    details = provider.get_movie(movie_id, language=args.language)
                    credits = provider.get_credits(movie_id, language=args.language)
                    external_ids = provider.get_external_ids(movie_id)
                    movie, warnings = normalize_movie(details, credits, external_ids, requested_locale=args.language)
                    normalized_movies.append(movie)
                    record={"id": movie.provider_movie_id, "title": movie.title, "status": "valid", "warnings": warnings,
                            "payload_sha256": movie.detail_payload_sha256}
                    if repository and not args.execute:
                        record.update(repository.preview_movie(movie))
                    results.append(record)
                except NormalizationError as exc:
                    results.append({"id": str(raw_id), "status": "rejected", "reason": str(exc)})
                    page_failures.append((str(raw_id),"VALIDATION",str(exc),False))
                except Exception as exc:
                    # Provider exceptions are already sanitized and never contain response bodies.
                    results.append({"id": str(raw_id), "status": "failed", "reason": str(exc)})
                    page_failures.append((str(raw_id),"PROVIDER",str(exc)[:1000],True))
            if repository and run_id and source_id:
                with connection.transaction():
                    last_id = None
                    page_inserted = 0
                    page_updated = 0
                    page_skipped = page_duplicate_count
                    for movie in normalized_movies:
                        result = repository.ingest_movie(source_id,movie)
                        page_inserted += result == "inserted"
                        page_updated += result == "updated"
                        page_skipped += result == "skipped"
                        last_id = movie.provider_movie_id
                    for external_id,category,summary,retryable in page_failures:
                        with connection.cursor() as cursor:
                            cursor.execute("""INSERT INTO ingestion_failures(run_id,catalog_source_id,provider_external_id,
                                processing_stage,failure_category,error_summary,retryable) VALUES (%s,%s,%s,'movie',%s,%s,%s)""",
                                (run_id,source_id,external_id,"PROVIDER" if category=="PROVIDER" else "VALIDATION",summary,retryable))
                    repository.save_checkpoint(source_id,job_key,page+1,run_id,last_id)
                    repository.add_quality_metrics(run_id,{
                        "records_discovered":len(candidates),"records_accepted":len(normalized_movies),
                        "records_rejected":sum(item[1] == "VALIDATION" for item in page_failures),
                        "records_failed":sum(item[1] == "PROVIDER" for item in page_failures),
                        "invalid_dates":sum("date" in item[2].lower() for item in page_failures),
                        "missing_fields":sum(len(row.get("warnings",[])) for row in results if row.get("status")=="valid"),
                        "duplicate_identities":page_updated+page_skipped,
                        "source_mapping_failures":0,
                        "missing_credits":sum(not item.credits for item in normalized_movies),
                        "missing_release_dates":sum(item.release_date is None for item in normalized_movies),
                    })
                    with connection.cursor() as cursor:
                        cursor.execute("UPDATE ingestion_runs SET pages_processed=pages_processed+1,records_discovered=records_discovered+%s,records_inserted=records_inserted+%s,records_updated=records_updated+%s,records_skipped=records_skipped+%s,records_failed=records_failed+%s WHERE id=%s",(len(candidates),page_inserted,page_updated,page_skipped,len(page_failures),run_id))
                    inserted += page_inserted
                    updated += page_updated
                    skipped += page_skipped
                pages += 1
            remaining -= len(candidates)
            page += 1
            if not candidates:
                break
        if repository and run_id:
            failed = sum(row["status"] in ("failed","rejected") for row in results)
            with connection.transaction():
                repository.finish_run(run_id,status="PARTIAL" if failed else "COMPLETED",pages=pages,discovered=len(results),inserted=inserted,updated=updated,skipped=skipped,failed=failed)
        return {"provider": "tmdb", "operation": args.operation, "mode": "execute" if args.execute else "dry-run", "fetched": len(results),
                "valid": sum(row["status"] == "valid" for row in results),
                "rejected": sum(row["status"] == "rejected" for row in results),
                "failed": sum(row["status"] == "failed" for row in results), "potential_duplicates":sum(row["status"]=="potential_duplicate" for row in results), "results": results,
                "would_insert":sum(row.get("would")=="insert" for row in results),
                "would_update":sum(row.get("would")=="update" for row in results),
                "would_skip":sum(row.get("would")=="skip" for row in results),
                "database_duplicate_candidates":sum(len(row.get("duplicate_candidates",[])) for row in results),
                "database_assessment":"read-only" if connection is not None and not args.execute else ("not configured/unavailable" if not args.execute else "persisted"),
                "inserted": inserted,"updated":updated,"skipped":skipped,"run_id":run_id,
                "persistence": "enabled" if args.execute else "disabled; dry-run never writes"}
    except Exception as exc:
        if repository and run_id and connection is not None:
            with connection.transaction():
                repository.finish_run(run_id,status="FAILED",pages=pages,discovered=len(results) if 'results' in locals() else 0,
                    inserted=inserted,updated=updated,skipped=skipped,failed=failed,failure_summary=str(exc)[:1000])
        raise
    finally:
        provider.close()
        if connection is not None:
            connection.close()


def run_enrichment(args: argparse.Namespace) -> dict[str, object]:
    operation = args.enrichment_operation
    if operation == "evaluate":
        return evaluation_report(args.labels)
    if operation == "review" and not args.reviewer.strip():
        raise ValueError("--reviewer must not be blank")
    if hasattr(args, "limit"):
        _limit(args.limit)
    if operation == "run" and args.dry_run:
        connection = database_connection()
        try:
            repository = EnrichmentRepository(connection)
            eligible = repository.eligible_movies(args.limit)
            return {"provider": "enrich", "operation": "run", "mode": "dry-run", "eligible_movies": len(eligible),
                    "movies": [{"movie_id": row["movie_id"], "source_keys": row["source_keys"], "status": "would_enrich"} for row in eligible],
                    "writes": 0, "model_loaded": False}
        finally:
            connection.close()
    connection = database_connection()
    try:
        repository = EnrichmentRepository(connection)
        if operation == "inspect":
            return repository.inspect(args.movie_id)
        if operation == "candidates":
            return {"candidates": repository.list_candidates(args.status, args.limit)}
        if operation == "review":
            decision = "APPROVED" if args.decision == "approve" else "REJECTED"
            with connection.transaction():
                return repository.review(args.candidate_id, decision, args.reviewer.strip(), args.rationale)
        if operation != "run":
            raise ValueError("unsupported enrichment operation")

        eligible = repository.eligible_movies(args.limit)
        if not eligible:
            return {"provider": "enrich", "operation": "run", "mode": "execute", "eligible_movies": 0,
                    "results": [], "message": "No records have sufficient text and explicit AI_ENRICHMENT permission."}
        # Preserve all existing TMDB access and persistence acknowledgements when TMDB is the source.
        if any("tmdb" in row["source_keys"] for row in eligible):
            require_persistence()
        settings = ModelSettings.from_environment()
        provider = TransformersProvider(settings)
        provider.resolve_revision()
        config = {"model_id": settings.model_id, "revision": provider.revision, "device": settings.device,
                  "precision": settings.precision, "trust_remote_code": settings.trust_remote_code}
        with connection.transaction():
            run_id = repository.create_run({"limit": args.limit, "prompt_version": "evidence-annotation-v1"})
            model_version = repository.create_model_version(provider, None)
        results = []
        for movie in eligible:
            try:
                with connection.transaction():
                    results.append(repository.generate_for_movie(run_id, movie["movie_id"], provider, model_version, config))
            except Exception as exc:
                # Do not include model output, source text, or environment values in terminal output/logs.
                results.append({"movie_id": movie["movie_id"], "status": "failed", "reason": type(exc).__name__})
        failed = sum(row["status"] == "failed" for row in results)
        inserted = sum(row["status"] == "pending_review" for row in results)
        skipped = sum(row["status"] in ("unchanged", "skipped") for row in results)
        with connection.transaction():
            repository.connection.execute("UPDATE ingestion_runs SET status=%s,finished_at=now(),records_discovered=%s,records_inserted=%s,records_skipped=%s,records_failed=%s WHERE id=%s",
                                          ("PARTIAL" if failed else "COMPLETED", len(results), inserted, skipped, failed, run_id))
            for metric, value in (("enrichment_candidates_pending_review", inserted), ("enrichment_skipped_or_unchanged", skipped), ("enrichment_failed", failed)):
                repository.connection.execute("INSERT INTO ingestion_quality_metrics(run_id,metric_key,metric_value) VALUES (%s,%s,%s)", (run_id, metric, value))
        return {"provider": "enrich", "operation": "run", "mode": "execute", "run_id": run_id,
                "eligible_movies": len(eligible), "results": results, "failed": failed, "writes": "candidates and provenance only"}
    finally:
        connection.close()


def run_assertions(args: argparse.Namespace) -> dict[str, object]:
    if args.assertion_operation == "pending":
        _limit(args.limit)
        if args.offset < 0:
            raise ValueError("--offset must be zero or greater")
    if args.assertion_operation == "review":
        if not args.reviewer.strip():
            raise ValueError("--reviewer must not be blank")
        if len(args.rationale.strip()) < 8:
            raise ValueError("--rationale must contain at least 8 characters")
    connection = database_connection()
    try:
        repository = AssertionReviewRepository(connection)
        if args.assertion_operation == "pending":
            return {"assertions": repository.pending(args.limit, args.offset, args.source, args.assertion_type)}
        if args.assertion_operation == "inspect":
            return repository.inspect(args.assertion_id)
        if args.assertion_operation == "history":
            return {"events": repository.history(args.assertion_id)}
        if args.assertion_operation == "summary":
            return {"summary": repository.summary()}
        if args.assertion_operation == "review":
            with connection.transaction():
                return repository.review(args.assertion_id, args.decision, args.reviewer, args.rationale)
        raise ValueError("unsupported assertions operation")
    finally:
        connection.close()


def run_permissions(args: argparse.Namespace) -> dict[str, object]:
    connection = database_connection()
    try:
        repository = PermissionDecisionRepository(connection)
        if args.permission_operation == "decide":
            with connection.transaction():
                return repository.decide(source_key=args.source_key, purpose=args.purpose, policy=args.policy,
                    scope_type=args.scope_type, reviewer=args.reviewer, rationale=args.rationale,
                    source_record_id=args.source_record_id, movie_id=args.movie_id, assertion_type=args.assertion_type)
        if args.permission_operation == "history":
            with connection.cursor() as cur:
                cur.execute("""SELECT e.id::text,e.purpose,e.scope_type,e.source_record_id::text,e.movie_id::text,
                    e.assertion_type,e.previous_policy,e.new_policy,e.reviewer,e.rationale,e.decided_at
                    FROM source_usage_permission_events e JOIN catalog_sources cs ON cs.id=e.catalog_source_id
                    WHERE cs.source_key=%s AND (%s IS NULL OR e.purpose=%s) ORDER BY e.decided_at,e.id""",
                    (args.source_key, args.purpose, args.purpose))
                names = [column.name for column in cur.description]
                return {"events": [dict(zip(names, row)) for row in cur.fetchall()]}
        raise ValueError("unsupported permissions operation")
    finally:
        connection.close()


def run_wikidata(args: argparse.Namespace) -> dict[str, object]:
    if args.wikidata_operation != "enrich":
        raise ValueError("unsupported Wikidata operation")
    if not 1 <= args.limit <= 50:
        raise ValueError("Wikidata claim page size must be between 1 and 50.")
    if args.offset < 0:
        raise ValueError("--offset must be zero or greater")
    connection = database_connection()
    client = WikidataClient(timeout=60.0)
    try:
        # The initial QID SELECT otherwise opens an implicit transaction and
        # later transaction blocks degrade to savepoints that are rolled back
        # when this connection closes.
        connection.autocommit = True
        with connection.cursor() as cur:
            cur.execute("""SELECT DISTINCT mei.external_id FROM movie_external_identifiers mei
                JOIN assertion_provenance ap ON ap.id=mei.provenance_id
                JOIN evidence_records er ON er.id=ap.evidence_record_id
                JOIN source_records sr ON sr.id=er.source_record_id
                JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.source_key='wikidata'
                JOIN movie_source_links msl ON msl.movie_id=mei.movie_id AND msl.source_record_id=sr.id
                WHERE mei.identifier_type='wikidata' ORDER BY mei.external_id""")
            qids = [row[0] for row in cur.fetchall()]
        selected = qids[args.offset:args.offset + args.limit]
        # Keep SPARQL pages small enough for the public endpoint's response
        # window; database persistence remains bounded to the requested page.
        snapshots = client.structured_movie_claims(selected, batch_size=10)
        property_counts: dict[str, int] = {}
        for snapshot in snapshots.values():
            for claim in snapshot["claims"]:
                property_counts[claim.property_id] = property_counts.get(claim.property_id, 0) + 1
        preview = {"operation": "wikidata.enrich", "mode": "execute" if args.execute else "dry-run",
            "source": "wikidata", "qids_total": len(qids), "offset": args.offset,
            "qids_selected": len(selected), "claims_retrieved": sum(property_counts.values()),
            "claims_by_property": dict(sorted(property_counts.items())),
            "ai_embedding_permission_granted": False, "writes": 0 if not args.execute else None}
        if not args.execute:
            return preview

        source = connection.execute("SELECT id::text FROM catalog_sources WHERE source_key='wikidata' AND content_policy='PERMITTED'").fetchone()
        if source is None:
            raise RuntimeError("Wikidata source is not explicitly permitted for catalog persistence.")
        source_id = source[0]
        scope = {"operation": "wikidata-structured-claims-v1", "source_key": "wikidata",
                 "qids": selected, "offset": args.offset, "limit": args.limit,
                 "ai_embedding_permission": "not granted"}
        with connection.transaction():
            with connection.cursor() as cur:
                cur.execute("""SELECT id::text,status FROM ingestion_runs WHERE catalog_source_id=%s AND job_type='DATASET_IMPORT'
                    AND requested_scope=%s::jsonb ORDER BY started_at DESC LIMIT 1 FOR UPDATE""",
                    (source_id, json.dumps(scope, sort_keys=True)))
                running = cur.fetchone()
                if args.resume and running and running[1] == "RUNNING":
                    run_id = running[0]
                else:
                    cur.execute("""INSERT INTO ingestion_runs(catalog_source_id,job_type,status,requested_scope)
                        VALUES (%s,'DATASET_IMPORT','RUNNING',%s::jsonb) RETURNING id::text""",
                        (source_id, json.dumps(scope, sort_keys=True)))
                    run_id = cur.fetchone()[0]
                cur.execute("SELECT cursor_state->>'page' FROM ingestion_checkpoints WHERE catalog_source_id=%s AND job_key=%s",
                            (source_id, f"{scope['operation']}:{args.offset}"))
                row = cur.fetchone()
                start = int(row[0]) if args.resume and row and row[0] else 0

        repository = WikidataAssertionRepository(connection)
        totals = {"release_dates": 0, "languages": 0, "runtimes": 0, "countries": 0,
                  "genres": 0, "directors": 0, "cast_skipped": 0,
                  "unsupported_dates": 0, "unsupported_values": 0, "unchanged": 0}
        failed = processed = 0
        job_key = f"{scope['operation']}:{args.offset}"
        for index in range(start, len(selected)):
            qid = selected[index]
            snapshot = snapshots[qid]
            try:
                with connection.transaction():
                    outcome = repository.persist_movie_claims(qid, snapshot["claims"], snapshot["modified_at"])
                    processed += 1
                    for key, value in outcome.items():
                        totals[key] = totals.get(key, 0) + int(value)
                    connection.execute("""INSERT INTO ingestion_checkpoints(catalog_source_id,job_key,cursor_state,last_successful_external_id,run_id)
                        VALUES (%s,%s,%s,%s,%s) ON CONFLICT(catalog_source_id,job_key) DO UPDATE SET
                        cursor_state=excluded.cursor_state,last_successful_external_id=excluded.last_successful_external_id,
                        run_id=excluded.run_id,updated_at=now()""",
                        (source_id, job_key, json.dumps({"page": index + 1}), qid, run_id))
                    connection.execute("""UPDATE ingestion_failures SET status='RESOLVED',resolved_at=now(),
                        attempt_count=attempt_count+1 WHERE catalog_source_id=%s AND provider_external_id=%s
                        AND processing_stage='wikidata-structured-claims' AND status='OPEN'""", (source_id, qid))
                    connection.execute("UPDATE ingestion_runs SET pages_processed=pages_processed+1,records_discovered=records_discovered+1 WHERE id=%s", (run_id,))
            except Exception as exc:
                failed += 1
                with connection.transaction():
                    connection.execute("""INSERT INTO ingestion_failures(run_id,catalog_source_id,provider_external_id,
                        processing_stage,failure_category,error_summary,retryable)
                        VALUES (%s,%s,%s,'wikidata-structured-claims','PERSISTENCE',%s,true)""",
                        (run_id, source_id, qid, type(exc).__name__))
                    connection.execute("UPDATE ingestion_runs SET records_failed=records_failed+1 WHERE id=%s", (run_id,))
                break
        with connection.transaction():
            status = "PARTIAL" if failed else "COMPLETED"
            unchanged = int(totals.get("unchanged", 0))
            changed = max(0, processed - unchanged)
            connection.execute("""UPDATE ingestion_runs SET status=%s,finished_at=now(),records_discovered=%s,
                records_inserted=0,records_updated=%s,records_skipped=%s,records_failed=%s WHERE id=%s AND status='RUNNING'""",
                (status, processed + failed, changed, unchanged, failed, run_id))
            for key, value in totals.items():
                connection.execute("""INSERT INTO ingestion_quality_metrics(run_id,metric_key,metric_value)
                    VALUES (%s,%s,%s) ON CONFLICT(run_id,metric_key) DO UPDATE SET
                    metric_value=excluded.metric_value,updated_at=now()""", (run_id, f"wikidata_{key}", value))
        return {**preview, "mode": "execute", "run_id": run_id, "claims_persisted": totals,
                "processed": processed, "failed": failed, "status": status}
    finally:
        client.close()
        connection.close()


def run_embeddings(args: argparse.Namespace) -> dict[str, object]:
    operation = args.embedding_operation
    if hasattr(args, "limit") and not 1 <= args.limit <= 250:
        raise ValueError("--limit must be between 1 and 250.")
    if operation == "index" and getattr(args, "offset", 0) < 0:
        raise ValueError("--offset must be non-negative.")
    connection = database_connection()
    try:
        # The indexing pipeline commits documents and vector batches independently
        # for resumability. In autocommit mode each explicit transaction context
        # is a real commit boundary instead of a savepoint inside the first read.
        if operation == "index":
            connection.autocommit = True
        repo = EmbeddingRepository(connection)
        if operation == "spaces":
            if args.space_operation == "list":
                return {"embedding_spaces": repo.list_spaces()}
            if args.space_operation == "activate":
                with connection.transaction():
                    repo.activate_space(args.space_id)
                return {"embedding_space_id": args.space_id, "status": "ACTIVE"}
            settings = EmbeddingSettings.from_environment()
            provider = TransformersEmbeddingProvider(settings)
            revision = provider.resolve_revision()
            with connection.transaction():
                space = repo.create_space(settings, revision)
                if args.activate:
                    repo.activate_space(space["id"])
            return {"embedding_space": space, "activated": args.activate,
                    "message": "Model metadata revision resolved; model weights were not loaded."}
        if operation == "index":
            provider = None
            if args.execute:
                space = repo.get_space(args.space_id, active=True)
                provider = TransformersEmbeddingProvider(EmbeddingSettings.from_space(space))
            return EmbeddingIndexPipeline(connection, provider).run(args.space_id, limit=args.limit,
                execute=args.execute, retry_failures=args.retry_failures, offset=args.offset)
        if operation == "retrieve":
            if not 1 <= args.limit <= 50:
                raise ValueError("--limit must be between 1 and 50.")
            space = repo.get_space(args.space_id, active=True)
            provider = TransformersEmbeddingProvider(EmbeddingSettings.from_space(space)) if args.mode != "lexical" else None
            request = RetrievalRequest(query=args.query, limit=args.limit, embedding_space_id=args.space_id, mode=args.mode)
            return RetrievalService(connection, provider).search(request)
        if operation == "evaluate":
            if not 1 <= args.k <= 50:
                raise ValueError("--k must be between 1 and 50.")
            space = repo.get_space(args.space_id, active=True)
            provider = TransformersEmbeddingProvider(EmbeddingSettings.from_space(space))
            return evaluate_file(args.judgments, RetrievalService(connection, provider), space, args.k)
        raise ValueError("unsupported embeddings operation")
    finally:
        connection.close()


def main() -> None:
    try:
        args = parser().parse_args()
        print(json.dumps(run(args), ensure_ascii=False, indent=2, default=str))
    except (PolicyError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
