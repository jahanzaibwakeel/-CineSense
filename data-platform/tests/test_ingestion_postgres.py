"""Real schema integration tests against the same PostgreSQL/pgvector image as API CI."""
from pathlib import Path
import hashlib
import json
import threading
import time

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

from data_platform.normalization.tmdb import normalize_movie
from data_platform.persistence.ingestion_repository import IngestionRepository
from data_platform.persistence.review_repository import AssertionReviewRepository, PermissionDecisionRepository
from data_platform.cmu.corpus import CorpusRecord
from data_platform.enrichment.providers import MockModelProvider
from data_platform.enrichment.service import EnrichmentRepository
from data_platform.embeddings.config import EmbeddingSettings
from data_platform.embeddings.documents import SemanticDocumentRepository
from data_platform.embeddings.pipeline import EmbeddingIndexPipeline
from data_platform.embeddings.providers import MockEmbeddingProvider
from data_platform.embeddings.repository import EmbeddingRepository
from data_platform.retrieval.repository import RetrievalRepository
from data_platform.retrieval.contracts import RetrievalRequest
from data_platform.retrieval.service import RetrievalService
from data_platform.persistence.wikidata_repository import WikidataAssertionRepository
from data_platform.cmu.wikidata import WikidataMovieClaim


ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "services" / "api" / "src" / "main" / "resources" / "db" / "migration"


@pytest.fixture(scope="module")
def db_connection():
    with PostgresContainer("pgvector/pgvector:0.8.7-pg17-bookworm") as postgres:
        dsn = postgres.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        with psycopg.connect(dsn, autocommit=True) as connection:
            for migration in sorted(MIGRATIONS.glob("V*.sql"),key=lambda path:int(path.name.split("__",1)[0][1:])):
                sql = migration.read_text(encoding="utf-8")
                connection.execute(sql)
        yield dsn


@pytest.fixture(autouse=True)
def isolated_catalog(db_connection):
    with psycopg.connect(db_connection) as connection:
        connection.execute("TRUNCATE movies,catalog_sources CASCADE")


def movie(title="A Film", overview="A sourced overview.", cast_name="A Person",provider_id=8800123):
    details={"id": provider_id,"title":title,"original_title":title,"release_date":"2024-02-03","original_language":"en","runtime":101,"adult":False,
             "status":"Released","overview":overview,"tagline":"A sourced tagline.","genres":[{"id":12,"name":"Adventure"}],
             "production_countries":[{"iso_3166_1":"US","name":"United States"}],"production_companies":[{"id":9901,"name":"CineSense Test Fixture Studio"}]}
    credits={"cast":[{"id":771123,"name":cast_name,"character":"The lead","order":0}],"crew":[{"id":771124,"name":"A Director","job":"Director","department":"Directing"}]}
    return normalize_movie(details,credits,{"imdb_id":"tt1234567"},requested_locale="en-US")[0]


def test_repeated_ingestion_is_idempotent_and_preserves_evidence_and_identity(db_connection):
    with psycopg.connect(db_connection) as conn:
        repo=IngestionRepository(conn)
        with conn.transaction():
            source=repo.ensure_source(policy="PERMITTED",attribution="TMDB attribution",terms_url="https://example.test/terms")
            run=repo.create_run(source,"DISCOVER",{"limit":1})
            assert repo.ingest_movie(source,movie()) == "inserted"
            repo.save_checkpoint(source,"discover::en-US",2,run,"8800123")
            repo.add_quality_metrics(run,{"records_discovered":1,"records_accepted":1})
        with conn.transaction():
            assert repo.ingest_movie(source,movie()) == "skipped"
        assert conn.execute("SELECT count(*) FROM movies").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_source_links").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_text_assertions WHERE valid_to IS NULL").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM movie_credits WHERE valid_to IS NULL").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM person_source_links").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM taxonomy_source_links").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_production_companies WHERE valid_to IS NULL").fetchone()[0] == 1
        assert conn.execute("SELECT cursor_state->>'page' FROM ingestion_checkpoints").fetchone()[0] == "2"
        assert conn.execute("SELECT metric_value FROM ingestion_quality_metrics WHERE metric_key='records_accepted'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM assertion_provenance WHERE origin='PROVIDER'").fetchone()[0] > 5
        assert conn.execute("SELECT count(*) FROM evidence_records WHERE excerpt IS NOT NULL").fetchone()[0] == 0


def test_changed_provider_revision_supersedes_text_and_current_credit(db_connection):
    with psycopg.connect(db_connection) as conn:
        repo=IngestionRepository(conn)
        with conn.transaction():
            source=repo.ensure_source(policy="PERMITTED",attribution="TMDB attribution",terms_url="https://example.test/terms")
            repo.ingest_movie(source,movie())
        with conn.transaction():
            repo.ingest_movie(source,movie(title="A New Film",overview="Updated sourced overview.",cast_name="Another Person"))
        assert conn.execute("SELECT count(*) FROM movies").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_text_assertions WHERE valid_to IS NULL").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM movie_text_assertions WHERE valid_to IS NOT NULL").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM movie_credits WHERE valid_to IS NULL").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM movie_credits WHERE valid_to IS NOT NULL").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM movie_production_companies WHERE valid_to IS NULL").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_production_companies WHERE valid_to IS NOT NULL").fetchone()[0] == 1


def test_transaction_rollback_includes_movie_and_assertions(db_connection):
    with psycopg.connect(db_connection) as conn:
        repo=IngestionRepository(conn)
        with pytest.raises(RuntimeError):
            with conn.transaction():
                source=repo.ensure_source(policy="PERMITTED",attribution="TMDB attribution",terms_url="https://example.test/terms")
                repo.ingest_movie(source,movie())
                raise RuntimeError("simulated interruption")
        assert conn.execute("SELECT count(*) FROM movies").fetchone()[0] == 0


def test_catalog_source_policy_must_be_explicit(db_connection):
    with psycopg.connect(db_connection) as conn:
        with pytest.raises(ValueError,match="explicitly PERMITTED"):
            IngestionRepository(conn).ensure_source(policy="UNKNOWN",attribution="",terms_url="")


def test_quarantined_failure_can_be_retried_and_resolved(db_connection):
    with psycopg.connect(db_connection) as conn:
        repo=IngestionRepository(conn)
        with conn.transaction():
            source=repo.ensure_source(policy="PERMITTED",attribution="TMDB attribution",terms_url="https://example.test/terms")
            run=repo.create_run(source,"DISCOVER",{"limit":1})
            conn.execute("INSERT INTO ingestion_failures(run_id,catalog_source_id,provider_external_id,processing_stage,failure_category,error_summary,retryable) VALUES (%s,%s,'8800123','details','PROVIDER','temporary provider error',true)",(run,source))
        with conn.transaction():
            conn.execute("UPDATE ingestion_failures SET attempt_count=attempt_count+1,status='RESOLVED',resolved_at=now() WHERE catalog_source_id=%s AND provider_external_id='8800123' AND status='OPEN'",(source,))
        status,attempts=conn.execute("SELECT status,attempt_count FROM ingestion_failures").fetchone()
        assert (status,attempts)==("RESOLVED",2)


def test_similar_title_year_creates_review_candidate_without_merging(db_connection):
    with psycopg.connect(db_connection) as conn:
        repo=IngestionRepository(conn)
        with conn.transaction():
            source=repo.ensure_source(policy="PERMITTED",attribution="TMDB attribution",terms_url="https://example.test/terms")
            repo.ingest_movie(source,movie())
            preview=repo.preview_movie(movie(title="A Film!",provider_id=8800124))
            assert preview["would"] == "insert" and len(preview["duplicate_candidates"]) == 1
            assert conn.execute("SELECT count(*) FROM movies").fetchone()[0] == 1
            repo.ingest_movie(source,movie(title="A Film!",provider_id=8800124))
        assert conn.execute("SELECT count(*) FROM movies").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM identity_match_candidates WHERE review_status='REVIEW_REQUIRED'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_source_links").fetchone()[0] == 2


def test_cmu_dataset_provenance_and_exact_cross_source_link_keep_ai_permissions_absent(db_connection):
    from datetime import date
    with psycopg.connect(db_connection) as conn:
        repo=IngestionRepository(conn)
        with conn.transaction():
            tmdb=repo.ensure_source(policy="PERMITTED",attribution="fixture",terms_url="https://example.test/terms")
            repo.ingest_movie(tmdb,movie())
            movie_id=conn.execute("SELECT movie_id::text FROM movie_source_links LIMIT 1").fetchone()[0]
            source_record=conn.execute("SELECT id::text FROM source_records WHERE catalog_source_id=%s AND entity_type='MOVIE' LIMIT 1",(tmdb,)).fetchone()[0]
            prov=repo._provenance(source_record,"movie.external_id.freebase","a"*64)
            conn.execute("INSERT INTO movie_external_identifiers(movie_id,identifier_type,external_id,provenance_id) VALUES (%s,'freebase','/m/exact',%s)",(movie_id,prov))
            cmu=repo.ensure_cmu_source()
            item=CorpusRecord("9123","/m/exact","A Film",date(2021,5,6),(("/m/drama","Drama"),),
                "Source summary.","b"*64,"c"*64,4,10,"d"*64,"e"*64,"f"*64).normalized()
            preview=repo.preview_movie(item)
            assert preview["would"] == "link"
            outcome=repo.ingest_movie(cmu,item,matched_movie_id=preview["existing_movie_id"],
                match_identifier_type=preview["match_identifier_type"],
                match_identifier_value=preview["match_identifier_value"],match_locator="exact Freebase ID")
            assert outcome == "inserted"
        assert conn.execute("SELECT count(*) FROM movies").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_source_links").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM assertion_provenance WHERE origin='DATASET'").fetchone()[0] >= 4
        assert conn.execute("SELECT content_policy,license_name FROM catalog_sources WHERE source_key='cmu-movie-summary-corpus'").fetchone() == ("PERMITTED","CC BY-SA 3.0 US (corpus license stated by CMU)")
        assert conn.execute("SELECT count(*) FROM source_usage_permissions WHERE catalog_source_id=%s",(cmu,)).fetchone()[0] == 0


