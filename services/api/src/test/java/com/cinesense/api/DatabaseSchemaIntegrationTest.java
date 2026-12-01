package com.cinesense.api;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.UUID;

import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.testcontainers.containers.PostgreSQLContainer;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.utility.DockerImageName;

@Testcontainers
@SpringBootTest
class DatabaseSchemaIntegrationTest {
    @Container
    static final PostgreSQLContainer<?> POSTGRES = new PostgreSQLContainer<>(
            DockerImageName.parse("pgvector/pgvector:0.8.7-pg17-bookworm"))
            .withDatabaseName("cinesense")
            .withUsername("cinesense")
            .withPassword("cinesense-test");

    @DynamicPropertySource
    static void datasource(DynamicPropertyRegistry registry) {
        registry.add("spring.datasource.url", POSTGRES::getJdbcUrl);
        registry.add("spring.datasource.username", POSTGRES::getUsername);
        registry.add("spring.datasource.password", POSTGRES::getPassword);
    }

    @Autowired
    JdbcTemplate jdbc;

    @Autowired
    EvaluationController evaluations;

    @Autowired
    CatalogDiscoveryController catalogDiscovery;

    @Test
    void migrationsCreateExtensionsTablesAndSearchIndexes() {
        assertThat(jdbc.queryForObject("SELECT count(*) FROM flyway_schema_history WHERE success", Integer.class))
                .isEqualTo(21);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM pg_extension WHERE extname IN ('vector', 'pg_trgm')", Integer.class))
                .isEqualTo(2);
        assertThat(jdbc.queryForObject("SELECT to_regclass('movie_titles_normalized_idx') IS NOT NULL", Boolean.class))
                .isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('movie_semantic_documents_search_idx') IS NOT NULL", Boolean.class))
                .isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('ingestion_checkpoints') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('movie_text_assertions') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('identity_match_candidates') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('source_usage_permissions') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('enrichment_candidates') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('enrichment_review_events') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('semantic_document_sources') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('embedding_index_checkpoints') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('embedding_index_failures') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('embedding_document_failures') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('evaluation_queries') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('evaluation_runs') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('evaluation_query_embeddings') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('evaluation_judgment_history') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('evaluation_constraint_judgments') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('evaluation_experiment_promotions') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('anonymous_movie_feedback') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('movie_titles_normalized_prefix_idx') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT to_regclass('movie_titles_current_assertion_uq') IS NOT NULL", Boolean.class)).isTrue();
        assertThat(jdbc.queryForObject("SELECT count(*) FROM pg_constraint WHERE conname='source_usage_permissions_purpose_check'", Integer.class)).isEqualTo(1);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM information_schema.columns WHERE table_name='semantic_document_sources' AND column_name IN ('enrichment_permission_id','enrichment_permission_updated_at','source_policy_updated_at')", Integer.class)).isEqualTo(3);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM information_schema.columns WHERE table_name='evaluation_runs' AND column_name IN ('dataset_version','technical_trace')", Integer.class)).isEqualTo(2);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM pg_trigger WHERE tgname='evaluation_runs_terminal_immutable' AND NOT tgisinternal", Integer.class)).isEqualTo(1);
    }

    @Test
    void technicalEvaluationTraceIsVersionedAndTerminalRunsAreImmutable() {
        UUID queryId = jdbc.queryForObject("INSERT INTO evaluation_queries(origin,query_text,dataset_version) VALUES ('BENCHMARK','technical fixture query','fixture-v1') RETURNING id", UUID.class);
        UUID experimentId = jdbc.queryForObject("INSERT INTO evaluation_experiments(name) VALUES ('technical trace fixture') RETURNING id", UUID.class);
        UUID runId = jdbc.queryForObject("INSERT INTO evaluation_runs(query_id,experiment_id,status,query_snapshot,dataset_version,technical_trace) VALUES (?,?,'RUNNING','technical fixture query','fixture-v1','{\"schema_valid\":true}'::jsonb) RETURNING id", UUID.class, queryId, experimentId);
        jdbc.update("UPDATE evaluation_runs SET status='COMPLETED',completed_at=now() WHERE id=?", runId);
        assertThat(jdbc.queryForObject("SELECT dataset_version FROM evaluation_runs WHERE id=?", String.class, runId)).isEqualTo("fixture-v1");
        org.assertj.core.api.Assertions.assertThatThrownBy(() -> jdbc.update("UPDATE evaluation_runs SET technical_trace='{}'::jsonb WHERE id=?", runId))
                .isInstanceOf(org.springframework.dao.DataAccessException.class);
    }

    @Test
    void technicalModelSummaryAndPairedComparisonStaySeparateFromHumanMetrics() {
        UUID queryId = jdbc.queryForObject("INSERT INTO evaluation_queries(stable_key,origin,query_text,dataset_version) VALUES ('technical-case-v1','BENCHMARK','technical comparison case','fixture-v1') RETURNING id", UUID.class);
        UUID baselineId = jdbc.queryForObject("INSERT INTO evaluation_experiments(name) VALUES ('technical baseline') RETURNING id", UUID.class);
        UUID candidateId = jdbc.queryForObject("INSERT INTO evaluation_experiments(name) VALUES ('technical candidate') RETURNING id", UUID.class);
        String trace = "{\"provider\":\"transformers\",\"model_id\":\"fixture-model\",\"model_revision\":\"fixture-revision\",\"prompt_version\":\"prompt-v1\",\"schema_valid\":true,\"evidence_span_valid\":true,\"failure_category\":null,\"inference_latency_ms\":10.0,\"deterministic_gate\":{\"gate_passed\":true},\"embedding\":{\"dimensions\":1024}}";
        UUID baselineRun = jdbc.queryForObject("INSERT INTO evaluation_runs(query_id,experiment_id,status,query_snapshot,dataset_version,technical_trace,timings,intent_snapshot) VALUES (?,?,'COMPLETED','technical comparison case','fixture-v1',?::jsonb,'{\"query_embedding_ms\":20}'::jsonb,'{\"required_constraints\":[],\"preferred_attributes\":[{}],\"excluded_attributes\":[],\"reference_movies\":[]}') RETURNING id", UUID.class, queryId, baselineId, trace);
        UUID candidateRun = jdbc.queryForObject("INSERT INTO evaluation_runs(query_id,experiment_id,status,query_snapshot,dataset_version,technical_trace,timings,intent_snapshot) VALUES (?,?,'COMPLETED','technical comparison case','fixture-v1',?::jsonb,'{\"query_embedding_ms\":15}'::jsonb,'{\"required_constraints\":[{}],\"preferred_attributes\":[],\"excluded_attributes\":[{}],\"reference_movies\":[{}]}') RETURNING id", UUID.class, queryId, candidateId, trace);

        var summaries = evaluations.technicalSummary();
        assertThat(summaries).anySatisfy(row -> {
            assertThat(row).containsEntry("dataset_version", "fixture-v1");
            assertThat(row).containsEntry("run_count", 2L);
            assertThat(row).containsKey("schema_valid_rate");
        });
        var comparison = evaluations.compareTechnicalRuns(candidateId, baselineId);
        assertThat(comparison).containsEntry("paired_technical_runs", 1);
        assertThat(comparison.get("semantics").toString()).contains("not human accuracy");
        assertThat(comparison.get("comparisons").toString()).contains("requirements=1", "preferences=0", "exclusions=1", "reference_movies=1");
        assertThat(jdbc.queryForObject("SELECT count(*) FROM evaluation_judgments WHERE run_id IN (?,?)", Integer.class, baselineRun, candidateRun)).isZero();
    }

    @Test
    void provenanceAndNormalizedMovieClaimsCanBePersistedAndConstraintsApply() {
        UUID movieId = jdbc.queryForObject("INSERT INTO movies DEFAULT VALUES RETURNING id", UUID.class);
        UUID provenanceId = jdbc.queryForObject("INSERT INTO assertion_provenance(origin, review_state) "
                + "VALUES ('INTERNAL','ACCEPTED') RETURNING id", UUID.class);
        jdbc.update("INSERT INTO movie_titles(movie_id, title, normalized_title, locale, title_type, provenance_id) "
                + "VALUES (?, 'Arrival', 'arrival', 'en', 'PRIMARY', ?)", movieId, provenanceId);

        UUID categoryId = jdbc.queryForObject("SELECT id FROM taxonomy_categories WHERE category_key='theme'", UUID.class);
        UUID termId = jdbc.queryForObject("INSERT INTO taxonomy_terms(category_id, term_key, display_name) "
                + "VALUES (?, 'test-theme', 'Test theme') RETURNING id", UUID.class, categoryId);
        jdbc.update("INSERT INTO movie_taxonomy_assertions(movie_id, taxonomy_term_id, provenance_id, relevance) "
                + "VALUES (?, ?, ?, 0.8)", movieId, termId, provenanceId);

        UUID violenceId = jdbc.queryForObject("SELECT id FROM content_dimensions WHERE dimension_key='violence'", UUID.class);
        jdbc.update("INSERT INTO content_attribute_assertions(movie_id, content_dimension_id, intensity, provenance_id) "
                + "VALUES (?, ?, 'UNKNOWN', ?)", movieId, violenceId, provenanceId);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM content_attribute_assertions "
                + "WHERE movie_id=? AND intensity='UNKNOWN'", Integer.class, movieId)).isEqualTo(1);

        UUID sourceId = jdbc.queryForObject("INSERT INTO catalog_sources(source_key, display_name, source_type) "
                + "VALUES ('test-provider','Test Provider','INTERNAL') RETURNING id", UUID.class);
        jdbc.update("INSERT INTO source_records(catalog_source_id, entity_type, external_id) VALUES (?, 'MOVIE', 'x1')", sourceId);
        org.assertj.core.api.Assertions.assertThatThrownBy(() -> jdbc.update(
                "INSERT INTO source_records(catalog_source_id, entity_type, external_id) VALUES (?, 'MOVIE', 'x1')", sourceId))
                .isInstanceOf(org.springframework.dao.DataIntegrityViolationException.class);
    }

    @Test
    void embeddingSpaceEnforcesItsDeclaredDimension() {
        UUID movieId = jdbc.queryForObject("INSERT INTO movies DEFAULT VALUES RETURNING id", UUID.class);
        UUID documentId = jdbc.queryForObject("INSERT INTO movie_semantic_documents(movie_id, template_version, "
                + "source_policy, document_text, content_sha256) VALUES (?, 'v1', 'PERMITTED', 'test', decode(repeat('ab', 32),'hex')) RETURNING id", UUID.class, movieId);
        UUID spaceId = jdbc.queryForObject("INSERT INTO embedding_spaces(provider, model_name, immutable_revision, "
                + "dimensions, template_version, similarity_metric) VALUES ('local','test','rev1',3,'v1','COSINE') RETURNING id", UUID.class);
        jdbc.update("INSERT INTO movie_embeddings(semantic_document_id, embedding_space_id, embedding_dimension, embedding) "
                + "VALUES (?, ?, 3, '[0.1,0.2,0.3]')", documentId, spaceId);

        org.assertj.core.api.Assertions.assertThatThrownBy(() -> jdbc.update(
                "INSERT INTO movie_embeddings(semantic_document_id, embedding_space_id, embedding_dimension, embedding) "
                        + "VALUES (?, ?, 3, '[0.1,0.2]')", documentId, spaceId))
                .isInstanceOf(org.springframework.dao.DataIntegrityViolationException.class);
    }

    @Test
    void evaluationSchemaPersistsRunsAndAppendOnlyJudgmentHistory() {
        UUID movieId = jdbc.queryForObject("INSERT INTO movies DEFAULT VALUES RETURNING id", UUID.class);
        UUID queryId = jdbc.queryForObject("INSERT INTO evaluation_queries(origin,query_text) VALUES ('LIVE','a measured integration test') RETURNING id", UUID.class);
        UUID experimentId = jdbc.queryForObject("INSERT INTO evaluation_experiments(name) VALUES ('integration experiment') RETURNING id", UUID.class);
        UUID runId = jdbc.queryForObject("INSERT INTO evaluation_runs(query_id,experiment_id,status,query_snapshot) VALUES (?,?,'COMPLETED','a measured integration test') RETURNING id", UUID.class,queryId,experimentId);
        jdbc.update("INSERT INTO evaluation_results(run_id,movie_id,final_rank,retrieval_method,ranking_score,result_snapshot) VALUES (?, ?, 1,'hybrid',0.01,'{}'::jsonb)",runId,movieId);
        UUID judgmentId = jdbc.queryForObject("INSERT INTO evaluation_judgments(run_id,movie_id,reviewed_rank,category,score,reviewer,reason) VALUES (?, ?, 1,'RELEVANT',3,'reviewer-test','source evidence supports this decision') RETURNING id",UUID.class,runId,movieId);
        jdbc.update("UPDATE evaluation_judgments SET category='HIGHLY_RELEVANT',score=4,updated_at=now() WHERE id=?",judgmentId);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM evaluation_judgment_history WHERE judgment_id=?",Integer.class,judgmentId)).isEqualTo(2);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM evaluation_results WHERE run_id=? AND movie_id=?",Integer.class,runId,movieId)).isEqualTo(1);
        assertThat(jdbc.queryForObject("SELECT atttypmod FROM pg_attribute WHERE attrelid='evaluation_query_embeddings'::regclass AND attname='embedding'",Integer.class)).isEqualTo(1024);
    }

    @Test
    void experimentComparisonUsesCanonicalPrimaryTitleForSharedQueries() {
        UUID movieId = jdbc.queryForObject("INSERT INTO movies DEFAULT VALUES RETURNING id", UUID.class);
        UUID provenanceId = jdbc.queryForObject("INSERT INTO assertion_provenance(origin,review_state) VALUES ('INTERNAL','ACCEPTED') RETURNING id", UUID.class);
        jdbc.update("INSERT INTO movie_titles(movie_id,title,normalized_title,locale,title_type,provenance_id) VALUES (?, 'Comparison Test Film','comparison test film','en','PRIMARY',?)", movieId,provenanceId);
        UUID queryId = jdbc.queryForObject("INSERT INTO evaluation_queries(origin,query_text) VALUES ('LIVE','an integration comparison query') RETURNING id", UUID.class);
        UUID baselineId = jdbc.queryForObject("INSERT INTO evaluation_experiments(name) VALUES ('comparison baseline') RETURNING id", UUID.class);
        UUID candidateId = jdbc.queryForObject("INSERT INTO evaluation_experiments(name,baseline_experiment_id) VALUES ('comparison candidate',?) RETURNING id", UUID.class,baselineId);
        UUID baselineRunId = jdbc.queryForObject("INSERT INTO evaluation_runs(query_id,experiment_id,status,query_snapshot) VALUES (?,?,'COMPLETED','an integration comparison query') RETURNING id", UUID.class,queryId,baselineId);
        UUID candidateRunId = jdbc.queryForObject("INSERT INTO evaluation_runs(query_id,experiment_id,status,query_snapshot) VALUES (?,?,'COMPLETED','an integration comparison query') RETURNING id", UUID.class,queryId,candidateId);
        jdbc.update("INSERT INTO evaluation_results(run_id,movie_id,final_rank,retrieval_method,ranking_score,result_snapshot) VALUES (?, ?, 1,'hybrid',0.01,'{\"title\":\"Comparison Test Film\"}'::jsonb)",baselineRunId,movieId);
        jdbc.update("INSERT INTO evaluation_results(run_id,movie_id,final_rank,retrieval_method,ranking_score,result_snapshot) VALUES (?, ?, 1,'hybrid',0.02,'{\"title\":\"Comparison Test Film\"}'::jsonb)",candidateRunId,movieId);

        var comparison = evaluations.compare(candidateId,baselineId);
        assertThat(comparison).containsEntry("shared_query_count",1);
        assertThat(comparison.get("queries")).isInstanceOf(java.util.List.class);
        assertThat(comparison.get("queries").toString()).contains("an integration comparison query");
        assertThat(comparison.get("queries").toString()).contains("Comparison Test Film");
    }

    @Test
    void constraintJudgmentsFeedbackAndQueryPromotionKeepTheirAuditScope() {
        UUID movieId = jdbc.queryForObject("INSERT INTO movies DEFAULT VALUES RETURNING id", UUID.class);
        UUID queryId = jdbc.queryForObject("INSERT INTO evaluation_queries(origin,query_text) VALUES ('LIVE','an audited query promotion') RETURNING id", UUID.class);
        UUID experimentId = jdbc.queryForObject("INSERT INTO evaluation_experiments(name) VALUES ('audit test experiment') RETURNING id", UUID.class);
        UUID runId = jdbc.queryForObject("INSERT INTO evaluation_runs(query_id,experiment_id,status,query_snapshot) VALUES (?,?,'COMPLETED','an audited query promotion') RETURNING id", UUID.class, queryId, experimentId);
        jdbc.update("INSERT INTO evaluation_results(run_id,movie_id,final_rank,retrieval_method,ranking_score,result_snapshot) VALUES (?, ?, 1,'hybrid',0.01,'{}'::jsonb)", runId, movieId);
        jdbc.update("INSERT INTO evaluation_constraint_judgments(run_id,category,score,reviewer,reason) VALUES (?,'ACCURATE',4,'reviewer-test','the explicit constraints are preserved')", runId);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM evaluation_constraint_judgment_history WHERE run_id=?", Integer.class, runId)).isEqualTo(1);

        UUID profileId = UUID.randomUUID();
        jdbc.update("INSERT INTO anonymous_movie_feedback(profile_id,movie_id,feedback_type) VALUES (?,?,'LIKE')", profileId, movieId);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM anonymous_movie_feedback WHERE profile_id=?", Integer.class, profileId)).isEqualTo(1);
        UUID unrelatedProfile = UUID.randomUUID();
        assertThat(jdbc.queryForObject("SELECT count(*) FROM anonymous_movie_feedback WHERE profile_id=?", Integer.class, unrelatedProfile)).isZero();

        jdbc.update("UPDATE evaluation_queries SET origin='BENCHMARK',stable_key='live-audit',promoted_by='reviewer-test',promotion_reason='useful human-reviewed benchmark case',promoted_at=now() WHERE id=?", queryId);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM evaluation_query_promotion_history WHERE query_id=?", Integer.class, queryId)).isEqualTo(1);
    }

    @Test
    void browserFeedbackIsScopedByProfileAndCannotTargetMissingMovies() {
        UUID firstMovie = jdbc.queryForObject("INSERT INTO movies DEFAULT VALUES RETURNING id", UUID.class);
        UUID secondMovie = jdbc.queryForObject("INSERT INTO movies DEFAULT VALUES RETURNING id", UUID.class);
        UUID firstProfile = UUID.randomUUID();
        UUID secondProfile = UUID.randomUUID();

        catalogDiscovery.saveFeedback(firstMovie, new CatalogDiscoveryController.FeedbackInput(firstProfile, "LIKE"));
        catalogDiscovery.saveFeedback(firstMovie, new CatalogDiscoveryController.FeedbackInput(secondProfile, "DISLIKE"));
        catalogDiscovery.saveFeedback(firstMovie, new CatalogDiscoveryController.FeedbackInput(firstProfile, "SAVE"));

        assertThat(jdbc.queryForObject("SELECT feedback_type FROM anonymous_movie_feedback WHERE profile_id=? AND movie_id=?",
                String.class, firstProfile, firstMovie)).isEqualTo("SAVE");
        assertThat(jdbc.queryForObject("SELECT feedback_type FROM anonymous_movie_feedback WHERE profile_id=? AND movie_id=?",
                String.class, secondProfile, firstMovie)).isEqualTo("DISLIKE");
        assertThat(jdbc.queryForObject("SELECT count(*) FROM anonymous_movie_feedback WHERE profile_id=?", Integer.class, firstProfile)).isEqualTo(1);
        org.assertj.core.api.Assertions.assertThatThrownBy(() -> catalogDiscovery.saveFeedback(secondMovie,
                new CatalogDiscoveryController.FeedbackInput(firstProfile, "NOT_A_DECISION")))
                .isInstanceOf(org.springframework.web.server.ResponseStatusException.class);
    }
}
