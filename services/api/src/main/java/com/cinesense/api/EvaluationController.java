package com.cinesense.api;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.io.ResourceLoader;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.client.RestClient;
import org.springframework.web.server.ResponseStatusException;

/** Local human-evaluation API. All persistence stays behind Spring Boot. */
@RestController
@RequestMapping("/api/v1/evaluation")
public class EvaluationController {
    private final JdbcTemplate jdbc;
    private final ObjectMapper json = new ObjectMapper();
    private final ResourceLoader resources;
    private final RestClient ai;
    private final TransactionTemplate transaction;

    public EvaluationController(JdbcTemplate jdbc, ResourceLoader resources, PlatformTransactionManager transactionManager,
            @Value("${cinesense.ai.base-url:http://localhost:8001}") String aiBaseUrl) {
        this.jdbc = jdbc;
        this.resources = resources;
        this.ai = AiServiceRestClient.create(aiBaseUrl);
        this.transaction = new TransactionTemplate(transactionManager);
    }

    @GetMapping("/queries")
    @Transactional
    public List<Map<String, Object>> queries(@RequestParam(required = false) String origin,
                                              @RequestParam(required = false) String status) {
        seedBenchmark();
        return jdbc.queryForList("""
            SELECT q.id, q.stable_key, q.origin, q.query_text, q.category, q.status, q.created_at,
              (SELECT count(*) FROM evaluation_runs r WHERE r.query_id=q.id) AS run_count,
              (SELECT count(*) FROM evaluation_runs r JOIN evaluation_judgments j ON j.run_id=r.id WHERE r.query_id=q.id) AS judgments
            FROM evaluation_queries q WHERE (?::text IS NULL OR q.origin=?::text) AND (?::text IS NULL OR q.status=?::text)
            ORDER BY CASE q.origin WHEN 'BENCHMARK' THEN 0 ELSE 1 END, q.stable_key NULLS LAST, q.created_at DESC
            """, origin, origin, status, status);
    }

    @PostMapping("/queries")
    public Map<String, Object> createQuery(@RequestBody QueryInput input) {
        String query = checkedQuery(input == null ? null : input.query());
        UUID id = UUID.randomUUID();
        jdbc.update("INSERT INTO evaluation_queries(id, origin, query_text, category) VALUES (?, 'LIVE', ?, ?)",
                id, query, input.category());
        return jdbc.queryForMap("SELECT id, origin, query_text, category, status, created_at FROM evaluation_queries WHERE id=?", id);
    }

    @GetMapping("/experiments")
    public List<Map<String, Object>> experiments() {
        ensureBaseline();
        return jdbc.queryForList("""
            SELECT e.id,e.name,e.description,e.status,e.model_config,e.retrieval_config,e.ranking_config,e.created_at,
              (SELECT count(*) FROM evaluation_runs r WHERE r.experiment_id=e.id) run_count,
              (SELECT count(*) FROM evaluation_judgments j JOIN evaluation_runs r ON r.id=j.run_id WHERE r.experiment_id=e.id) judgment_count
            FROM evaluation_experiments e ORDER BY e.created_at
            """);
    }