def test_cmu_changed_payload_updates_assertions_and_retry_is_safe(db_connection):
    from dataclasses import replace
    from datetime import date
    with psycopg.connect(db_connection) as conn:
        repo = IngestionRepository(conn)
        with conn.transaction():
            source = repo.ensure_cmu_source()
            original = CorpusRecord("991", "/m/abc", "Original Fixture", date(2001, 1, 1), (),
                                    "Original plot summary.", "a"*64, "b"*64, 1, 1, "c"*64, "d"*64, "e"*64).normalized()
            assert repo.preview_movie(original)["would"] == "insert"
        with pytest.raises(RuntimeError, match="simulated checkpoint interruption"):
            with conn.transaction():
                repo.ingest_movie(source, original)
                raise RuntimeError("simulated checkpoint interruption")
        assert conn.execute("SELECT count(*) FROM source_records WHERE catalog_source_id=%s AND external_id='991'", (source,)).fetchone()[0] == 0
        with conn.transaction():
            assert repo.ingest_movie(source, original) == "inserted"
        with conn.transaction():
            assert repo.ingest_movie(source, original) == "skipped"
        updated_record = replace(CorpusRecord("991", "/m/abc", "Revised Fixture", date(2001, 1, 1), (),
                                    "Revised plot summary.", "f"*64, "1"*64, 1, 1, "c"*64, "d"*64, "e"*64))
        revised = updated_record.normalized()
        assert repo.preview_movie(revised)["would"] == "update"
        with conn.transaction():
            assert repo.ingest_movie(source, revised) == "updated"
            repo.save_checkpoint(source, "cmu-test", 1, None, "991")
        # Simulates a retry after commit but before the caller received success.
        with conn.transaction():
            assert repo.ingest_movie(source, revised) == "skipped"
        assert conn.execute("SELECT count(*) FROM movies").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_titles WHERE title_type='PRIMARY' AND valid_to IS NULL").fetchone()[0] == 1
        assert conn.execute("SELECT title FROM movie_titles WHERE title_type='PRIMARY' AND valid_to IS NULL").fetchone()[0] == "Revised Fixture"
        assert conn.execute("SELECT count(*) FROM movie_titles WHERE title_type='PRIMARY' AND valid_to IS NOT NULL").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_text_assertions WHERE text_type='OVERVIEW' AND valid_to IS NULL").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_text_assertions WHERE text_type='OVERVIEW' AND valid_to IS NOT NULL").fetchone()[0] == 1
        assert conn.execute("SELECT cursor_state->>'page' FROM ingestion_checkpoints WHERE job_key='cmu-test'").fetchone()[0] == "1"


def test_cmu_import_commits_preview_record_and_checkpoint_as_one_transaction(db_connection, monkeypatch, tmp_path):
    from argparse import Namespace
    from datetime import date
    from data_platform.cmu import ingestion

    record = CorpusRecord("7001", "/m/cinesense-fixture", "Transaction Fixture", date(2000, 1, 1), (),
                          "A permitted fixture summary.", "a"*64, "b"*64, 1, 1, "c"*64, "d"*64, "e"*64)
    monkeypatch.setattr(ingestion, "prepare_corpus", lambda *_args: ([record], {"archive_sha256": "e"*64}))
    monkeypatch.setattr(ingestion, "database_connection", lambda: psycopg.connect(db_connection))
    with psycopg.connect(db_connection) as conn:
        repo = IngestionRepository(conn)
        with conn.transaction():
            source = repo.ensure_cmu_source()
            prior_run = repo.create_run(source, "DATASET_IMPORT", {"archive_sha256": "e"*64, "records_selected": 1})

    result = ingestion.run_cmu_ingestion(Namespace(
        archive=str(tmp_path / "fixture.tar.gz"), data_dir=str(tmp_path), limit=1,
        wikidata=False, offline=False, execute=True, resume=True))

    assert result["inserted"] == 1
    assert result["failed"] == 0
    assert result["run_id"] == prior_run
    with psycopg.connect(db_connection) as conn:
        assert conn.execute("SELECT count(*) FROM movies").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM source_records WHERE external_id='7001'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_titles WHERE title='Transaction Fixture' AND valid_to IS NULL").fetchone()[0] == 1
        assert conn.execute("SELECT cursor_state->>'page',last_successful_external_id FROM ingestion_checkpoints WHERE job_key LIKE 'cmu-initial-catalog-v1:%'").fetchone() == ("1", "7001")
        assert conn.execute("SELECT status,records_discovered,records_inserted,records_failed FROM ingestion_runs WHERE id=%s", (result["run_id"],)).fetchone() == ("COMPLETED", 1, 1, 0)
        assert conn.execute("SELECT count(*) FROM source_usage_permissions").fetchone()[0] == 0


