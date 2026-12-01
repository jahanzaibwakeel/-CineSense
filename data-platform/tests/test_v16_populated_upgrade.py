from pathlib import Path

import psycopg
from testcontainers.community.postgres import PostgresContainer

from data_platform.embeddings.repository import EmbeddingRepository
from data_platform.retrieval.repository import RetrievalRepository


ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "services" / "api" / "src" / "main" / "resources" / "db" / "migration"


def test_v15_to_v16_populated_upgrade_preserves_rows_and_temporal_uniqueness():
    with PostgresContainer("pgvector/pgvector:0.8.7-pg17-bookworm") as postgres:
        dsn = postgres.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        with psycopg.connect(dsn, autocommit=True) as connection:
            migrations = sorted(MIGRATIONS.glob("V*.sql"), key=lambda p: int(p.name.split("__", 1)[0][1:]))
            for migration in migrations:
                if int(migration.name.split("__", 1)[0][1:]) > 15:
                    continue
                connection.execute(migration.read_text(encoding="utf-8"))

            before_indexes = connection.execute("""SELECT indexname,indexdef FROM pg_indexes
                WHERE tablename IN ('movie_titles','person_names','content_attribute_assertions')
                ORDER BY indexname""").fetchall()
            before_constraints = connection.execute("""SELECT conname,pg_get_constraintdef(oid)
                FROM pg_constraint WHERE conrelid='content_attribute_assertions'::regclass AND contype='u'""").fetchall()
            assert len(before_constraints) == 1
            assert before_constraints[0][1] == "UNIQUE (movie_id, content_dimension_id, provenance_id)"
            backed_index = connection.execute("""SELECT i.relname FROM pg_constraint c JOIN pg_class i ON i.oid=c.conindid
                WHERE c.conrelid='content_attribute_assertions'::regclass AND c.contype='u'""").fetchone()[0]
            assert backed_index in {row[0] for row in before_indexes}
            index_names = {row[0] for row in before_indexes}
            assert {"movie_titles_primary_locale_uq", "movie_titles_assertion_uq",
                    "person_names_primary_locale_uq", "person_names_assertion_uq"} <= index_names
            assert all("CREATE UNIQUE INDEX" in row[1] for row in before_indexes if row[0] in {
                "movie_titles_primary_locale_uq", "movie_titles_assertion_uq",
                "person_names_primary_locale_uq", "person_names_assertion_uq"})

            source_id = connection.execute("""INSERT INTO catalog_sources(source_key,display_name,source_type,content_policy)
                VALUES ('upgrade-fixture','Upgrade fixture','PUBLIC_DATASET','PERMITTED') RETURNING id""").fetchone()[0]
            source_record_id = connection.execute("""INSERT INTO source_records(catalog_source_id,entity_type,external_id,payload_sha256)
                VALUES (%s,'MOVIE','fixture',decode(repeat('a',64),'hex')) RETURNING id""", (source_id,)).fetchone()[0]
            evidence_id = connection.execute("""INSERT INTO evidence_records(source_record_id,evidence_key,locator)
                VALUES (%s,'fixture','row=1') RETURNING id""", (source_record_id,)).fetchone()[0]
            provenance_id = connection.execute("""INSERT INTO assertion_provenance(evidence_record_id,origin,review_state)
                VALUES (%s,'DATASET','ACCEPTED') RETURNING id""", (evidence_id,)).fetchone()[0]
            movie_id = connection.execute("INSERT INTO movies DEFAULT VALUES RETURNING id").fetchone()[0]
            person_id = connection.execute("INSERT INTO people DEFAULT VALUES RETURNING id").fetchone()[0]
            title_id = connection.execute("""INSERT INTO movie_titles(movie_id,title,normalized_title,locale,title_type,provenance_id)
                VALUES (%s,'Fixture Film','fixture film','en-US','PRIMARY',%s) RETURNING id""", (movie_id, provenance_id)).fetchone()[0]
            person_name_id = connection.execute("""INSERT INTO person_names(person_id,name,normalized_name,locale,name_type,provenance_id)
                VALUES (%s,'Fixture Actor','fixture actor','en-US','PRIMARY',%s) RETURNING id""", (person_id, provenance_id)).fetchone()[0]
            dimension_id = connection.execute("SELECT id FROM content_dimensions WHERE dimension_key='violence'").fetchone()[0]
            content_id = connection.execute("""INSERT INTO content_attribute_assertions(movie_id,content_dimension_id,intensity,provenance_id)
                VALUES (%s,%s,'UNKNOWN',%s) RETURNING id""", (movie_id, dimension_id, provenance_id)).fetchone()[0]
            permission_id = connection.execute("""INSERT INTO source_usage_permissions(catalog_source_id,purpose,policy,terms_uri,reviewed_on,reviewed_by,rationale)
                VALUES (%s,'AI_EMBEDDING','PERMITTED','https://example.test/terms',current_date,'reviewer','upgrade fixture') RETURNING id""", (source_id,)).fetchone()[0]
            doc_id = connection.execute("""INSERT INTO movie_semantic_documents(movie_id,template_version,document_locale,source_policy,
                document_text,content_sha256,document_fingerprint) VALUES (%s,'legacy-v1','en-US','PERMITTED','Movie: Fixture Film',
                decode(repeat('b',64),'hex'),repeat('c',64)) RETURNING id""", (movie_id,)).fetchone()[0]
            connection.execute("INSERT INTO movie_semantic_document_evidence(semantic_document_id,evidence_record_id) VALUES (%s,%s)", (doc_id,evidence_id))
            connection.execute("""INSERT INTO semantic_document_sources(semantic_document_id,source_record_id,catalog_source_id,
                source_usage_permission_id,source_policy_snapshot,usage_policy_snapshot,permission_updated_at,source_payload_sha256)
                SELECT %s,sr.id,%s,%s,'PERMITTED','PERMITTED',sup.updated_at,sr.payload_sha256
                FROM source_records sr JOIN source_usage_permissions sup ON sup.id=%s WHERE sr.id=%s""",
                (doc_id,source_id,permission_id,permission_id,source_record_id))
            space_id = connection.execute("""INSERT INTO embedding_spaces(provider,model_name,immutable_revision,dimensions,
                template_version,similarity_metric,lifecycle_state) VALUES ('mock','upgrade-fixture','revision',2,'legacy-v1','COSINE','ACTIVE') RETURNING id""").fetchone()[0]
            connection.execute("""INSERT INTO movie_embeddings(semantic_document_id,embedding_space_id,embedding_dimension,embedding)
                VALUES (%s,%s,2,'[1,0]'::vector)""", (doc_id,space_id))

            before_counts = (
                connection.execute("SELECT count(*) FROM movies").fetchone()[0],
                connection.execute("SELECT count(*) FROM movie_titles").fetchone()[0],
                connection.execute("SELECT count(*) FROM person_names").fetchone()[0],
                connection.execute("SELECT count(*) FROM content_attribute_assertions").fetchone()[0],
                connection.execute("SELECT count(*) FROM semantic_document_sources").fetchone()[0],
                connection.execute("SELECT count(*) FROM movie_embeddings").fetchone()[0],
            )

            v16 = next(p for p in migrations if p.name.startswith("V16__"))
            connection.execute(v16.read_text(encoding="utf-8"))

            after_counts = (
                connection.execute("SELECT count(*) FROM movies").fetchone()[0],
                connection.execute("SELECT count(*) FROM movie_titles").fetchone()[0],
                connection.execute("SELECT count(*) FROM person_names").fetchone()[0],
                connection.execute("SELECT count(*) FROM content_attribute_assertions").fetchone()[0],
                connection.execute("SELECT count(*) FROM semantic_document_sources").fetchone()[0],
                connection.execute("SELECT count(*) FROM movie_embeddings").fetchone()[0],
            )
            assert after_counts == before_counts == (1, 1, 1, 1, 1, 1)
            for table, row_id in (("movie_titles", title_id), ("person_names", person_name_id),
                                  ("content_attribute_assertions", content_id)):
                valid_from, valid_to = connection.execute(f"SELECT valid_from,valid_to FROM {table} WHERE id=%s", (row_id,)).fetchone()
                assert valid_from is not None and valid_to is None
            assert connection.execute("SELECT source_policy_updated_at FROM semantic_document_sources WHERE semantic_document_id=%s", (doc_id,)).fetchone()[0] is None

            after_index_names = {row[0] for row in connection.execute("""SELECT indexname FROM pg_indexes
                WHERE tablename IN ('movie_titles','person_names','content_attribute_assertions')""").fetchall()}
            assert not ({"movie_titles_primary_locale_uq", "movie_titles_assertion_uq",
                         "person_names_primary_locale_uq", "person_names_assertion_uq"} & after_index_names)
            assert {"movie_titles_primary_locale_current_uq", "movie_titles_current_assertion_uq",
                    "person_names_primary_locale_current_uq", "person_names_current_assertion_uq",
                    "content_attribute_current_assertion_uq"} <= after_index_names
            assert connection.execute("""SELECT count(*) FROM pg_constraint WHERE conrelid='content_attribute_assertions'::regclass
                AND contype='u' AND pg_get_constraintdef(oid)='UNIQUE (movie_id, content_dimension_id, provenance_id)'""").fetchone()[0] == 0

            # Close each existing current assertion, then reinsert the identical key.
            connection.execute("UPDATE movie_titles SET valid_to=clock_timestamp()+interval '1 second' WHERE id=%s", (title_id,))
            connection.execute("""INSERT INTO movie_titles(movie_id,title,normalized_title,locale,title_type,provenance_id)
                VALUES (%s,'Fixture Film','fixture film','en-US','PRIMARY',%s)""", (movie_id,provenance_id))
            connection.execute("UPDATE person_names SET valid_to=clock_timestamp()+interval '1 second' WHERE id=%s", (person_name_id,))
            connection.execute("""INSERT INTO person_names(person_id,name,normalized_name,locale,name_type,provenance_id)
                VALUES (%s,'Fixture Actor','fixture actor','en-US','PRIMARY',%s)""", (person_id,provenance_id))
            connection.execute("UPDATE content_attribute_assertions SET valid_to=clock_timestamp()+interval '1 second' WHERE id=%s", (content_id,))
            connection.execute("""INSERT INTO content_attribute_assertions(movie_id,content_dimension_id,intensity,provenance_id)
                VALUES (%s,%s,'UNKNOWN',%s)""", (movie_id,dimension_id,provenance_id))
            assert connection.execute("SELECT count(*) FROM movie_titles WHERE movie_id=%s", (movie_id,)).fetchone()[0] == 2
            assert connection.execute("SELECT count(*) FROM person_names WHERE person_id=%s", (person_id,)).fetchone()[0] == 2
            assert connection.execute("SELECT count(*) FROM content_attribute_assertions WHERE movie_id=%s", (movie_id,)).fetchone()[0] == 2
            v17 = next(p for p in migrations if p.name.startswith("V17__"))
            connection.execute(v17.read_text(encoding="utf-8"))
            assert connection.execute("SELECT source_policy,stale,document_text FROM movie_semantic_documents WHERE id=%s", (doc_id,)).fetchone() == ("UNKNOWN", True, None)
            assert connection.execute("SELECT count(*) FROM movie_embeddings WHERE semantic_document_id=%s", (doc_id,)).fetchone()[0] == 0
            active_space = EmbeddingRepository(connection).get_space(str(space_id))
            assert RetrievalRepository(connection).semantic([1.0, 0.0], active_space, {}, 10) == []
            assert EmbeddingRepository(connection).cleanup_ineligible_documents() == 0
            assert connection.execute("SELECT count(*) FROM movie_embeddings WHERE semantic_document_id=%s", (doc_id,)).fetchone()[0] == 0