    @PostMapping("/experiments")
    public Map<String, Object> createExperiment(@RequestBody ExperimentInput input) {
        if (input == null || input.name() == null || input.name().isBlank() || input.name().length() > 120) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "experiment name is required");
        }
        UUID id = UUID.randomUUID();
        jdbc.update("INSERT INTO evaluation_experiments(id,name,description,baseline_experiment_id,model_config,retrieval_config,ranking_config) VALUES (?,?,?,?::uuid,?::jsonb,?::jsonb,?::jsonb)",
                id, input.name().trim(), input.description() == null ? "" : input.description(), input.baselineId(),
                jsonString(input.modelConfig()), jsonString(input.retrievalConfig()), jsonString(input.rankingConfig()));
        return jdbc.queryForMap("SELECT * FROM evaluation_experiments WHERE id=?", id);
    }

    @PostMapping("/queries/{queryId}/runs")
    public Map<String, Object> run(@PathVariable UUID queryId, @RequestBody(required = false) RunInput input) {
        ensureBaseline();
        seedBenchmark();
        Map<String, Object> query = one("SELECT * FROM evaluation_queries WHERE id=?", queryId);
        UUID experimentId = input == null || input.experimentId() == null
                ? jdbc.queryForObject("SELECT id FROM evaluation_experiments ORDER BY created_at LIMIT 1", UUID.class)
                : input.experimentId();
        one("SELECT id FROM evaluation_experiments WHERE id=? AND status='ACTIVE'", experimentId);
        UUID runId = UUID.randomUUID();
        String text = (String) query.get("query_text");
        String datasetVersion = (String) query.get("dataset_version");
        boolean benchmark = "BENCHMARK".equals(query.get("origin")) && datasetVersion != null;
        jdbc.update("INSERT INTO evaluation_runs(id,query_id,experiment_id,status,query_snapshot) VALUES (?,?,?,'RUNNING',?)",
                runId, queryId, experimentId, text);
        try {
            String sessionId = UUID.randomUUID().toString();
            Map<String,Object> interpretationRequest = new LinkedHashMap<>();
            interpretationRequest.put("test_case_id", benchmark ? query.get("stable_key") : runId.toString());
            interpretationRequest.put("dataset_version", datasetVersion);
            interpretationRequest.put("query", text); interpretationRequest.put("session_id", sessionId);
            interpretationRequest.put("include_raw_output", benchmark);
            Map<String,Object> interpretation = ai.post().uri("/internal/evaluation/query-understanding")
                    .body(interpretationRequest).retrieve().body(Map.class);
            if (interpretation == null || !(interpretation.get("intent") instanceof Map<?,?>))
                throw new IllegalStateException("AI service returned an empty evaluation interpretation");
            @SuppressWarnings("unchecked") Map<String,Object> intent = (Map<String,Object>) interpretation.get("intent");
            @SuppressWarnings("unchecked") Map<String,Object> technicalTrace = (Map<String,Object>) interpretation.get("technical_trace");
            Map<String, Object> result = ai.post().uri("/internal/discovery/search")
                    .body(Map.of("session_id", sessionId, "intent", intent, "limit", 20, "evaluation_run_id", runId.toString()))
                    .retrieve().body(Map.class);
            if (intent == null || result == null) throw new IllegalStateException("AI service returned an empty evaluation response");
            if (technicalTrace != null) {
                Map<String,Object> embedding = new LinkedHashMap<>();
                embedding.put("model_id", "Qwen/Qwen3-Embedding-0.6B");
                embedding.put("model_revision", "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3");
                embedding.put("dimensions", 1024); embedding.put("normalization", "L2");
                embedding.put("space_id", result.get("embedding_space_id"));
                embedding.put("query_embedding_succeeded", result.get("query_embedding_ms") != null);
                embedding.put("hardware", result.get("embedding_hardware"));
                technicalTrace.put("embedding", embedding);
                technicalTrace.put("retrieval_latency_ms", result.get("latency_ms"));
            }
            @SuppressWarnings("unchecked") List<Map<String,Object>> rows = (List<Map<String,Object>>) result.getOrDefault("results", List.of());
            final Map<String,Object> persistedTechnicalTrace = technicalTrace;
            transaction.executeWithoutResult(status -> {
                Map<String,Object> timings = new LinkedHashMap<>();
                timings.put("total_ms", result.getOrDefault("latency_ms", 0));
                timings.put("query_embedding_ms", result.get("query_embedding_ms"));
                timings.put("query_embedding_inference_ms", result.get("query_embedding_inference_ms"));
                timings.put("embedding_model_load_ms", result.get("embedding_model_load_ms"));
                timings.put("embedding_hardware", result.get("embedding_hardware"));
                jdbc.update("UPDATE evaluation_runs SET status='COMPLETED',intent_schema_version=?,intent_snapshot=?::jsonb,provider=?,model_id=?,model_revision=?,prompt_version=?,embedding_model=?,embedding_revision=?,embedding_space_id=?::uuid,retrieval_configuration=?,timings=?::jsonb,dataset_version=?,technical_trace=?::jsonb,completed_at=now() WHERE id=?",
                        intent.get("schema_version"), jsonString(intent), nested(intent,"interpretation","provider", "deterministic-fallback"),
                        nested(intent,"interpretation","model_id", null), nested(intent,"interpretation","model_revision", null),
                        nested(intent,"interpretation","prompt_version", null), "Qwen/Qwen3-Embedding-0.6B",
                        "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3", result.get("embedding_space_id"),
                        result.get("retrieval_configuration_version"), jsonString(timings), datasetVersion,
                        persistedTechnicalTrace == null ? null : jsonString(persistedTechnicalTrace), runId);
                int rank = 0;
                for (Map<String,Object> row : rows) {
                    rank++;
                    UUID movieId = UUID.fromString(String.valueOf(row.get("movie_id")));
                    jdbc.update("INSERT INTO evaluation_results(run_id,movie_id,final_rank,semantic_rank,lexical_rank,retrieval_rank,retrieval_method,ranking_score,score_components,evidence,result_snapshot) VALUES (?,?,?,?,?,?,'hybrid',?,?::jsonb,?::jsonb,?::jsonb)",
                        runId,movieId,rank,row.get("semantic_rank"),row.get("lexical_rank"),row.get("hybrid_rank"),
                        row.get("ranking_score") == null ? (1.0d / rank) : row.get("ranking_score"),
                        jsonString(row.getOrDefault("ranking_components", Map.of())),
                        jsonString(row.getOrDefault("evidence", List.of())), jsonString(row));
                }
                jdbc.update("UPDATE evaluation_queries SET status='IN_PROGRESS',updated_at=now() WHERE id=? AND status='PENDING'", queryId);
            });
            Map<String,Object> response = new LinkedHashMap<>();
            response.put("run_id",runId); response.put("query_id",queryId); response.put("experiment_id",experimentId);
            response.put("intent",intent); response.put("result",result); response.put("technical_trace",technicalTrace);
            return response;
        } catch (RuntimeException exception) {
            jdbc.update("UPDATE evaluation_runs SET status='FAILED',error_category=?,dataset_version=?,technical_trace=?::jsonb,completed_at=now() WHERE id=?",
                    exception.getClass().getSimpleName(), datasetVersion,
                    failedTechnicalTrace(datasetVersion, exception.getClass().getSimpleName()), runId);
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY,"evaluation run failed; the saved run can be retried",exception);
        }
    }

    private String failedTechnicalTrace(String datasetVersion, String errorType) {
        Map<String,Object> trace = new LinkedHashMap<>();
        trace.put("dataset_version", datasetVersion);
        trace.put("failure_category", "EVALUATION_RUN_FAILED");
        trace.put("error_type", errorType);
        return jsonString(trace);
    }

    @GetMapping("/queries/{queryId}/runs")
    public List<Map<String, Object>> queryRuns(@PathVariable UUID queryId) {
        one("SELECT id FROM evaluation_queries WHERE id=?", queryId);
        return jdbc.queryForList("""
            SELECT r.id AS run_id,r.query_id,r.experiment_id,r.status,r.started_at,r.completed_at,
              count(DISTINCT er.movie_id) AS result_count,count(DISTINCT j.movie_id) AS judged_count,
              count(DISTINCT cj.run_id) AS constraint_judged
            FROM evaluation_runs r LEFT JOIN evaluation_results er ON er.run_id=r.id
            LEFT JOIN evaluation_judgments j ON j.run_id=r.id AND j.movie_id=er.movie_id
            LEFT JOIN evaluation_constraint_judgments cj ON cj.run_id=r.id
            WHERE r.query_id=? GROUP BY r.id ORDER BY r.started_at DESC
            """, queryId);
    }

    @GetMapping("/runs/{runId}")
    public Map<String, Object> runDetails(@PathVariable UUID runId) {
        Map<String,Object> run = one("SELECT *,intent_snapshot::text AS intent_snapshot_json,timings::text AS timings_json,technical_trace::text AS technical_trace_json FROM evaluation_runs WHERE id=?", runId);
        run.put("intent", parseJsonColumn(run.get("intent_snapshot_json")));
        run.put("technical_trace", parseJsonColumn(run.get("technical_trace_json")));
        List<Map<String,Object>> resultRows = jdbc.queryForList("SELECT run_id,movie_id,final_rank,semantic_rank,lexical_rank,retrieval_rank,retrieval_method,ranking_score,score_components::text AS score_components,evidence::text AS evidence,result_snapshot::text AS result_snapshot FROM evaluation_results WHERE run_id=? ORDER BY final_rank", runId);
        List<Object> snapshots = new ArrayList<>();
        for (Map<String,Object> row : resultRows) snapshots.add(parseJsonColumn(row.get("result_snapshot")));
        Map<String,Object> result = new LinkedHashMap<>();
        result.put("results", snapshots);
        result.put("latency_ms", parseJsonColumn(run.get("timings_json")) instanceof Map<?,?> timing ? timing.get("total_ms") : null);
        result.put("retrieval_configuration_version", run.get("retrieval_configuration"));
        result.put("embedding_space_id", run.get("embedding_space_id"));
        run.put("result", result);
        run.put("result_rows", resultRows);
        run.put("judgments", jdbc.queryForList("SELECT * FROM evaluation_judgments WHERE run_id=? ORDER BY reviewed_rank", runId));
        run.put("judgment_history", jdbc.queryForList("SELECT h.* FROM evaluation_judgment_history h JOIN evaluation_judgments j ON j.id=h.judgment_id WHERE j.run_id=? ORDER BY h.created_at,h.id", runId));
        List<Map<String,Object>> constraint = jdbc.queryForList("SELECT * FROM evaluation_constraint_judgments WHERE run_id=?", runId);
        run.put("constraint_judgment", constraint.isEmpty() ? null : constraint.getFirst());
        run.put("constraint_judgment_history", jdbc.queryForList("SELECT * FROM evaluation_constraint_judgment_history WHERE run_id=? ORDER BY created_at,id", runId));
        return run;
    }

    @GetMapping("/models/technical-runs")
    public List<Map<String,Object>> technicalRuns(@RequestParam(defaultValue = "50") int limit) {
        if (limit < 1 || limit > 200) throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "limit must be 1 to 200");
        List<Map<String,Object>> rows = jdbc.queryForList("""
            SELECT r.id AS run_id,r.query_id,r.experiment_id,r.status,r.provider,r.model_id,r.model_revision,
              r.prompt_version,r.dataset_version,r.started_at,r.completed_at,r.error_category,
              r.technical_trace::text AS technical_trace_json,r.timings::text AS timings_json,q.stable_key
            FROM evaluation_runs r JOIN evaluation_queries q ON q.id=r.query_id
            WHERE r.technical_trace IS NOT NULL ORDER BY r.started_at DESC LIMIT ?
            """, limit);
        rows.forEach(row -> { row.put("technical_trace", parseJsonColumn(row.remove("technical_trace_json")));
                              row.put("timings", parseJsonColumn(row.remove("timings_json"))); });
        return rows;
    }

    @GetMapping("/models/technical-summary")
    public List<Map<String,Object>> technicalSummary() {
        return jdbc.queryForList("""
            SELECT provider,model_id,model_revision,prompt_version,dataset_version,
              count(*) AS run_count,
              count(*) FILTER (WHERE status='FAILED' OR technical_trace->>'failure_category' IS NOT NULL) AS failures,
              avg(CASE WHEN technical_trace ? 'schema_valid' THEN CASE WHEN technical_trace->>'schema_valid'='true' THEN 1.0 ELSE 0.0 END END) AS schema_valid_rate,
              avg(CASE WHEN technical_trace ? 'evidence_span_valid' THEN CASE WHEN technical_trace->>'evidence_span_valid'='true' THEN 1.0 ELSE 0.0 END END) AS evidence_span_valid_rate,
              avg(CASE WHEN technical_trace->'deterministic_gate' ? 'gate_passed' THEN CASE WHEN technical_trace->'deterministic_gate'->>'gate_passed'='true' THEN 1.0 ELSE 0.0 END END) AS deterministic_gate_pass_rate,
              avg((technical_trace->>'inference_latency_ms')::double precision) AS mean_inference_latency_ms,
              avg((technical_trace->>'model_load_latency_ms')::double precision) AS mean_model_load_latency_ms,
              avg((timings->>'query_embedding_ms')::double precision) AS mean_query_embedding_latency_ms
            FROM evaluation_runs WHERE technical_trace IS NOT NULL
            GROUP BY provider,model_id,model_revision,prompt_version,dataset_version
            ORDER BY max(started_at) DESC
            """);
    }

    @GetMapping("/experiments/{candidateId}/technical-compare/{baselineId}")
    public Map<String,Object> compareTechnicalRuns(@PathVariable UUID candidateId, @PathVariable UUID baselineId) {
        one("SELECT id FROM evaluation_experiments WHERE id=?", candidateId);
        one("SELECT id FROM evaluation_experiments WHERE id=?", baselineId);
        List<Map<String,Object>> rows = jdbc.queryForList("""
            SELECT q.stable_key, c.technical_trace::text AS candidate_trace, b.technical_trace::text AS baseline_trace,
              c.intent_snapshot::text AS candidate_intent,b.intent_snapshot::text AS baseline_intent,
              c.timings::text AS candidate_timings,b.timings::text AS baseline_timings
            FROM evaluation_runs c JOIN evaluation_runs b ON b.query_id=c.query_id
            JOIN evaluation_queries q ON q.id=c.query_id
            WHERE c.experiment_id=? AND b.experiment_id=? AND c.status='COMPLETED' AND b.status='COMPLETED'
              AND c.dataset_version=b.dataset_version AND c.dataset_version IS NOT NULL
            ORDER BY q.stable_key
            """, candidateId, baselineId);
        List<Map<String,Object>> paired = new ArrayList<>();
        for (Map<String,Object> row : rows) {
            Map<?,?> ct = asMap(parseJsonColumn(row.get("candidate_trace")));
            Map<?,?> bt = asMap(parseJsonColumn(row.get("baseline_trace")));
            Map<?,?> ci = asMap(parseJsonColumn(row.get("candidate_intent")));
            Map<?,?> bi = asMap(parseJsonColumn(row.get("baseline_intent")));
            Map<?,?> ctime = asMap(parseJsonColumn(row.get("candidate_timings")));
            Map<?,?> btime = asMap(parseJsonColumn(row.get("baseline_timings")));
            paired.add(Map.of("stable_key", row.get("stable_key"),
                    "candidate", technicalPoint(ct, ctime, ci), "baseline", technicalPoint(bt, btime, bi)));
        }
        Map<String,Object> out = new LinkedHashMap<>();
        out.put("candidate_experiment_id", candidateId); out.put("baseline_experiment_id", baselineId);
        out.put("paired_technical_runs", paired.size()); out.put("comparisons", paired);
        out.put("semantics", "Technical validity and latency only. These values are not human accuracy or recommendation relevance metrics.");
        return out;
    }

    private static Map<?,?> asMap(Object value) { return value instanceof Map<?,?> map ? map : Map.of(); }
    private static Map<String,Object> technicalPoint(Map<?,?> trace, Map<?,?> timings, Map<?,?> intent) {
        Map<?,?> gate = asMap(trace.get("deterministic_gate"));
        Map<String,Object> point = new LinkedHashMap<>();
        for (String key : List.of("provider","model_id","model_revision","prompt_version","schema_valid",
                "evidence_span_valid","failure_category","inference_latency_ms","model_load_latency_ms",
                "initialization_or_inference_elapsed_ms","input_token_count","output_token_count","hardware")) point.put(key, trace.get(key));
        point.put("gate_passed", gate.get("gate_passed"));
        point.put("query_embedding_ms", timings.get("query_embedding_ms"));
        point.put("query_embedding_inference_ms", timings.get("query_embedding_inference_ms"));
        point.put("embedding_model_load_ms", timings.get("embedding_model_load_ms"));
        point.put("embedding_hardware", timings.get("embedding_hardware"));
        point.put("embedding", trace.get("embedding"));
        point.put("extraction_counts", Map.of(
                "requirements", listSize(intent.get("required_constraints")),
                "preferences", listSize(intent.get("preferred_attributes")),
                "exclusions", listSize(intent.get("excluded_attributes")),
                "reference_movies", listSize(intent.get("reference_movies"))));
        return point;
    }
    private static int listSize(Object value) { return value instanceof List<?> list ? list.size() : 0; }

    @GetMapping("/runs/{runId}/judgment-history")
    public List<Map<String,Object>> judgmentHistory(@PathVariable UUID runId,
                                                     @RequestParam(required = false) UUID movieId) {
        one("SELECT id FROM evaluation_runs WHERE id=?", runId);
        if (movieId == null) return jdbc.queryForList("SELECT h.* FROM evaluation_judgment_history h JOIN evaluation_judgments j ON j.id=h.judgment_id WHERE j.run_id=? ORDER BY h.created_at,h.id", runId);
        return jdbc.queryForList("SELECT h.* FROM evaluation_judgment_history h JOIN evaluation_judgments j ON j.id=h.judgment_id WHERE j.run_id=? AND j.movie_id=? ORDER BY h.created_at,h.id", runId, movieId);
    }

    @GetMapping("/runs/{runId}/constraint-judgment-history")
    public List<Map<String,Object>> constraintJudgmentHistory(@PathVariable UUID runId) {
        one("SELECT id FROM evaluation_runs WHERE id=?", runId);
        return jdbc.queryForList("SELECT * FROM evaluation_constraint_judgment_history WHERE run_id=? ORDER BY created_at,id", runId);
    }

    @PostMapping("/runs/{runId}/judgments")
    @Transactional
    public Map<String,Object> saveJudgment(@PathVariable UUID runId, @RequestBody JudgmentInput input) {
        if (input == null || input.movieId() == null) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"movie is required");
        validateReviewerAndReason(input.reviewer(), input.reason());
        Integer expectedScore = relevanceScore(input.category());
        if (!java.util.Objects.equals(expectedScore, input.score())) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"score must match the selected relevance category");
        }
        if (input.notes() != null && input.notes().length() > 1000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"notes must be 0 to 1000 characters");
        Integer rank = jdbc.query("SELECT final_rank FROM evaluation_results WHERE run_id=? AND movie_id=?",
                rs -> rs.next() ? rs.getInt(1) : null, runId, input.movieId());
        if (rank == null) throw new ResponseStatusException(HttpStatus.NOT_FOUND,"movie is not in this evaluation run");
        jdbc.update("""
          INSERT INTO evaluation_judgments(run_id,movie_id,reviewed_rank,category,score,reviewer,notes,reason,needs_review)
          VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id,movie_id) DO UPDATE SET reviewed_rank=excluded.reviewed_rank,
          category=excluded.category,score=excluded.score,reviewer=excluded.reviewer,notes=excluded.notes,
          reason=excluded.reason,needs_review=excluded.needs_review,updated_at=now()
          """, runId,input.movieId(),rank,input.category(),input.score(),input.reviewer().trim(),input.notes()==null?"":input.notes(),input.reason().trim(),input.needsReview());
        Map<String,Object> progress=jdbc.queryForMap("""
          SELECT r.query_id,count(DISTINCT er.movie_id) result_count,count(DISTINCT j.movie_id) judged_count,
            coalesce(bool_or(j.needs_review),false) needs_review
          FROM evaluation_runs r LEFT JOIN evaluation_results er ON er.run_id=r.id
          LEFT JOIN evaluation_judgments j ON j.run_id=r.id AND j.movie_id=er.movie_id
          WHERE r.id=? GROUP BY r.query_id
          """,runId);
        int resultCount=((Number)progress.get("result_count")).intValue();int judgedCount=((Number)progress.get("judged_count")).intValue();
        if(resultCount>0){
            String queryStatus=Boolean.TRUE.equals(progress.get("needs_review"))?"NEEDS_REVIEW":judgedCount<resultCount?"IN_PROGRESS":"COMPLETED";
            jdbc.update("UPDATE evaluation_queries SET status=?,updated_at=now() WHERE id=?",queryStatus,progress.get("query_id"));
        }
        return one("SELECT * FROM evaluation_judgments WHERE run_id=? AND movie_id=?",runId,input.movieId());
    }

    @PostMapping("/runs/{runId}/constraint-judgment")
    @Transactional
    public Map<String,Object> saveConstraintJudgment(@PathVariable UUID runId, @RequestBody ConstraintJudgmentInput input) {
        one("SELECT id FROM evaluation_runs WHERE id=? AND status='COMPLETED'", runId);
        if (input == null) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"constraint judgment is required");
        validateReviewerAndReason(input.reviewer(), input.reason());
        Integer expected = constraintScore(input.category());
        if (!java.util.Objects.equals(expected, input.score())) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"score must match the selected constraint-accuracy category");
        }
        jdbc.update("""
            INSERT INTO evaluation_constraint_judgments(run_id,category,score,reviewer,reason)
            VALUES (?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET category=excluded.category,score=excluded.score,
              reviewer=excluded.reviewer,reason=excluded.reason,updated_at=now()
            """, runId, input.category(), input.score(), input.reviewer().trim(), input.reason().trim());
        return one("SELECT * FROM evaluation_constraint_judgments WHERE run_id=?", runId);
    }

    @PostMapping("/queries/{queryId}/promote")
    @Transactional
    public Map<String,Object> promote(@PathVariable UUID queryId, @RequestBody QueryPromotionInput input) {
        if (input == null) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"promotion rationale is required");
        validateReviewerAndReason(input.reviewer(), input.reason());
        int judged = jdbc.queryForObject("""
            SELECT count(*) FROM evaluation_runs r
            WHERE r.query_id=? AND r.status='COMPLETED'
              AND EXISTS (SELECT 1 FROM evaluation_results er WHERE er.run_id=r.id)
              AND NOT EXISTS (SELECT 1 FROM evaluation_results er LEFT JOIN evaluation_judgments j
                ON j.run_id=er.run_id AND j.movie_id=er.movie_id
                WHERE er.run_id=r.id AND (j.id IS NULL OR j.needs_review))
              AND EXISTS (SELECT 1 FROM evaluation_constraint_judgments cj WHERE cj.run_id=r.id AND cj.category<>'NOT_APPLICABLE')
            """, Integer.class, queryId);
        if (judged == 0) throw new ResponseStatusException(HttpStatus.CONFLICT,"a live query needs a fully human-judged run and constraint review before promotion");
        int changed = jdbc.update("UPDATE evaluation_queries SET origin='BENCHMARK',stable_key=coalesce(stable_key,'live-'||substr(id::text,1,8)),promoted_by=?,promotion_reason=?,promoted_at=now(),updated_at=now() WHERE id=? AND origin='LIVE'",
                input.reviewer().trim(), input.reason().trim(), queryId);
        if (changed == 0) throw new ResponseStatusException(HttpStatus.CONFLICT,"only a live query can be promoted");
        return one("SELECT id,stable_key,origin,query_text,category,status,promoted_by,promotion_reason,promoted_at FROM evaluation_queries WHERE id=?",queryId);
    }

    @GetMapping("/metrics")
    public Map<String,Object> metrics() {
        List<Map<String,Object>> experiments = jdbc.queryForList("SELECT id,name FROM evaluation_experiments ORDER BY created_at");
        List<Map<String,Object>> byExperiment = new ArrayList<>();
        int fullyJudged = 0;
        for (Map<String,Object> experiment : experiments) {
            UUID experimentId = (UUID) experiment.get("id");
            Map<String,Object> aggregate = aggregateExperiment(experimentId);
            aggregate.put("experiment_id", experimentId);
            aggregate.put("experiment_name", experiment.get("name"));
            fullyJudged += ((Number) aggregate.get("fully_judged_runs")).intValue();
            byExperiment.add(aggregate);
        }
        return Map.of("fully_judged_runs", fullyJudged, "metrics", byExperiment,
            "metric_snapshots", jdbc.queryForList("SELECT id,experiment_id,metric_version,metrics::text AS metrics,judged_query_count,computed_at FROM evaluation_metrics ORDER BY computed_at DESC"),
            "pending_query_count", jdbc.queryForObject("SELECT count(*) FROM evaluation_queries WHERE status<>'COMPLETED'", Integer.class),
            "judgment_count", jdbc.queryForObject("SELECT count(*) FROM evaluation_judgments", Integer.class),
            "constraint_judgment_count", jdbc.queryForObject("SELECT count(*) FROM evaluation_constraint_judgments", Integer.class));
    }

    @PostMapping("/metrics/recompute")
    @Transactional
    public Map<String,Object> recomputeMetrics(@RequestBody MetricSnapshotInput input) {
        if (input == null || input.experimentId() == null) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"experiment_id is required");
        Map<String,Object> aggregate = aggregateExperiment(input.experimentId());
        int judged = ((Number) aggregate.get("fully_judged_runs")).intValue();
        if (judged == 0) throw new ResponseStatusException(HttpStatus.CONFLICT,"no fully human-judged runs are available for this experiment");
        String version = "human-judged-v1-" + UUID.randomUUID();
        Map<String,Object> snapshot = new LinkedHashMap<>(aggregate);
        snapshot.put("metric_definition", "P@5 and R@5 use binary relevance (Relevant/Highly relevant); NDCG@5 uses graded 0-4 gains; MRR uses the first relevant item over the complete judged list; recall denominator is relevant items in the fully judged retrieved list; constraint_accuracy is mean human score / 4 and excludes NOT_APPLICABLE.");
        Long id = jdbc.queryForObject("INSERT INTO evaluation_metrics(experiment_id,metric_version,metrics,judged_query_count) VALUES (?,?,?::jsonb,?) RETURNING id",
                Long.class, input.experimentId(), version, jsonString(snapshot), judged);
        return one("SELECT id,experiment_id,metric_version,metrics::text AS metrics,judged_query_count,computed_at FROM evaluation_metrics WHERE id=?", id);
    }

    @GetMapping("/experiments/{experimentId}/promotion-history")
    public List<Map<String,Object>> promotionHistory(@PathVariable UUID experimentId) {
        one("SELECT id FROM evaluation_experiments WHERE id=?", experimentId);
        return jdbc.queryForList("SELECT * FROM evaluation_experiment_promotions WHERE experiment_id=? ORDER BY promoted_at DESC", experimentId);
    }

    @PostMapping("/experiments/{experimentId}/promote")
    @Transactional
    public Map<String,Object> promoteExperiment(@PathVariable UUID experimentId, @RequestBody ExperimentPromotionInput input) {
        if (input == null || input.baselineExperimentId() == null) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"baseline experiment is required");
        validateReviewerAndReason(input.reviewer(), input.reason());
        if (experimentId.equals(input.baselineExperimentId())) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"candidate and baseline must differ");
        Map<String,Object> comparison = comparison(experimentId, input.baselineExperimentId());
        int paired = ((Number) comparison.get("shared_fully_judged_query_count")).intValue();
        if (paired < 10) throw new ResponseStatusException(HttpStatus.CONFLICT,"promotion requires at least 10 queries fully judged for both experiments");
        @SuppressWarnings("unchecked") Map<String,Object> candidate = (Map<String,Object>) comparison.get("candidate_metrics");
        @SuppressWarnings("unchecked") Map<String,Object> baseline = (Map<String,Object>) comparison.get("baseline_metrics");
        if (candidate.get("ndcg_at_5") == null || baseline.get("ndcg_at_5") == null
                || candidate.get("constraint_accuracy") == null || baseline.get("constraint_accuracy") == null) {
            throw new ResponseStatusException(HttpStatus.CONFLICT,"promotion requires relevance and constraint-accuracy judgments for both experiments");
        }
        if (((Number) candidate.get("ndcg_at_5")).doubleValue() <= ((Number) baseline.get("ndcg_at_5")).doubleValue()
                || ((Number) candidate.get("constraint_accuracy")).doubleValue() < ((Number) baseline.get("constraint_accuracy")).doubleValue()) {
            throw new ResponseStatusException(HttpStatus.CONFLICT,"candidate does not meet the recorded NDCG and constraint-accuracy promotion gates");
        }
        UUID promotionId = jdbc.queryForObject("INSERT INTO evaluation_experiment_promotions(experiment_id,baseline_experiment_id,reviewer,reason,shared_judged_query_count,comparison_snapshot) VALUES (?,?,?,?,?,?::jsonb) RETURNING id",
                UUID.class, experimentId, input.baselineExperimentId(), input.reviewer().trim(), input.reason().trim(), paired, jsonString(comparison));
        return one("SELECT * FROM evaluation_experiment_promotions WHERE id=?", promotionId);
    }

    @GetMapping("/experiments/{experimentId}/compare/{baselineId}")
    public Map<String,Object> compare(@PathVariable UUID experimentId,@PathVariable UUID baselineId){
        if (experimentId.equals(baselineId)) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"candidate and baseline must differ");
        return comparison(experimentId, baselineId);
    }

    private Map<String,Object> comparison(UUID candidateId, UUID baselineId) {
        one("SELECT id FROM evaluation_experiments WHERE id=?", candidateId);
        one("SELECT id FROM evaluation_experiments WHERE id=?", baselineId);
        List<Map<String,Object>> runPairs = jdbc.queryForList("""
          WITH candidate AS (SELECT DISTINCT ON (query_id) query_id,id FROM evaluation_runs WHERE experiment_id=? AND status='COMPLETED' ORDER BY query_id,started_at DESC),
          baseline AS (SELECT DISTINCT ON (query_id) query_id,id FROM evaluation_runs WHERE experiment_id=? AND status='COMPLETED' ORDER BY query_id,started_at DESC)
          SELECT q.query_text,c.query_id,c.id candidate_run_id,b.id baseline_run_id
          FROM candidate c JOIN baseline b ON b.query_id=c.query_id JOIN evaluation_queries q ON q.id=c.query_id ORDER BY q.query_text
          """, candidateId, baselineId);
        List<Map<String,Object>> queryComparisons = new ArrayList<>();
        List<HumanEvaluationMetricCalculator.Metrics> candidateMetrics = new ArrayList<>();
        List<HumanEvaluationMetricCalculator.Metrics> baselineMetrics = new ArrayList<>();
        for (Map<String,Object> pair : runPairs) {
            UUID candidateRun = (UUID) pair.get("candidate_run_id");
            UUID baselineRun = (UUID) pair.get("baseline_run_id");
            HumanEvaluationMetricCalculator.Metrics cm = runMetrics(candidateRun);
            HumanEvaluationMetricCalculator.Metrics bm = runMetrics(baselineRun);
            Map<String,Object> row = new LinkedHashMap<>(pair);
            row.put("candidate_fully_judged", cm != null);
            row.put("baseline_fully_judged", bm != null);
            row.put("candidate_results", resultSnapshots(candidateRun));
            row.put("baseline_results", resultSnapshots(baselineRun));
            if (cm != null && bm != null) {
                candidateMetrics.add(cm);
                baselineMetrics.add(bm);
                row.put("paired_judgment", true);
            } else row.put("paired_judgment", false);
            queryComparisons.add(row);
        }
        Map<String,Object> candidateAggregate = aggregateMetrics(candidateMetrics);
        Map<String,Object> baselineAggregate = aggregateMetrics(baselineMetrics);
        Map<String,Object> delta = new LinkedHashMap<>();
        for (String key : List.of("precision_at_5", "recall_at_5", "ndcg_at_5", "mrr", "constraint_accuracy")) {
            Object c = candidateAggregate.get(key), b = baselineAggregate.get(key);
            delta.put(key, c instanceof Number cn && b instanceof Number bn ? cn.doubleValue() - bn.doubleValue() : null);
        }
        return Map.of("candidate_experiment_id", candidateId, "baseline_experiment_id", baselineId,
                "shared_query_count", runPairs.size(), "shared_fully_judged_query_count", candidateMetrics.size(),
                "candidate_metrics", candidateAggregate, "baseline_metrics", baselineAggregate,
                "metric_delta", delta, "queries", queryComparisons,
                "promotion_policy", "At least 10 shared fully judged queries; candidate NDCG@5 must exceed baseline and candidate constraint accuracy must be at least baseline.");
    }

    private Object parseJsonColumn(Object value) {
        if (value instanceof String text) {
            try { return json.readValue(text, Object.class); }
            catch (Exception exception) { throw new IllegalStateException("stored comparison JSON is invalid", exception); }
        }
        return value;
    }

    private List<Object> resultSnapshots(UUID runId) {
        List<Map<String,Object>> rows = jdbc.queryForList("SELECT result_snapshot::text AS snapshot FROM evaluation_results WHERE run_id=? ORDER BY final_rank", runId);
        return rows.stream().map(row -> parseJsonColumn(row.get("snapshot"))).toList();
    }

    private HumanEvaluationMetricCalculator.Metrics runMetrics(UUID runId) {
        List<Map<String,Object>> rows = jdbc.queryForList("""
            SELECT er.final_rank,j.category,j.needs_review FROM evaluation_results er
            LEFT JOIN evaluation_judgments j ON j.run_id=er.run_id AND j.movie_id=er.movie_id
            WHERE er.run_id=? ORDER BY er.final_rank
            """, runId);
        if (rows.isEmpty() || rows.stream().anyMatch(row -> row.get("category") == null || Boolean.TRUE.equals(row.get("needs_review")))) return null;
        List<HumanEvaluationMetricCalculator.Judgment> judgments = rows.stream().map(row ->
                new HumanEvaluationMetricCalculator.Judgment(((Number) row.get("final_rank")).intValue(),
                        String.valueOf(row.get("category")), Boolean.TRUE.equals(row.get("needs_review")))).toList();
        List<Map<String,Object>> constraintRows = jdbc.queryForList("SELECT category,score FROM evaluation_constraint_judgments WHERE run_id=?", runId);
        Integer constraintScore = constraintRows.isEmpty() || "NOT_APPLICABLE".equals(constraintRows.getFirst().get("category"))
                ? null : ((Number) constraintRows.getFirst().get("score")).intValue();
        try { return HumanEvaluationMetricCalculator.calculate(judgments, constraintScore); }
        catch (IllegalArgumentException exception) { return null; }
    }

    private Map<String,Object> aggregateExperiment(UUID experimentId) {
        List<UUID> runIds = jdbc.queryForList("SELECT id FROM evaluation_runs WHERE experiment_id=? AND status='COMPLETED' ORDER BY started_at", UUID.class, experimentId);
        List<HumanEvaluationMetricCalculator.Metrics> points = new ArrayList<>();
        for (UUID runId : runIds) {
            HumanEvaluationMetricCalculator.Metrics point = runMetrics(runId);
            if (point != null) points.add(point);
        }
        return aggregateMetrics(points);
    }

    private Map<String,Object> aggregateMetrics(List<HumanEvaluationMetricCalculator.Metrics> points) {
        Map<String,Object> output = new LinkedHashMap<>();
        output.put("fully_judged_runs", points.size());
        output.put("precision_at_5", meanOrNull(points.stream().map(HumanEvaluationMetricCalculator.Metrics::precisionAt5).toList()));
        output.put("recall_at_5", meanOrNull(points.stream().map(HumanEvaluationMetricCalculator.Metrics::recallAt5).toList()));
        output.put("ndcg_at_5", meanOrNull(points.stream().map(HumanEvaluationMetricCalculator.Metrics::ndcgAt5).toList()));
        output.put("mrr", meanOrNull(points.stream().map(HumanEvaluationMetricCalculator.Metrics::mrr).toList()));
        output.put("constraint_accuracy", meanOrNull(points.stream().map(HumanEvaluationMetricCalculator.Metrics::constraintAccuracy).filter(java.util.Objects::nonNull).toList()));
        output.put("constraint_judged_runs", points.stream().filter(point -> point.constraintAccuracy() != null).count());
        output.put("semantics", "Precision@5 uses binary relevance; Recall@5 denominator is relevant items in each fully judged retrieved list; NDCG@5 uses graded 0-4 labels; MRR uses the first relevant result across the complete list; constraint_accuracy is the mean of human intent-accuracy scores divided by four, excluding not-applicable.");
        return output;
    }

    private static Double meanOrNull(List<Double> values) {
        return values.isEmpty() ? null : values.stream().mapToDouble(Double::doubleValue).average().orElse(0.0);
    }

    private static Integer relevanceScore(String category) {
        if (category == null) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"relevance category is required");
        return switch (category) {
            case "HIGHLY_RELEVANT" -> 4;
            case "RELEVANT" -> 3;
            case "PARTIALLY_RELEVANT" -> 2;
            case "NOT_RELEVANT" -> 0;
            case "CANNOT_DETERMINE" -> null;
            default -> throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"unknown relevance category");
        };
    }

    private static Integer constraintScore(String category) {
        if (category == null) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"constraint-accuracy category is required");
        return switch (category) {
            case "ACCURATE" -> 4;
            case "PARTIALLY_ACCURATE" -> 2;
            case "INCORRECT" -> 0;
            case "NOT_APPLICABLE" -> null;
            default -> throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"unknown constraint-accuracy category");
        };
    }

    private static void validateReviewerAndReason(String reviewer, String reason) {
        if (reviewer == null || reviewer.trim().length() < 2 || reviewer.trim().length() > 120)
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"reviewer must contain 2 to 120 characters");
        if (reason == null || reason.trim().length() < 5 || reason.trim().length() > 1000)
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"rationale must contain 5 to 1000 characters");
    }

    private void seedBenchmark() {
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(resources.getResource("classpath:evaluation/phase5-query-set-v1.jsonl").getInputStream(), StandardCharsets.UTF_8))) {
            String line;
            while ((line=reader.readLine())!=null) {
                Map<String,Object> row=json.readValue(line,new TypeReference<>(){});
                jdbc.update("INSERT INTO evaluation_queries(stable_key,origin,query_text,category,status,dataset_version) VALUES (?,'BENCHMARK',?,?,?,?) ON CONFLICT(stable_key) DO UPDATE SET dataset_version=COALESCE(evaluation_queries.dataset_version,excluded.dataset_version) WHERE evaluation_queries.origin='BENCHMARK' AND evaluation_queries.query_text=excluded.query_text",
                    row.get("query_id"),row.get("query"),row.get("query_type"),row.get("judgment_status").equals("COMPLETE")?"COMPLETED":"PENDING",row.get("dataset_version"));
            }
        } catch (Exception exception) { throw new IllegalStateException("benchmark catalog could not be loaded",exception); }
    }

    private void ensureBaseline() {
        jdbc.update("INSERT INTO evaluation_experiments(name,description) SELECT 'Baseline','Current deterministic intent and hybrid retrieval configuration' WHERE NOT EXISTS(SELECT 1 FROM evaluation_experiments)");
    }
    private Map<String,Object> one(String sql,Object... args) {
        List<Map<String,Object>> rows=jdbc.queryForList(sql,args);
        if(rows.isEmpty()) throw new ResponseStatusException(HttpStatus.NOT_FOUND,"evaluation record not found");
        return rows.getFirst();
    }
    private String jsonString(Object value) { try { return json.writeValueAsString(value==null?Map.of():value); } catch(Exception e){throw new IllegalArgumentException("invalid JSON value",e);} }
    private static Object nested(Map<String,Object> source,String key,String field,Object fallback) {
        Object value=source.get(key);
        if (value instanceof Map<?,?> map) return map.containsKey(field) ? map.get(field) : fallback;
        return fallback;
    }
    private static String checkedQuery(String value) {
        if(value==null||value.trim().length()<2||value.length()>500) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"query must contain 2 to 500 characters");
        return value.trim();
    }
    public record QueryInput(String query,String category){}
    public record ExperimentInput(String name,String description,UUID baselineId,Map<String,Object> modelConfig,Map<String,Object> retrievalConfig,Map<String,Object> rankingConfig){}
    public record RunInput(UUID experimentId){}
    public record JudgmentInput(UUID movieId,String category,Integer score,String reviewer,String notes,String reason,boolean needsReview){}
    public record ConstraintJudgmentInput(String category,Integer score,String reviewer,String reason){}
    public record QueryPromotionInput(String reviewer,String reason){}
    public record ExperimentPromotionInput(UUID baselineExperimentId,String reviewer,String reason){}
    public record MetricSnapshotInput(UUID experimentId){}
}