def test_wikidata_persists_all_distinct_exact_evidence_without_relinking(db_connection):
    with psycopg.connect(db_connection) as conn:
        repo = IngestionRepository(conn)
        with conn.transaction():
            source = repo.ensure_cmu_source()
            item = CorpusRecord("992", "/m/exact-992", "Wikidata Fixture", None, (), "A plot summary.",
                                "a"*64, "b"*64, 1, 1, "c"*64, "d"*64, "e"*64).normalized()
            repo.ingest_movie(source, item)
            movie_id = conn.execute("SELECT movie_id::text FROM movie_source_links WHERE source_record_id IN (SELECT id FROM source_records WHERE catalog_source_id=%s AND external_id='992')", (source,)).fetchone()[0]
            qid_source = repo.ensure_wikidata_source()
            pairs = [("https://www.wikidata.org/entity/statement/Q42-s1", "https://www.wikidata.org/reference/r1"),
                     ("https://www.wikidata.org/entity/statement/Q42-s1", "https://www.wikidata.org/reference/r2"),
                     ("https://www.wikidata.org/entity/statement/Q42-s1", "https://www.wikidata.org/reference/r1")]
            repo.attach_wikidata_matches(qid_source, movie_id, "/m/exact-992", "Q42", pairs)
            repo.attach_wikidata_matches(qid_source, movie_id, "/m/exact-992", "Q42", pairs)
        assert conn.execute("SELECT movie_id::text FROM movie_external_identifiers WHERE identifier_type='wikidata' AND external_id='Q42'").fetchone()[0] == movie_id
        assert conn.execute("SELECT count(*) FROM source_records WHERE catalog_source_id=%s AND external_id='Q42'", (qid_source,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM evidence_records er JOIN source_records sr ON sr.id=er.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='Q42'", (qid_source,)).fetchone()[0] == 2
        locators = [row[0] for row in conn.execute("SELECT er.locator FROM evidence_records er JOIN source_records sr ON sr.id=er.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='Q42' ORDER BY er.locator", (qid_source,)).fetchall()]
        assert any("https://www.wikidata.org/reference/r1" in value and "https://www.wikidata.org/entity/statement/Q42-s1" in value for value in locators)
        assert any("https://www.wikidata.org/reference/r2" in value and "https://www.wikidata.org/entity/statement/Q42-s1" in value for value in locators)
        assert conn.execute("SELECT count(DISTINCT msl.movie_id) FROM movie_source_links msl JOIN source_records sr ON sr.id=msl.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='Q42'", (qid_source,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM assertion_provenance ap JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='Q42' AND ap.origin='DATASET'", (qid_source,)).fetchone()[0] == 2


def test_wikidata_structured_claims_are_idempotent_and_keep_statement_provenance(db_connection):
    with psycopg.connect(db_connection) as conn:
        repo = IngestionRepository(conn)
        with conn.transaction():
            cmu = repo.ensure_cmu_source()
            item = CorpusRecord("993", "/m/exact-993", "Structured Fixture", None, (), "A source plot.",
                                "a"*64, "b"*64, 1, 1, "c"*64, "d"*64, "e"*64).normalized()
            repo.ingest_movie(cmu, item)
            movie_id = conn.execute("""SELECT msl.movie_id::text FROM movie_source_links msl
                JOIN source_records sr ON sr.id=msl.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='993'""", (cmu,)).fetchone()[0]
            wikidata = repo.ensure_wikidata_source()
            repo.attach_wikidata_matches(wikidata, movie_id, "/m/exact-993", "Q424242",
                [("https://www.wikidata.org/entity/statement/Q424242-s1", "https://www.wikidata.org/reference/r1")])
        claims = [WikidataMovieClaim("P577", "+2001-01-02T00:00:00Z", None, None,
                    "https://www.wikidata.org/entity/statement/Q424242-s2", ("https://www.wikidata.org/reference/r2",), time_precision=11),
                  WikidataMovieClaim("P364", "https://www.wikidata.org/entity/Q1860", "Q1860", "English",
                    "https://www.wikidata.org/entity/statement/Q424242-s3", ("https://www.wikidata.org/reference/r3",), iso_code="en"),
                  WikidataMovieClaim("P136", "https://www.wikidata.org/entity/Q8261", "Q8261", "drama",
                    "https://www.wikidata.org/entity/statement/Q424242-s4", ("https://www.wikidata.org/reference/r4",)),
                  WikidataMovieClaim("P57", "https://www.wikidata.org/entity/Q12345", "Q12345", "Fixture Director",
                    "https://www.wikidata.org/entity/statement/Q424242-s5", ("https://www.wikidata.org/reference/r5",)),
                  WikidataMovieClaim("P161", "https://www.wikidata.org/entity/Q54321", "Q54321", "Fixture Cast",
                    "https://www.wikidata.org/entity/statement/Q424242-s6", ("https://www.wikidata.org/reference/r6",))]
        with conn.transaction():
            first = WikidataAssertionRepository(conn).persist_movie_claims("Q424242", claims, "2026-01-01T00:00:00Z")
        with conn.transaction():
            second = WikidataAssertionRepository(conn).persist_movie_claims("Q424242", claims, "2026-01-01T00:00:00Z")
        assert first["release_dates"] == 1 and first["languages"] == 1
        assert first["genres"] == 1 and first["directors"] == 1 and first["cast_skipped"] == 1
        assert second["unchanged"] is True
        assert conn.execute("SELECT value_date FROM movie_fact_assertions WHERE movie_id=%s AND fact_key='RELEASE_DATE' AND valid_to IS NULL", (movie_id,)).fetchone()[0].isoformat() == "2001-01-02"
        assert conn.execute("SELECT value_text FROM movie_fact_assertions WHERE movie_id=%s AND fact_key='ORIGINAL_LANGUAGE' AND valid_to IS NULL", (movie_id,)).fetchone()[0] == "en"
        assert conn.execute("SELECT count(*) FROM movie_taxonomy_assertions mta JOIN assertion_provenance ap ON ap.id=mta.provenance_id WHERE mta.movie_id=%s AND ap.origin='DATASET' AND mta.valid_to IS NULL", (movie_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_credits WHERE movie_id=%s AND credit_type='CREW' AND job='Director' AND valid_to IS NULL", (movie_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM person_names WHERE name='Fixture Director'").fetchone()[0] == 1
        assert conn.execute("""SELECT count(*) FROM evidence_records er JOIN source_records sr ON sr.id=er.source_record_id
            WHERE sr.catalog_source_id=%s AND sr.external_id='Q424242' AND position('statement=' in er.locator)>0""", (wikidata,)).fetchone()[0] == 6
        assert conn.execute("SELECT count(*) FROM source_usage_permissions WHERE catalog_source_id=%s", (wikidata,)).fetchone()[0] == 0


def test_wikidata_cli_commits_checkpoint_and_claims_after_initial_read(monkeypatch, db_connection):
    from argparse import Namespace
    import data_platform.cli.main as cli
    claim = WikidataMovieClaim("P577", "+2004-03-04T00:00:00Z", None, None,
        "https://www.wikidata.org/entity/statement/Q424243-s1", ("https://www.wikidata.org/reference/r1",), time_precision=11)

    class StubWikidataClient:
        def __init__(self, **_kwargs): pass
        def structured_movie_claims(self, qids, *, batch_size):
            return {qid: {"modified_at": "2026-01-01T00:00:00Z", "claims": [claim]} for qid in qids}
        def close(self): pass

    monkeypatch.setattr(cli, "database_connection", lambda: psycopg.connect(db_connection))
    monkeypatch.setattr(cli, "WikidataClient", StubWikidataClient)
    with psycopg.connect(db_connection) as conn:
        repo = IngestionRepository(conn)
        with conn.transaction():
            cmu = repo.ensure_cmu_source()
            item = CorpusRecord("994", "/m/exact-994", "CLI Fixture", None, (), "Plot.",
                "a"*64, "b"*64, 1, 1, "c"*64, "d"*64, "e"*64).normalized()
            repo.ingest_movie(cmu, item)
            movie_id = conn.execute("""SELECT movie_id::text FROM movie_source_links msl JOIN source_records sr
                ON sr.id=msl.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='994'""", (cmu,)).fetchone()[0]
            wikidata = repo.ensure_wikidata_source()
            repo.attach_wikidata_matches(wikidata, movie_id, "/m/exact-994", "Q424243",
                [("https://www.wikidata.org/entity/statement/Q424243-s0", "https://www.wikidata.org/reference/r0")])

    result = cli.run_wikidata(Namespace(wikidata_operation="enrich", limit=50, offset=0, execute=True, resume=True))
    assert result["status"] == "COMPLETED" and result["processed"] == 1
    with psycopg.connect(db_connection) as conn:
        assert conn.execute("SELECT count(*) FROM movie_fact_assertions WHERE fact_key='RELEASE_DATE' AND value_date='2004-03-04'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM ingestion_checkpoints WHERE job_key='wikidata-structured-claims-v1:0'").fetchone()[0] == 1
        assert conn.execute("SELECT status,records_updated,records_failed FROM ingestion_runs WHERE id=%s", (result["run_id"],)).fetchone() == ("COMPLETED", 1, 0)


def test_semantic_document_excludes_historical_future_and_rejected_assertions(db_connection):
    with psycopg.connect(db_connection) as conn:
        repo = IngestionRepository(conn)
        with conn.transaction():
            source = repo.ensure_source(policy="PERMITTED", attribution="fixture", terms_url="https://example.test/terms")
            repo.ingest_movie(source, movie(title="Temporal Film", provider_id=8800441))
            movie_id, source_record = conn.execute("SELECT msl.movie_id::text,sr.id::text FROM movie_source_links msl JOIN source_records sr ON sr.id=msl.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='8800441'", (source,)).fetchone()
            conn.execute("INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale) VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding',current_date,'reviewer','fixture')", (source,))
            conn.execute("INSERT INTO movie_titles(movie_id,title,normalized_title,locale,title_type,provenance_id,valid_from,valid_to) SELECT %s,'Historical Name','historical name','en-US','ALTERNATIVE',provenance_id,now()-interval '2 days',now()-interval '1 day' FROM movie_titles WHERE movie_id=%s AND title_type='PRIMARY' AND valid_to IS NULL", (movie_id, movie_id))
            title_prov = repo._provenance(source_record, "movie.title.future", "a"*64, "future-title")
            conn.execute("INSERT INTO movie_titles(movie_id,title,normalized_title,locale,title_type,provenance_id,valid_from) VALUES (%s,'Future Name','future name','en-US','ALTERNATIVE',%s,now()+interval '1 day')", (movie_id, title_prov))
            violence = conn.execute("SELECT id FROM content_dimensions WHERE dimension_key='violence'").fetchone()[0]
            old_prov = repo._provenance(source_record, "content.violence", "b"*64, "old-content")
            future_prov = repo._provenance(source_record, "content.violence", "c"*64, "future-content")
            conn.execute("UPDATE assertion_provenance SET review_state='ACCEPTED' WHERE id IN (%s,%s)", (old_prov, future_prov))
            conn.execute("INSERT INTO content_attribute_assertions(movie_id,content_dimension_id,intensity,provenance_id,valid_from,valid_to) VALUES (%s,%s,'NONE',%s,now()-interval '2 days',now()-interval '1 day'),(%s,%s,'STRONG',%s,now()+interval '1 day',NULL)", (movie_id, violence, old_prov, movie_id, violence, future_prov))
            category_id = conn.execute("SELECT id FROM taxonomy_categories WHERE category_key='theme'").fetchone()[0]
            term_id = conn.execute("INSERT INTO taxonomy_terms(category_id,term_key,display_name) VALUES (%s,'rejected-fixture','Rejected Fixture') RETURNING id", (category_id,)).fetchone()[0]
            rejected_prov = repo._provenance(source_record, "movie.theme.rejected", "d"*64, "rejected-theme")
            conn.execute("UPDATE assertion_provenance SET review_state='REJECTED' WHERE id=%s", (rejected_prov,))
            conn.execute("INSERT INTO movie_taxonomy_assertions(movie_id,taxonomy_term_id,provenance_id,valid_from) VALUES (%s,%s,%s,now())", (movie_id, term_id, rejected_prov))
        document = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", "temporal-test-v1")
        assert document is not None
        assert "Historical Name" not in document.document_text
        assert "Future Name" not in document.document_text
        assert "Violence: NONE" not in document.document_text
        assert "Violence: STRONG" not in document.document_text
        assert "Rejected Fixture" not in document.document_text


def test_enrichment_requires_purpose_permission_and_human_review(db_connection):
    overview = ("Two strangers work together to survive a long winter. Their journey explores trust, "
                "shared responsibility, and how cooperation can change a difficult situation. "
                "The story follows their decisions as conditions become more challenging.")
    output = {
        "candidates": [{"candidate_type": "TAXONOMY", "category_key": "theme", "term": "Resilience",
                        "polarity": "PRESENT", "assessment": "SUPPORTED", "confidence": 0.75,
                        "evidence": [{"assertion_id": "REPLACE", "quote": "work together to survive a long winter", "relation": "SUPPORTS"}]}]
    }
    with psycopg.connect(db_connection) as conn:
        ingest = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingest.ensure_source(policy="PERMITTED", attribution="TMDB attribution", terms_url="https://example.test/terms")
            ingest.ingest_movie(source_id, movie(overview=overview))
        movie_id = conn.execute("SELECT movie_id::text FROM movie_source_links LIMIT 1").fetchone()[0]
        enrichment = EnrichmentRepository(conn)
        assert enrichment.eligible_movies(10) == []
        unreviewed_id = conn.execute("SELECT id FROM movie_text_assertions WHERE movie_id=%s AND text_type='OVERVIEW' AND valid_to IS NULL", (movie_id,)).fetchone()[0]
        review_repo = AssertionReviewRepository(conn)
        with conn.transaction():
            accepted = review_repo.review(str(unreviewed_id), "ACCEPT", "reviewer-1", "Reviewed sourced overview")
        assert accepted["previous_state"] == "UNREVIEWED" and accepted["new_state"] == "ACCEPTED"
        assert enrichment.eligible_movies(10) == []
        with conn.transaction():
            conn.execute("INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale) VALUES (%s,'AI_ENRICHMENT','PERMITTED','https://example.test/ai-terms',CURRENT_DATE,'reviewer','Explicitly reviewed test permission')", (source_id,))
            category_id = conn.execute("SELECT id FROM taxonomy_categories WHERE category_key='theme'").fetchone()[0]
            conn.execute("INSERT INTO taxonomy_terms(category_id,term_key,display_name) VALUES (%s,'resilience','Resilience')", (category_id,))
        assert len(enrichment.eligible_movies(10)) == 1
        with conn.transaction():
            review_repo.review(str(unreviewed_id), "REJECT", "reviewer-2", "Rejected after evidence review")
        assert enrichment.eligible_movies(10) == []
        with conn.transaction():
            review_repo.review(str(unreviewed_id), "ACCEPT", "reviewer-3", "Reaccepted after second review")
        assert len(enrichment.eligible_movies(10)) == 1
        assertion_id = enrichment.assertions(movie_id)[0]["id"]
        output["candidates"][0]["evidence"][0]["assertion_id"] = assertion_id
        provider = MockModelProvider(json.dumps(output))
        with conn.transaction():
            run_id = enrichment.create_run({"test": True})
            model_version_id = enrichment.create_model_version(provider, "test")
            generated = enrichment.generate_for_movie(run_id, movie_id, provider, model_version_id, {"device": "cpu"})
        assert generated["status"] == "pending_review"
        candidate_id = conn.execute("SELECT id::text FROM enrichment_candidates").fetchone()[0]
        assert conn.execute("SELECT count(*) FROM enrichment_candidate_evidence WHERE candidate_id=%s", (candidate_id,)).fetchone()[0] == 1
        with conn.transaction():
            enrichment.review(candidate_id, "APPROVED", "reviewer-1", "Evidence checked")
        assert conn.execute("SELECT count(*) FROM movie_taxonomy_assertions a JOIN taxonomy_terms t ON t.id=a.taxonomy_term_id JOIN taxonomy_categories c ON c.id=t.category_id WHERE a.movie_id=%s AND c.category_key='theme'", (movie_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT review_state,reviewer FROM assertion_provenance WHERE id=(SELECT provenance_id FROM enrichment_candidates WHERE id=%s)", (candidate_id,)).fetchone() == ("ACCEPTED", "reviewer-1")
        assert conn.execute("SELECT count(*) FROM enrichment_review_events WHERE candidate_id=%s", (candidate_id,)).fetchone()[0] == 1


def test_assertion_review_is_scoped_audited_and_idempotent(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="fixture", terms_url="https://example.test/terms")
            ingestion.ingest_movie(source_id, movie(title="Review Fixture", provider_id=8800777))
            movie_id, source_record_id = conn.execute("""SELECT msl.movie_id::text,sr.id::text FROM movie_source_links msl
                JOIN source_records sr ON sr.id=msl.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='8800777'""", (source_id,)).fetchone()
            title_id, title_prov = conn.execute("""SELECT id::text,provenance_id FROM movie_titles
                WHERE movie_id=%s AND title_type='PRIMARY' AND valid_to IS NULL""", (movie_id,)).fetchone()
            overview_id, overview_prov = conn.execute("""SELECT id::text,provenance_id FROM movie_text_assertions
                WHERE movie_id=%s AND text_type='OVERVIEW' AND valid_to IS NULL""", (movie_id,)).fetchone()
            genre_id, genre_prov = conn.execute("""SELECT a.id::text,a.provenance_id FROM movie_taxonomy_assertions a
                JOIN taxonomy_terms t ON t.id=a.taxonomy_term_id JOIN taxonomy_categories c ON c.id=t.category_id
                WHERE a.movie_id=%s AND c.category_key='genre' LIMIT 1""", (movie_id,)).fetchone()
            conn.execute("UPDATE assertion_provenance SET origin='DATASET',review_state='UNREVIEWED' WHERE id=ANY(%s::uuid[])",
                         ([title_prov, overview_prov, genre_prov],))
        repository = AssertionReviewRepository(conn)
        assert len(repository.pending(25, source="tmdb")) == 3
        assert repository.inspect(title_id)["evidence_record_id"]
        with conn.transaction():
            title_result = repository.review(title_id, "ACCEPT", "catalog-reviewer", "Title matches cited source")
            overview_result = repository.review(overview_id, "REJECT", "catalog-reviewer", "Overview conflicts with evidence")
            genre_result = repository.review(genre_id, "NEEDS_REVIEW", "catalog-reviewer", "Genre mapping requires review")
            repeated = repository.review(title_id, "ACCEPT", "catalog-reviewer", "Title matches cited source")
        assert not title_result["idempotent"] and repeated["idempotent"]
        assert overview_result["new_state"] == "REJECTED"
        assert genre_result["new_state"] == "UNREVIEWED"
        history = repository.history(title_id)
        assert len(history) == 1
        assert history[0]["previous_state"] == "UNREVIEWED" and history[0]["new_state"] == "ACCEPTED"
        assert history[0]["reviewer"] == "catalog-reviewer" and history[0]["rationale"]
        assert history[0]["source_record_id"] == source_record_id
        assert conn.execute("SELECT count(*) FROM assertion_review_events WHERE movie_id=%s", (movie_id,)).fetchone()[0] == 3
        assert conn.execute("SELECT count(*) FROM source_usage_permissions WHERE catalog_source_id=%s", (source_id,)).fetchone()[0] == 0


def test_concurrent_assertion_reviews_serialize_and_keep_both_transitions(db_connection):
    with psycopg.connect(db_connection) as setup:
        ingestion = IngestionRepository(setup)
        with setup.transaction():
            source = ingestion.ensure_source(policy="PERMITTED", attribution="fixture", terms_url="https://example.test/terms")
            ingestion.ingest_movie(source, movie(provider_id=8800788))
            assertion_id, provenance_id = setup.execute("""SELECT a.id::text,a.provenance_id FROM movie_text_assertions a
                JOIN movie_source_links l ON l.movie_id=a.movie_id JOIN source_records sr ON sr.id=l.source_record_id
                WHERE sr.external_id='8800788' AND a.text_type='OVERVIEW' AND a.valid_to IS NULL""").fetchone()
            setup.execute("UPDATE assertion_provenance SET origin='DATASET',review_state='UNREVIEWED' WHERE id=%s", (provenance_id,))
    first = psycopg.connect(db_connection)
    second = psycopg.connect(db_connection)
    second_started = threading.Event()
    finished = threading.Event()
    output = []
    try:
        with first.transaction():
            first_result = AssertionReviewRepository(first).review(assertion_id, "ACCEPT", "reviewer-a", "First decision accepted")

            def competing_review():
                second_started.set()
                with second.transaction():
                    output.append(AssertionReviewRepository(second).review(
                        assertion_id, "REJECT", "reviewer-b", "Second reviewer disagrees"))
                finished.set()

            worker = threading.Thread(target=competing_review, daemon=True)
            worker.start()
            assert second_started.wait(2)
            time.sleep(0.2)
            assert not finished.is_set(), "second reviewer should wait for the provenance row lock"
        worker.join(timeout=5)
        assert finished.is_set()
        assert first_result["previous_state"] == "UNREVIEWED"
        assert output[0]["previous_state"] == "ACCEPTED"
        assert output[0]["new_state"] == "REJECTED"
        history = AssertionReviewRepository(second).history(assertion_id)
        assert [(row["previous_state"], row["new_state"]) for row in history] == [
            ("UNREVIEWED", "ACCEPTED"), ("ACCEPTED", "REJECTED")]
    finally:
        first.close()
        second.close()


def test_scoped_permission_resolution_and_revocation_history(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source = ingestion.ensure_source(policy="PERMITTED", attribution="fixture", terms_url="https://example.test/terms")
            ingestion.ingest_movie(source, movie(provider_id=8800881))
            ingestion.ingest_movie(source, movie(title="Second", provider_id=8800882))
            first_record, first_movie = conn.execute("""SELECT sr.id::text,msl.movie_id::text FROM source_records sr
                JOIN movie_source_links msl ON msl.source_record_id=sr.id WHERE sr.catalog_source_id=%s AND sr.external_id='8800881'""", (source,)).fetchone()
            second_record, second_movie = conn.execute("""SELECT sr.id::text,msl.movie_id::text FROM source_records sr
                JOIN movie_source_links msl ON msl.source_record_id=sr.id WHERE sr.catalog_source_id=%s AND sr.external_id='8800882'""", (source,)).fetchone()
            permissions = PermissionDecisionRepository(conn)
            permissions.decide(source_key="tmdb", purpose="AI_EMBEDDING", policy="PERMITTED", scope_type="SOURCE_RECORD",
                source_record_id=first_record, reviewer="reviewer", rationale="Scoped fixture decision")
        assert conn.execute("SELECT policy FROM cinesense_effective_usage_permission(%s,'AI_EMBEDDING',%s,%s,'MOVIE_TEXT')", (source, first_record, first_movie)).fetchone()[0] == "PERMITTED"
        assert conn.execute("SELECT count(*) FROM cinesense_effective_usage_permission(%s,'AI_EMBEDDING',%s,%s,'MOVIE_TEXT')", (source, second_record, second_movie)).fetchone()[0] == 0
        with conn.transaction():
            permissions.decide(source_key="tmdb", purpose="AI_EMBEDDING", policy="PROHIBITED", scope_type="SOURCE_RECORD",
                source_record_id=first_record, reviewer="reviewer", rationale="Revoked test permission")
        assert conn.execute("SELECT policy FROM cinesense_effective_usage_permission(%s,'AI_EMBEDDING',%s,%s,'MOVIE_TEXT')", (source, first_record, first_movie)).fetchone()[0] == "PROHIBITED"
        events = conn.execute("SELECT previous_policy,new_policy FROM source_usage_permission_events ORDER BY decided_at,id").fetchall()
        assert events == [(None, "PERMITTED"), ("PERMITTED", "PROHIBITED")]


def test_embedding_index_is_incremental_permission_gated_and_retrievable(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="test", terms_url="https://example.test/terms")
            ingestion.ingest_movie(source_id, movie(title="Jazzy Arrival", cast_name="Rajab", provider_id=8800456))
            movie_id = conn.execute("SELECT movie_id::text FROM movie_source_links WHERE source_record_id IN (SELECT id FROM source_records WHERE catalog_source_id=%s)", (source_id,)).fetchone()[0]
            conn.execute("UPDATE assertion_provenance SET origin='DATASET',review_state='ACCEPTED' WHERE id=(SELECT provenance_id FROM movie_text_assertions WHERE movie_id=%s AND text_type='OVERVIEW' AND valid_to IS NULL)", (movie_id,))
            documents = SemanticDocumentRepository(conn)
            assert documents.eligible_keys(10, locale="en-US") == []
            assert documents.permission_skips(10, locale="en-US") == 1
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_ENRICHMENT','PERMITTED','https://example.test/ai-terms',current_date,'test reviewer','explicit fixture permission')""", (source_id,))
        # Enrichment permission alone must never authorize semantic document construction.
        assert documents.eligible_keys(10, locale="en-US") == []
        assert documents.permission_skips(10, locale="en-US") == 1
        with conn.transaction():
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding-terms',current_date,'test reviewer','explicit embedding permission')""", (source_id,))
            run_id = conn.execute("INSERT INTO ingestion_runs(catalog_source_id,job_type,status) VALUES (NULL,'ENRICH','RUNNING') RETURNING id").fetchone()[0]
            model_id = conn.execute("INSERT INTO model_versions(provider,model_name,immutable_revision,task) VALUES ('test','pending-annotation','revision','classification') RETURNING id").fetchone()[0]
            generation_id = conn.execute("""INSERT INTO enrichment_generations(run_id,movie_id,model_version_id,fingerprint,prompt_version,configuration,status)
                VALUES (%s,%s,%s,%s,'test-prompt','{}','PENDING_REVIEW') RETURNING id""", (run_id, movie_id, model_id, "b" * 64)).fetchone()[0]
            permission_snapshot = conn.execute("""SELECT jsonb_build_object(mta.id::text,jsonb_build_object(
                'source_record_id',sr.id::text,'source_payload_sha256',encode(sr.payload_sha256,'hex'),
                'permission_id',sup.id::text,'permission_updated_at',sup.updated_at::text))
                FROM movie_text_assertions mta JOIN assertion_provenance ap ON ap.id=mta.provenance_id
                JOIN evidence_records er ON er.id=ap.evidence_record_id JOIN source_records sr ON sr.id=er.source_record_id
                JOIN cinesense_effective_usage_permission(sr.catalog_source_id,'AI_ENRICHMENT',sr.id,mta.movie_id,'MOVIE_TEXT') sup ON sup.policy='PERMITTED'
                WHERE mta.movie_id=%s AND mta.text_type='OVERVIEW' AND mta.valid_to IS NULL""", (movie_id,)).fetchone()[0]
            conn.execute("UPDATE enrichment_generations SET permission_snapshots=%s WHERE id=%s", (json.dumps(permission_snapshot), generation_id))
            pending_provenance = conn.execute("""INSERT INTO assertion_provenance(model_version_id,origin,review_state,prompt_version)
                VALUES (%s,'MODEL_INFERENCE','UNREVIEWED','test-prompt') RETURNING id""", (model_id,)).fetchone()[0]
            theme_id = conn.execute("""INSERT INTO taxonomy_terms(category_id,term_key,display_name)
                SELECT id,'pending-annotation','Pending Annotation' FROM taxonomy_categories WHERE category_key='theme' RETURNING id""").fetchone()[0]
            candidate_id = conn.execute("""INSERT INTO enrichment_candidates(generation_id,movie_id,candidate_type,taxonomy_category_key,
                taxonomy_term_id,polarity,evidence_assessment,provenance_id,status)
                VALUES (%s,%s,'TAXONOMY','theme',%s,'PRESENT','SUPPORTED',%s,'PENDING_REVIEW') RETURNING id""",
                         (generation_id, movie_id, theme_id, pending_provenance)).fetchone()[0]

        settings = EmbeddingSettings(provider="mock", model_id="test/mock-2d", revision="a" * 40,
                                     dimensions=2, pooling="mean", template_version="movie-narrative-test-v1")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])
        document = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", settings.template_version)
        assert document is not None
        assert "Pending Annotation" not in document.document_text
        text_row = conn.execute("SELECT id::text,encode(content_sha256,'hex') FROM movie_text_assertions WHERE movie_id=%s AND text_type='OVERVIEW' AND valid_to IS NULL", (movie_id,)).fetchone()
        quote_hash = hashlib.sha256(b"A sourced").hexdigest()
        with conn.transaction():
            conn.execute("""INSERT INTO enrichment_candidate_evidence(candidate_id,movie_text_assertion_id,quote_start,quote_end,
                quote_sha256,input_sha256,relation) VALUES (%s,%s,0,9,%s,%s,'SUPPORTS')""",
                         (candidate_id, text_row[0], quote_hash, text_row[1]))
            EnrichmentRepository(conn).review(str(candidate_id), "APPROVED", "reviewer-1", "fixture evidence checked")
        document = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", settings.template_version)
        assert document is not None and "Pending Annotation" in document.document_text
        assert any(trace.enrichment_permission_id for trace in document.sources), document.sources
        for trace in document.sources:
            assert conn.execute("""SELECT 1 FROM source_records sr JOIN catalog_sources cs ON cs.id=sr.catalog_source_id
                JOIN source_usage_permissions sup ON sup.id=%s AND sup.catalog_source_id=cs.id
                WHERE sr.id=%s AND sr.catalog_source_id=%s AND cs.content_policy='PERMITTED'
                  AND sup.purpose='AI_EMBEDDING' AND sup.policy='PERMITTED'
                  AND cs.updated_at=%s::timestamptz AND sup.updated_at=%s::timestamptz
                  AND sr.payload_sha256 IS NOT DISTINCT FROM %s""",
                (trace.permission_id, trace.source_record_id, trace.catalog_source_id, trace.source_policy_updated_at,
                 trace.permission_updated_at, bytes.fromhex(trace.payload_sha256) if trace.payload_sha256 else None)).fetchone(), trace
        provider = MockEmbeddingProvider({document.document_text: [1.0, 0.0]}, {"relationship search": [1.0, 0.0], "ja": [1.0, 0.0]})

        dry = EmbeddingIndexPipeline(conn).run(space["id"], limit=10, execute=False)
        assert dry["writes"] == 0 and dry["model_loaded"] is False
        first = EmbeddingIndexPipeline(conn, provider).run(space["id"], limit=10, execute=True)
        assert first["vectors_inserted"] == 1, {"result": first, "document_failure": conn.execute("SELECT failure_category,error_summary FROM embedding_document_failures WHERE embedding_space_id=%s", (space["id"],)).fetchall()}
        second = EmbeddingIndexPipeline(conn, provider).run(space["id"], limit=10, execute=True)
        assert second["vectors_inserted"] == 0

        current_space = spaces.get_space(space["id"])
        repository = RetrievalRepository(conn)
        semantic = repository.semantic([1.0, 0.0], current_space,
                                       {"release_year_from": 2020, "genres": ["Adventure"]}, 10)
        english = repository.semantic([1.0, 0.0], current_space, {"language": "en"}, 10)
        wrong_language = repository.semantic([1.0, 0.0], current_space, {"language": "fr"}, 10)
        excluded_tag = repository.semantic([1.0, 0.0], current_space,
                                           {"excluded_genre_groups": [["adventure"]]}, 10)
        lexical_excluded = repository.lexical("jazzy", current_space,
                                              {"excluded_genre_groups": [["adventure"]]}, 10)
        lexical = repository.lexical("jaz", current_space, {}, 10)
        short_prefix = repository.lexical("ja", current_space, {}, 10)
        assert semantic[0]["movie_id"] == movie_id
        assert english[0]["movie_id"] == movie_id
        assert wrong_language == []
        assert excluded_tag == []
        assert lexical_excluded == []
        assert lexical[0]["movie_id"] == movie_id
        assert "title" in lexical[0]["matched_fields"]
        assert short_prefix[0]["movie_id"] == movie_id
        assert "cast_member" in short_prefix[0]["matched_fields"]
        with pytest.raises(ValueError, match="dimensions"):
            repository.semantic([1.0], current_space, {}, 10)

        overview_id = conn.execute("SELECT id::text FROM movie_text_assertions WHERE movie_id=%s AND text_type='OVERVIEW' AND valid_to IS NULL", (movie_id,)).fetchone()[0]
        with conn.transaction():
            AssertionReviewRepository(conn).review(overview_id, "REJECT", "reviewer", "Rejected stale overview claim")
        assert repository.semantic([1.0, 0.0], current_space, {}, 10) == []
        assert repository.lexical("ja", current_space, {}, 10) == []
        assert RetrievalService(conn, provider).search(RetrievalRequest(
            query="ja", embedding_space_id=space["id"], mode="hybrid"))["results"] == []
        assert conn.execute("SELECT count(*) FROM evidence_records er JOIN assertion_provenance ap ON ap.evidence_record_id=er.id WHERE ap.review_state='REJECTED'").fetchone()[0] == 1

        source_record = conn.execute("SELECT id::text FROM source_records WHERE catalog_source_id=%s AND external_id='8800456'", (source_id,)).fetchone()[0]
        scoped = PermissionDecisionRepository(conn)
        with conn.transaction():
            scoped.decide(source_key="tmdb", purpose="AI_EMBEDDING", policy="PROHIBITED", scope_type="SOURCE_RECORD",
                          source_record_id=source_record, reviewer="reviewer", rationale="Scoped revocation fixture")
        assert repository.semantic([1.0, 0.0], current_space, {}, 10) == []
        assert repository.lexical("ja", current_space, {}, 10) == []
        assert RetrievalService(conn, provider).search(RetrievalRequest(
            query="ja", embedding_space_id=space["id"], mode="hybrid"))["results"] == []
        with conn.transaction():
            scoped.decide(source_key="tmdb", purpose="AI_EMBEDDING", policy="PERMITTED", scope_type="SOURCE_RECORD",
                          source_record_id=source_record, reviewer="reviewer", rationale="Regrant creates new epoch")
        assert repository.semantic([1.0, 0.0], current_space, {}, 10) == []

        conn.execute("UPDATE source_usage_permissions SET policy='PROHIBITED',updated_at=now() WHERE catalog_source_id=%s AND purpose='AI_ENRICHMENT'", (source_id,))
        assert repository.semantic([1.0, 0.0], current_space, {}, 10) == []
        assert repository.lexical("ja", current_space, {}, 10) == []
        hybrid = RetrievalService(conn, provider).search(RetrievalRequest(
            query="ja", embedding_space_id=space["id"], mode="hybrid"))
        assert hybrid["results"] == []
        # A later grant is a new permission epoch and cannot reactivate old vectors.
        conn.execute("UPDATE source_usage_permissions SET policy='PERMITTED' WHERE catalog_source_id=%s AND purpose='AI_ENRICHMENT'", (source_id,))
        assert repository.semantic([1.0, 0.0], current_space, {}, 10) == []
        conn.execute("UPDATE catalog_sources SET content_policy='PROHIBITED' WHERE id=%s", (source_id,))
        assert repository.semantic([1.0, 0.0], current_space, {}, 10) == []
        conn.execute("UPDATE catalog_sources SET content_policy='PERMITTED' WHERE id=%s", (source_id,))
        assert repository.semantic([1.0, 0.0], current_space, {}, 10) == []
        assert spaces.cleanup_ineligible_documents() == 1
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM movie_semantic_documents WHERE movie_id=%s AND document_text IS NULL AND stale", (movie_id,)).fetchone()[0] == 1


def test_unreviewed_cmu_claims_embed_only_after_explicit_source_permission(db_connection):
    from datetime import date

    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_cmu_source()
            record = CorpusRecord("812345", "/m/unreviewed_fixture", "CMU Fixture", date(2005, 1, 1),
                (("/m/drama", "Drama"),), "A documented source plot summary.", "a" * 64, "b" * 64,
                1, 1, "c" * 64, "d" * 64, "e" * 64).normalized()
            ingestion.ingest_movie(source_id, record)
            movie_id = conn.execute("SELECT movie_id::text FROM movie_source_links WHERE source_record_id IN (SELECT id FROM source_records WHERE catalog_source_id=%s) LIMIT 1", (source_id,)).fetchone()[0]
            assert conn.execute("SELECT count(*) FROM assertion_provenance WHERE origin='DATASET' AND review_state='UNREVIEWED'").fetchone()[0] >= 4
            documents = SemanticDocumentRepository(conn)
            assert documents.eligible_keys(10, locale="en") == []
            assert conn.execute("SELECT count(*) FROM source_usage_permissions WHERE catalog_source_id=%s", (source_id,)).fetchone()[0] == 0
        with conn.transaction():
            PermissionDecisionRepository(conn).decide(source_key="cmu-movie-summary-corpus", purpose="AI_EMBEDDING",
                policy="PERMITTED", scope_type="CATALOG_SOURCE", reviewer="rights-reviewed fixture",
                rationale="Test-only explicit source embedding permission.")

        assert documents.eligible_keys(10, locale="en") == [(movie_id, "en")]
        settings = EmbeddingSettings(provider="mock", model_id="test/mock-cmu", revision="a" * 40,
            dimensions=2, pooling="mean", template_version="movie-narrative-test-v1", document_locale="en")
        repository = EmbeddingRepository(conn)
        with conn.transaction():
            space = repository.create_space(settings, settings.revision)
            repository.activate_space(space["id"])
        document = documents.build_one(movie_id, "en", settings.template_version)
        assert document is not None
        assert "Genres:\nDrama" in document.document_text
        assert all(item["origin"] == "DATASET" and item["review_state"] == "UNREVIEWED" for item in document.assertions)
        assert conn.execute("SELECT count(*) FROM assertion_provenance WHERE origin='DATASET' AND review_state='UNREVIEWED'").fetchone()[0] >= 4
        conn.commit()

        result = EmbeddingIndexPipeline(conn, MockEmbeddingProvider({document.document_text: [1.0, 0.0]})).run(
            space["id"], limit=10, execute=True)
        assert result["vectors_inserted"] == 1 and result["failed"] == 0 and result["status"] == "COMPLETED"
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM semantic_document_assertions WHERE semantic_document_id=(SELECT id FROM movie_semantic_documents WHERE movie_id=%s)", (movie_id,)).fetchone()[0] >= 4

        with conn.transaction():
            conn.execute("UPDATE assertion_provenance SET review_state='REJECTED' WHERE origin='DATASET'")
        retrieval = RetrievalRepository(conn)
        assert retrieval.evidence_for_movie(movie_id, settings.template_version) == []
        with conn.transaction():
            assert repository.cleanup_ineligible_documents() == 1
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 0


def test_embedding_failures_retry_checkpoint_resume_and_version_isolation(db_connection):
    class FailedProvider:
        dimensions = 2

        def embed_documents(self, texts):
            raise RuntimeError("temporary local inference failure")

        def embed_queries(self, texts):
            raise RuntimeError("not used")

    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="test", terms_url="https://example.test/terms")
            ingestion.ingest_movie(source_id, movie(title="Recovery Feature", provider_id=8800654))
            movie_id = conn.execute("SELECT movie_id::text FROM movie_source_links WHERE source_record_id IN (SELECT id FROM source_records WHERE catalog_source_id=%s)", (source_id,)).fetchone()[0]
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding-terms',current_date,'test reviewer','explicit embedding permission')""", (source_id,))

        settings = EmbeddingSettings(provider="mock", model_id="test/model-a", revision="a" * 40,
                                     dimensions=2, pooling="mean", template_version="test-template-a")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])
        document = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", settings.template_version)
        assert document is not None

        dry = EmbeddingIndexPipeline(conn).run(space["id"], limit=1, execute=False)
        assert dry["writes"] == 0 and dry["eligible_documents"] == 1
        failed = EmbeddingIndexPipeline(conn, FailedProvider()).run(space["id"], limit=1, execute=True)
        assert failed["failed"] == 1 and failed["status"] == "PARTIAL"
        assert conn.execute("SELECT status,attempt_count FROM embedding_index_failures WHERE embedding_space_id=%s", (space["id"],)).fetchone() == ("OPEN", 1)

        good_provider = MockEmbeddingProvider({document.document_text: [1.0, 0.0]})
        retried = EmbeddingIndexPipeline(conn, good_provider).run(space["id"], limit=1, execute=True, retry_failures=True)
        assert retried["vectors_inserted"] == 1 and retried["failed"] == 0
        assert conn.execute("SELECT status,attempt_count FROM embedding_index_failures WHERE embedding_space_id=%s", (space["id"],)).fetchone() == ("RESOLVED", 1)

        repeated = EmbeddingIndexPipeline(conn, good_provider).run(space["id"], limit=1, execute=True)
        assert repeated["vectors_inserted"] == 0 and repeated["documents_unchanged"] == 1
        with conn.transaction():
            conn.execute("UPDATE ingestion_runs SET status='RUNNING',finished_at=NULL WHERE id=(SELECT run_id FROM embedding_index_checkpoints WHERE embedding_space_id=%s)", (space["id"],))
            conn.execute("UPDATE embedding_index_checkpoints SET last_document_id=NULL WHERE embedding_space_id=%s", (space["id"],))
        resumed = EmbeddingIndexPipeline(conn, good_provider).run(space["id"], limit=1, execute=True)
        assert resumed["resumed"] is True and resumed["vectors_inserted"] == 0

        next_settings = EmbeddingSettings(provider="mock", model_id="test/model-b", revision="b" * 40,
                                          dimensions=2, pooling="mean", template_version="test-template-b")
        with conn.transaction():
            next_space = spaces.create_space(next_settings, next_settings.revision)
            spaces.activate_space(next_space["id"])
        next_document = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", next_settings.template_version)
        next_provider = MockEmbeddingProvider({next_document.document_text: [0.0, 1.0]})
        migrated = EmbeddingIndexPipeline(conn, next_provider).run(next_space["id"], limit=1, execute=True)
        assert migrated["vectors_inserted"] == 1
        assert next_space["id"] != space["id"]
        assert conn.execute("SELECT count(DISTINCT embedding_space_id) FROM movie_embeddings WHERE semantic_document_id IN (SELECT id FROM movie_semantic_documents WHERE movie_id=%s)", (movie_id,)).fetchone()[0] == 2

        current_space = spaces.get_space(space["id"])
        repository = RetrievalRepository(conn)
        assert repository.semantic([1.0, 0.0], current_space, {}, 10)[0]["movie_id"] == movie_id
        with pytest.raises(ValueError, match="dimensions"):
            repository.semantic([1.0], current_space, {}, 10)

        incompatible_settings = EmbeddingSettings(provider="mock", model_id="test/model-c", revision="c" * 40,
                                                  dimensions=3, pooling="mean", template_version="test-template-c")
        with conn.transaction():
            incompatible_space = spaces.create_space(incompatible_settings, incompatible_settings.revision)
            spaces.activate_space(incompatible_space["id"])
        incompatible_doc = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", incompatible_settings.template_version)
        wrong_dimension_provider = MockEmbeddingProvider({incompatible_doc.document_text: [1.0, 0.0]})
        rejected = EmbeddingIndexPipeline(conn, wrong_dimension_provider).run(incompatible_space["id"], limit=1, execute=True)
        assert rejected["failed"] == 1
        assert conn.execute("SELECT failure_category FROM embedding_index_failures WHERE embedding_space_id=%s", (incompatible_space["id"],)).fetchone()[0] == "INVALID_VECTOR"
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (incompatible_space["id"],)).fetchone()[0] == 0

        conn.execute("UPDATE source_usage_permissions SET policy='PROHIBITED',updated_at=now() WHERE catalog_source_id=%s AND purpose='AI_EMBEDDING'", (source_id,))
        assert repository.semantic([1.0, 0.0], current_space, {}, 10) == []
        assert spaces.cleanup_ineligible_documents() == 3
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id IN (%s,%s,%s)", (space["id"], next_space["id"], incompatible_space["id"])).fetchone()[0] == 0


def test_changed_movie_input_creates_new_hash_and_reembedding(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="test", terms_url="https://example.test/terms")
            ingestion.ingest_movie(source_id, movie(title="Hash Feature", overview="Original permitted overview.", provider_id=8800789))
            movie_id = conn.execute("SELECT movie_id::text FROM movie_source_links WHERE source_record_id IN (SELECT id FROM source_records WHERE catalog_source_id=%s)", (source_id,)).fetchone()[0]
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding-terms',current_date,'test reviewer','explicit embedding permission')""", (source_id,))
        settings = EmbeddingSettings(provider="mock", model_id="test/hash-model", revision="d" * 40,
                                     dimensions=2, pooling="mean", template_version="test-hash-template")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])
        documents = SemanticDocumentRepository(conn)
        original = documents.build_one(movie_id, "en-US", settings.template_version)
        assert original is not None
        original_provider = MockEmbeddingProvider({original.document_text: [1.0, 0.0]})
        first = EmbeddingIndexPipeline(conn, original_provider).run(space["id"], limit=1, execute=True)
        assert first["vectors_inserted"] == 1
        with conn.transaction():
            ingestion.ingest_movie(source_id, movie(title="Hash Feature Revised", overview="Updated permitted overview with new details.", provider_id=8800789))
        changed = documents.build_one(movie_id, "en-US", settings.template_version)
        assert changed is not None
        assert changed.content_sha256 != original.content_sha256
        assert changed.document_fingerprint != original.document_fingerprint
        revised_provider = MockEmbeddingProvider({changed.document_text: [0.0, 1.0]})
        updated = EmbeddingIndexPipeline(conn, revised_provider).run(space["id"], limit=1, execute=True)
        assert updated["vectors_inserted"] == 1
        assert conn.execute("SELECT count(*) FROM movie_semantic_documents WHERE movie_id=%s AND stale", (movie_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 1


def test_retrieval_evidence_association_does_not_require_embedding(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="evidence fixture",
                                                terms_url="https://example.test/terms")
            ingestion.ingest_movie(source_id, movie(title="Lexical Evidence Feature", provider_id=8800788))
            movie_id = conn.execute("SELECT movie_id::text FROM movie_source_links WHERE source_record_id IN "
                                    "(SELECT id FROM source_records WHERE catalog_source_id=%s)",
                                    (source_id,)).fetchone()[0]
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,
                reviewed_on,reviewed_by,rationale) VALUES (%s,'AI_EMBEDDING','PERMITTED',
                'https://example.test/embedding',current_date,'reviewer','isolated retrieval fixture')""",
                (source_id,))

        settings = EmbeddingSettings(provider="mock", model_id="test/evidence-association", revision="f" * 40,
                                     dimensions=2, pooling="mean", template_version="evidence-association-v1")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])

        docs = SemanticDocumentRepository(conn)
        document = docs.build_one(movie_id, "en-US", settings.template_version)
        assert document is not None and document.evidence_ids
        with conn.transaction():
            document_id, created = spaces.persist_document(document)
        assert created

        repository = RetrievalRepository(conn)
        active_space = spaces.get_space(space["id"])
        lexical = repository.lexical("Lexical Evidence Feature", active_space, {}, 10)
        assert [row["movie_id"] for row in lexical] == [movie_id]
        assert repository.lexical("Lexical Evidence Featurz", active_space, {}, 10)[0]["movie_id"] == movie_id
        # A common-token overlap must not produce an unrelated title result.
        assert repository.lexical("The Matrix", active_space, {}, 10) == []
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE semantic_document_id=%s", (document_id,)).fetchone()[0] == 0

        lexical_evidence = repository.evidence_for_movie(movie_id, settings.template_version)
        expected_ids = sorted(document.evidence_ids)
        assert sorted({row["evidence_id"] for row in lexical_evidence}) == expected_ids
        assert all(row["semantic_document_id"] == document_id for row in lexical_evidence)
        assert len(lexical_evidence) == len({row["evidence_id"] for row in lexical_evidence})

        # An otherwise matching document with no evidence is not given synthetic refs.
        conn.execute("DELETE FROM movie_semantic_document_evidence WHERE semantic_document_id=%s", (document_id,))
        assert repository.lexical("Lexical Evidence Feature", active_space, {}, 10)
        assert repository.evidence_for_movie(movie_id, settings.template_version) == []
        for evidence_id in document.evidence_ids:
            conn.execute("INSERT INTO movie_semantic_document_evidence(semantic_document_id,evidence_record_id) "
                         "VALUES (%s,%s) ON CONFLICT DO NOTHING", (document_id, evidence_id))

        provider = MockEmbeddingProvider({document.document_text: [1.0, 0.0]}, {"Lexical Evidence Feature": [1.0, 0.0]})
        indexed = EmbeddingIndexPipeline(conn, provider).run(space["id"], limit=1, execute=True)
        assert indexed["vectors_inserted"] == 1
        semantic = repository.semantic([1.0, 0.0], active_space, {}, 10)
        hybrid = RetrievalService(conn, provider).search(RetrievalRequest(
            query="Lexical Evidence Feature", embedding_space_id=space["id"], mode="hybrid"))
        assert semantic[0]["movie_id"] == movie_id
        assert hybrid["results"][0]["movie_id"] == movie_id
        assert repository.evidence_for_movie(movie_id, settings.template_version) == lexical_evidence

        # Revoking embedding permission invalidates both retrieval and evidence lookup.
        conn.execute("UPDATE source_usage_permissions SET policy='PROHIBITED',updated_at=now() "
                     "WHERE catalog_source_id=%s AND purpose='AI_EMBEDDING'", (source_id,))
        assert repository.lexical("Lexical Evidence Feature", active_space, {}, 10) == []
        assert repository.semantic([1.0, 0.0], active_space, {}, 10) == []
        assert RetrievalService(conn, provider).search(RetrievalRequest(
            query="Lexical Evidence Feature", embedding_space_id=space["id"], mode="hybrid"))["results"] == []
        assert repository.evidence_for_movie(movie_id, settings.template_version) == []


def test_index_limit_is_a_hard_cap_for_one_run(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="test", terms_url="https://example.test/terms")
            for provider_id, title in ((8800901, "Limit One"), (8800902, "Limit Two"), (8800903, "Limit Three")):
                ingestion.ingest_movie(source_id, movie(title=title, provider_id=provider_id))
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding-terms',current_date,'test reviewer','explicit embedding permission')""", (source_id,))

        settings = EmbeddingSettings(provider="mock", model_id="test/limit-model", revision="e" * 40,
                                     dimensions=2, pooling="mean", template_version="test-limit-template")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])
        document_repository = SemanticDocumentRepository(conn)
        keys = document_repository.eligible_keys(3, locale="en-US")
        assert len(document_repository.eligible_keys(1, locale="en-US", offset=1)) == 1
        assert document_repository.eligible_keys(1, locale="en-US", offset=1)[0] != keys[0]
        docs = [SemanticDocumentRepository(conn).build_one(movie_id, locale, settings.template_version) for movie_id, locale in keys]
        assert all(doc is not None for doc in docs)
        provider = MockEmbeddingProvider({doc.document_text: [1.0, 0.0] for doc in docs})
        result = EmbeddingIndexPipeline(conn, provider).run(space["id"], limit=1, execute=True, offset=1)
        assert result["eligible_documents"] == 1
        assert result["vectors_inserted"] == 1
        assert conn.execute("SELECT count(*) FROM movie_semantic_documents").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 1


