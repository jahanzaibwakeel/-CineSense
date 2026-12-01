CREATE TABLE evaluation_queries (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    stable_key TEXT UNIQUE,
    origin TEXT NOT NULL CHECK (origin IN ('BENCHMARK', 'LIVE')),
    query_text TEXT NOT NULL CHECK (length(btrim(query_text)) BETWEEN 2 AND 500),
    category TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','IN_PROGRESS','COMPLETED','NEEDS_REVIEW')),
    promoted_from UUID REFERENCES evaluation_queries(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE evaluation_experiments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 120),
    description TEXT NOT NULL DEFAULT '',
    baseline_experiment_id UUID REFERENCES evaluation_experiments(id),
    model_config JSONB NOT NULL DEFAULT '{}'::jsonb,
    retrieval_config JSONB NOT NULL DEFAULT '{"version":"rrf-v1-k60"}'::jsonb,
    ranking_config JSONB NOT NULL DEFAULT '{"version":"intent-rank-v1"}'::jsonb,
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','ARCHIVED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE evaluation_runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    query_id UUID NOT NULL REFERENCES evaluation_queries(id),
    experiment_id UUID NOT NULL REFERENCES evaluation_experiments(id),
    status TEXT NOT NULL CHECK (status IN ('RUNNING','COMPLETED','FAILED')),
    query_snapshot TEXT NOT NULL,
    intent_schema_version TEXT,
    intent_snapshot JSONB,
    provider TEXT NOT NULL DEFAULT 'deterministic-fallback',
    model_id TEXT,
    model_revision TEXT,
    prompt_version TEXT,
    embedding_model TEXT,
    embedding_revision TEXT,
    embedding_space_id UUID,
    retrieval_configuration TEXT,
    ranking_configuration TEXT NOT NULL DEFAULT 'intent-rank-v1',
    timings JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_category TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ
);

CREATE TABLE evaluation_query_embeddings (
    run_id UUID PRIMARY KEY REFERENCES evaluation_runs(id) ON DELETE CASCADE,
    query_hash CHAR(64) NOT NULL,
    model_id TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    embedding_space_id UUID NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions = 1024),
    normalization TEXT NOT NULL CHECK (normalization = 'L2'),
    embedding VECTOR(1024) NOT NULL,
    generation_ms DOUBLE PRECISION NOT NULL CHECK (generation_ms >= 0),
    generated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX evaluation_query_embeddings_hash_idx ON evaluation_query_embeddings(query_hash, model_revision, embedding_space_id);

CREATE TABLE evaluation_results (
    run_id UUID NOT NULL REFERENCES evaluation_runs(id) ON DELETE CASCADE,
    movie_id UUID NOT NULL REFERENCES movies(id),
    final_rank INTEGER NOT NULL CHECK (final_rank > 0),
    semantic_rank INTEGER,
    lexical_rank INTEGER,
    retrieval_rank INTEGER,
    retrieval_method TEXT NOT NULL,
    ranking_score DOUBLE PRECISION NOT NULL,
    score_components JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
    result_snapshot JSONB NOT NULL,
    PRIMARY KEY (run_id, movie_id),
    UNIQUE (run_id, final_rank)
);

CREATE TABLE evaluation_judgments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id UUID NOT NULL REFERENCES evaluation_runs(id) ON DELETE CASCADE,
    movie_id UUID NOT NULL REFERENCES movies(id),
    reviewed_rank INTEGER NOT NULL CHECK (reviewed_rank > 0),
    category TEXT NOT NULL CHECK (category IN ('HIGHLY_RELEVANT','RELEVANT','PARTIALLY_RELEVANT','NOT_RELEVANT','CANNOT_DETERMINE')),
    score SMALLINT CHECK (score BETWEEN 0 AND 4),
    reviewer TEXT NOT NULL CHECK (length(btrim(reviewer)) BETWEEN 1 AND 120),
    notes TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000),
    needs_review BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (run_id, movie_id)
);

CREATE TABLE evaluation_judgment_history (
    id BIGSERIAL PRIMARY KEY,
    judgment_id UUID NOT NULL REFERENCES evaluation_judgments(id),
    action TEXT NOT NULL CHECK (action IN ('CREATED','UPDATED')),
    previous_value JSONB,
    new_value JSONB NOT NULL,
    reviewer TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE evaluation_metrics (
    id BIGSERIAL PRIMARY KEY,
    experiment_id UUID NOT NULL REFERENCES evaluation_experiments(id) ON DELETE CASCADE,
    metric_version TEXT NOT NULL,
    metrics JSONB NOT NULL,
    judged_query_count INTEGER NOT NULL CHECK (judged_query_count >= 0),
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (experiment_id, metric_version)
);

CREATE INDEX evaluation_queries_origin_status_idx ON evaluation_queries(origin, status, created_at);
CREATE INDEX evaluation_runs_query_idx ON evaluation_runs(query_id, started_at DESC);
CREATE INDEX evaluation_results_movie_idx ON evaluation_results(movie_id);
CREATE INDEX evaluation_judgments_run_idx ON evaluation_judgments(run_id);

CREATE FUNCTION record_evaluation_judgment_history() RETURNS trigger AS $$
BEGIN
    INSERT INTO evaluation_judgment_history(judgment_id, action, previous_value, new_value, reviewer)
    VALUES (NEW.id, CASE WHEN TG_OP = 'INSERT' THEN 'CREATED' ELSE 'UPDATED' END,
        CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) ELSE NULL END,
        to_jsonb(NEW), NEW.reviewer);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER evaluation_judgment_history_trigger
AFTER INSERT OR UPDATE ON evaluation_judgments
FOR EACH ROW EXECUTE FUNCTION record_evaluation_judgment_history();