def test_interrupted_run_resumes_after_last_committed_batch(db_connection):
    class InterruptAfterFirstBatch:
        dimensions = 2

        def __init__(self, mapping):
            self.mapping = mapping
            self.calls = 0

        def embed_documents(self, texts):
            self.calls += 1
            if self.calls == 2:
                raise SystemExit("simulated process interruption")
            return [self.mapping[text] for text in texts]

        def embed_queries(self, texts):
            raise AssertionError("query embedding is not used")

    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="test", terms_url="https://example.test/terms")
            for provider_id, title in ((8800911, "Resume One"), (8800912, "Resume Two")):
                ingestion.ingest_movie(source_id, movie(title=title, provider_id=provider_id))
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding-terms',current_date,'test reviewer','explicit embedding permission')""", (source_id,))

        settings = EmbeddingSettings(provider="mock", model_id="test/resume-model", revision="f" * 40,
                                     dimensions=2, batch_size=1, pooling="mean", template_version="test-resume-template")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])
        documents = SemanticDocumentRepository(conn)
        docs = [documents.build_one(movie_id, locale, settings.template_version)
                for movie_id, locale in documents.eligible_keys(2, locale="en-US")]
        assert len(docs) == 2 and all(doc is not None for doc in docs)
        vectors = {doc.document_text: [1.0, 0.0] for doc in docs}
        with pytest.raises(SystemExit, match="simulated process interruption"):
            EmbeddingIndexPipeline(conn, InterruptAfterFirstBatch(vectors)).run(space["id"], limit=2, execute=True)
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT status FROM ingestion_runs WHERE id=(SELECT run_id FROM embedding_index_checkpoints WHERE embedding_space_id=%s)", (space["id"],)).fetchone()[0] == "RUNNING"

        resumed = EmbeddingIndexPipeline(conn, MockEmbeddingProvider(vectors)).run(space["id"], limit=2, execute=True)
        assert resumed["resumed"] is True
        assert resumed["vectors_inserted"] == 1
        assert resumed["failed"] == 0
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 2


def test_vector_insert_failure_rolls_back_batch_and_retry_resolves_failures(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="test", terms_url="https://example.test/terms")
            for provider_id, title in ((8800981, "Failure One"), (8800982, "Failure Two")):
                ingestion.ingest_movie(source_id, movie(title=title, provider_id=provider_id))
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding',current_date,'reviewer','test')""", (source_id,))
        settings = EmbeddingSettings(provider="mock", model_id="test/db-failure", revision="1" * 40,
                                     dimensions=2, batch_size=2, pooling="mean", template_version="db-failure-v1")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])
        docs = [SemanticDocumentRepository(conn).build_one(movie_id, locale, settings.template_version)
                for movie_id, locale in SemanticDocumentRepository(conn).eligible_keys(2, locale="en-US")]
        assert len(docs) == 2 and all(docs)
        provider = MockEmbeddingProvider({doc.document_text: [1.0, 0.0] for doc in docs})
        conn.execute("CREATE SEQUENCE cinesense_test_vector_insert_seq")
        conn.execute("""CREATE FUNCTION cinesense_test_fail_second_vector() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF nextval('cinesense_test_vector_insert_seq')=2 THEN RAISE EXCEPTION 'injected vector insert failure'; END IF;
            RETURN NEW; END $$""")
        conn.execute("""CREATE TRIGGER cinesense_test_vector_failure BEFORE INSERT ON movie_embeddings
            FOR EACH ROW EXECUTE FUNCTION cinesense_test_fail_second_vector()""")
        failed = EmbeddingIndexPipeline(conn, provider).run(space["id"], limit=2, execute=True)
        assert failed["failed"] == 2 and failed["status"] == "PARTIAL"
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 0
        checkpoint = conn.execute("SELECT last_document_id::text FROM embedding_index_checkpoints WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0]
        doc_ids = sorted(doc_id for doc_id, in conn.execute("SELECT id::text FROM movie_semantic_documents WHERE template_version=%s", (settings.template_version,)).fetchall())
        assert checkpoint == doc_ids[-1]
        assert conn.execute("SELECT count(*) FROM embedding_index_failures WHERE embedding_space_id=%s AND status='OPEN'", (space["id"],)).fetchone()[0] == 2

        conn.execute("DROP TRIGGER cinesense_test_vector_failure ON movie_embeddings")
        conn.execute("DROP FUNCTION cinesense_test_fail_second_vector()")
        conn.execute("DROP SEQUENCE cinesense_test_vector_insert_seq")
        retried = EmbeddingIndexPipeline(conn, provider).run(space["id"], limit=2, execute=True, retry_failures=True)
        assert retried["vectors_inserted"] == 2 and retried["failed"] == 0
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE embedding_space_id=%s", (space["id"],)).fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM embedding_index_failures WHERE embedding_space_id=%s AND status='OPEN'", (space["id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM embedding_index_failures WHERE embedding_space_id=%s AND status='RESOLVED' AND attempt_count=1", (space["id"],)).fetchone()[0] == 2


def test_multi_source_permission_revocation_hides_all_retrieval_and_requires_reindex(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            primary_source = ingestion.ensure_source(policy="PERMITTED", attribution="primary fixture", terms_url="https://example.test/terms")
            ingestion.ingest_movie(primary_source, movie(title="Multi Source Feature", provider_id=8800983))
            movie_id, primary_record = conn.execute("""SELECT msl.movie_id::text,sr.id::text FROM movie_source_links msl
                JOIN source_records sr ON sr.id=msl.source_record_id WHERE sr.catalog_source_id=%s AND sr.external_id='8800983'""", (primary_source,)).fetchone()
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding',current_date,'reviewer','explicit test permission')""", (primary_source,))
            secondary_source = conn.execute("""INSERT INTO catalog_sources(source_key,display_name,source_type,content_policy)
                VALUES ('secondary-fixture','Secondary fixture','PUBLIC_DATASET','PERMITTED') RETURNING id::text""").fetchone()[0]
            secondary_record = conn.execute("""INSERT INTO source_records(catalog_source_id,entity_type,external_id,payload_sha256)
                VALUES (%s,'MOVIE','secondary-8800983',decode(repeat('d',64),'hex')) RETURNING id::text""", (secondary_source,)).fetchone()[0]
            secondary_permission_id = conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding',current_date,'reviewer','explicit test permission') RETURNING id::text""", (secondary_source,)).fetchone()[0]
            evidence = conn.execute("INSERT INTO evidence_records(source_record_id,evidence_key,locator) VALUES (%s,'alternate-title','fixture') RETURNING id::text", (secondary_record,)).fetchone()[0]
            provenance = conn.execute("INSERT INTO assertion_provenance(evidence_record_id,origin,review_state) VALUES (%s,'DATASET','ACCEPTED') RETURNING id::text", (evidence,)).fetchone()[0]
            conn.execute("INSERT INTO movie_source_links(source_record_id,movie_id,linked_by_provenance_id) VALUES (%s,%s,%s)", (secondary_record,movie_id,provenance))
            conn.execute("""INSERT INTO movie_titles(movie_id,title,normalized_title,locale,title_type,provenance_id)
                VALUES (%s,'Secondary Name','secondary name','en-US','ALTERNATIVE',%s)""", (movie_id,provenance))
        settings = EmbeddingSettings(provider="mock", model_id="test/multi-source", revision="2" * 40,
                                     dimensions=2, pooling="mean", template_version="multi-source-v1")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])
        document = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", settings.template_version)
        assert document is not None
        failed_run_id = conn.execute("""INSERT INTO ingestion_runs(catalog_source_id,job_type,status,finished_at)
            VALUES (NULL,'INDEX','COMPLETED',now()) RETURNING id""").fetchone()[0]
        conn.execute("""INSERT INTO embedding_document_failures(run_id,embedding_space_id,movie_id,failure_category,error_summary)
            VALUES (%s,%s,%s,'PERSISTENCE','transient fixture failure')""", (failed_run_id, space["id"], movie_id))
        trace_ids = {trace.source_record_id for trace in document.sources}
        assert {primary_record, secondary_record} <= trace_ids
        provider = MockEmbeddingProvider({document.document_text: [1.0, 0.0]}, {"secondary name": [1.0, 0.0]})
        assert EmbeddingIndexPipeline(conn, provider).run(space["id"], limit=2, execute=True)["vectors_inserted"] == 1
        assert conn.execute("SELECT status FROM embedding_document_failures WHERE embedding_space_id=%s AND movie_id=%s", (space["id"], movie_id)).fetchone()[0] == "RESOLVED"
        repository = RetrievalRepository(conn)
        active_space = spaces.get_space(space["id"])
        assert repository.semantic([1.0, 0.0], active_space, {}, 10)
        assert repository.lexical("secondary name", active_space, {}, 10)

        current_doc_id = conn.execute("SELECT id::text FROM movie_semantic_documents WHERE movie_id=%s AND document_fingerprint=%s", (movie_id, document.document_fingerprint)).fetchone()[0]
        conn.execute("UPDATE semantic_document_sources SET source_policy_updated_at=NULL WHERE semantic_document_id=%s AND source_record_id=%s", (current_doc_id, secondary_record))
        assert repository.semantic([1.0, 0.0], active_space, {}, 10) == []
        assert repository.lexical("secondary name", active_space, {}, 10) == []
        assert RetrievalService(conn, provider).search(RetrievalRequest(query="secondary name", embedding_space_id=space["id"], mode="hybrid"))["results"] == []
        conn.execute("""UPDATE semantic_document_sources sds SET source_policy_updated_at=cs.updated_at
            FROM catalog_sources cs WHERE sds.catalog_source_id=cs.id AND sds.semantic_document_id=%s
              AND sds.source_record_id=%s""", (current_doc_id, secondary_record))

        conn.execute("UPDATE source_usage_permissions SET policy='PROHIBITED' WHERE catalog_source_id=%s AND purpose='AI_EMBEDDING'", (secondary_source,))
        assert repository.semantic([1.0, 0.0], active_space, {}, 10) == []
        assert repository.lexical("secondary name", active_space, {}, 10) == []
        hybrid = RetrievalService(conn, provider).search(RetrievalRequest(query="secondary name", embedding_space_id=space["id"], mode="hybrid"))
        assert hybrid["results"] == []
        assert spaces.cleanup_ineligible_documents() == 1
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE semantic_document_id IN (SELECT id FROM movie_semantic_documents WHERE movie_id=%s)", (movie_id,)).fetchone()[0] == 0

        conn.execute("UPDATE source_usage_permissions SET policy='PERMITTED' WHERE catalog_source_id=%s AND purpose='AI_EMBEDDING'", (secondary_source,))
        assert repository.semantic([1.0, 0.0], active_space, {}, 10) == []
        fresh = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", settings.template_version)
        assert fresh is not None and fresh.document_fingerprint != document.document_fingerprint
        reindexed = EmbeddingIndexPipeline(conn, provider).run(space["id"], limit=2, execute=True)
        assert reindexed["vectors_inserted"] == 1
        assert repository.semantic([1.0, 0.0], active_space, {}, 10)[0]["movie_id"] == movie_id
        assert repository.lexical("secondary name", active_space, {}, 10)[0]["movie_id"] == movie_id
        assert RetrievalService(conn, provider).search(RetrievalRequest(query="secondary name", embedding_space_id=space["id"], mode="hybrid"))["results"][0]["movie_id"] == movie_id
        current_doc_id = conn.execute("SELECT id::text FROM movie_semantic_documents WHERE movie_id=%s AND document_fingerprint=%s", (movie_id, fresh.document_fingerprint)).fetchone()[0]

        from psycopg import sql
        missing_permission_fk = conn.execute("""SELECT conname FROM pg_constraint WHERE conrelid='semantic_document_sources'::regclass
            AND contype='f' AND pg_get_constraintdef(oid) LIKE '%source_usage_permission_id%'""").fetchone()[0]
        with conn.transaction():
            conn.execute(sql.SQL("ALTER TABLE semantic_document_sources DROP CONSTRAINT {}").format(sql.Identifier(missing_permission_fk)))
            conn.execute("UPDATE semantic_document_sources SET source_usage_permission_id=gen_random_uuid() WHERE semantic_document_id=%s AND source_record_id=%s", (current_doc_id, secondary_record))
        assert repository.semantic([1.0, 0.0], active_space, {}, 10) == []
        assert repository.lexical("secondary name", active_space, {}, 10) == []
        assert RetrievalService(conn, provider).search(RetrievalRequest(query="secondary name", embedding_space_id=space["id"], mode="hybrid"))["results"] == []
        assert spaces.cleanup_ineligible_documents() == 1
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE semantic_document_id=%s", (current_doc_id,)).fetchone()[0] == 0
        with conn.transaction():
            conn.execute("UPDATE semantic_document_sources SET source_usage_permission_id=%s WHERE semantic_document_id=%s AND source_record_id=%s", (secondary_permission_id, current_doc_id, secondary_record))
            conn.execute(sql.SQL("ALTER TABLE semantic_document_sources ADD CONSTRAINT {} FOREIGN KEY (source_usage_permission_id,catalog_source_id) REFERENCES source_usage_permissions(id,catalog_source_id)").format(sql.Identifier(missing_permission_fk)))


def test_permission_revocation_waits_for_inflight_vector_commit(db_connection):
    with psycopg.connect(db_connection) as conn:
        ingestion = IngestionRepository(conn)
        with conn.transaction():
            source_id = ingestion.ensure_source(policy="PERMITTED", attribution="race fixture", terms_url="https://example.test/terms")
            ingestion.ingest_movie(source_id, movie(title="Race Feature", provider_id=8800984))
            movie_id = conn.execute("SELECT movie_id::text FROM movie_source_links WHERE source_record_id IN (SELECT id FROM source_records WHERE catalog_source_id=%s)", (source_id,)).fetchone()[0]
            conn.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/embedding',current_date,'reviewer','explicit test permission')""", (source_id,))
        settings = EmbeddingSettings(provider="mock", model_id="test/revocation-race", revision="3" * 40,
                                     dimensions=2, pooling="mean", template_version="revocation-race-v1")
        spaces = EmbeddingRepository(conn)
        with conn.transaction():
            space = spaces.create_space(settings, settings.revision)
            spaces.activate_space(space["id"])
        document = SemanticDocumentRepository(conn).build_one(movie_id, "en-US", settings.template_version)
        assert document is not None
        conn.commit()
        with conn.transaction():
            document_id, _ = spaces.persist_document(document)
        conn.commit()
        started = threading.Event()
        finished = threading.Event()
        errors = []

        def revoke():
            try:
                with psycopg.connect(db_connection) as other:
                    started.set()
                    other.execute("UPDATE source_usage_permissions SET policy='PROHIBITED' WHERE catalog_source_id=%s AND purpose='AI_EMBEDDING'", (source_id,))
                    other.commit()
                finished.set()
            except Exception as exc:  # surfaced in the test thread
                errors.append(exc)
                finished.set()

        worker = threading.Thread(target=revoke, daemon=True)
        with conn.transaction():
            pipeline = EmbeddingIndexPipeline(conn, MockEmbeddingProvider({document.document_text: [1.0, 0.0]}))
            assert pipeline._document_is_current(document_id)
            worker.start()
            assert started.wait(5)
            time.sleep(0.15)
            assert not finished.is_set(), "revocation should wait on the shared permission row lock"
            conn.execute("""INSERT INTO movie_embeddings(semantic_document_id,embedding_space_id,embedding_dimension,embedding)
                VALUES (%s,%s,2,'[1,0]'::vector)""", (document_id,space["id"]))
        worker.join(timeout=5)
        assert not worker.is_alive() and not errors
        assert finished.is_set()
        active_space = spaces.get_space(space["id"])
        assert RetrievalRepository(conn).semantic([1.0, 0.0], active_space, {}, 10) == []
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE semantic_document_id=%s", (document_id,)).fetchone()[0] == 1
        assert spaces.cleanup_ineligible_documents() == 1
        assert conn.execute("SELECT count(*) FROM movie_embeddings WHERE semantic_document_id=%s", (document_id,)).fetchone()[0] == 0
