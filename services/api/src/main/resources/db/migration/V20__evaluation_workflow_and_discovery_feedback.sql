ALTER TABLE evaluation_queries
    ADD COLUMN promoted_by TEXT,
    ADD COLUMN promotion_reason TEXT,
    ADD COLUMN promoted_at TIMESTAMPTZ;

ALTER TABLE evaluation_queries
    ADD CONSTRAINT evaluation_query_promotion_audit_check CHECK (
        (origin = 'LIVE' AND promoted_by IS NULL AND promotion_reason IS NULL AND promoted_at IS NULL)
        OR
        (origin = 'BENCHMARK' AND promoted_by IS NOT NULL AND length(btrim(promoted_by)) BETWEEN 2 AND 120
            AND promotion_reason IS NOT NULL AND length(btrim(promotion_reason)) BETWEEN 5 AND 1000
            AND promoted_at IS NOT NULL)
        OR
        (origin = 'BENCHMARK' AND promoted_by IS NULL AND promotion_reason IS NULL AND promoted_at IS NULL)
    );

CREATE TABLE evaluation_constraint_judgments (
    run_id UUID PRIMARY KEY REFERENCES evaluation_runs(id) ON DELETE CASCADE,
    category TEXT NOT NULL CHECK (category IN ('ACCURATE', 'PARTIALLY_ACCURATE', 'INCORRECT', 'NOT_APPLICABLE')),
    score SMALLINT CHECK (score BETWEEN 0 AND 4),
    reviewer TEXT NOT NULL CHECK (length(btrim(reviewer)) BETWEEN 2 AND 120),
    reason TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 1000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((category = 'NOT_APPLICABLE' AND score IS NULL)
        OR (category = 'ACCURATE' AND score = 4)
        OR (category = 'PARTIALLY_ACCURATE' AND score = 2)
        OR (category = 'INCORRECT' AND score = 0))
);

CREATE TABLE evaluation_constraint_judgment_history (
    id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES evaluation_constraint_judgments(run_id) ON DELETE CASCADE,
    action TEXT NOT NULL CHECK (action IN ('CREATED', 'UPDATED')),
    previous_value JSONB,
    new_value JSONB NOT NULL,
    reviewer TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE FUNCTION record_evaluation_constraint_judgment_history() RETURNS trigger AS $$
BEGIN
    INSERT INTO evaluation_constraint_judgment_history(run_id, action, previous_value, new_value, reviewer)
    VALUES (NEW.run_id, CASE WHEN TG_OP = 'INSERT' THEN 'CREATED' ELSE 'UPDATED' END,
        CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) ELSE NULL END,
        to_jsonb(NEW), NEW.reviewer);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER evaluation_constraint_judgment_history_trigger
AFTER INSERT OR UPDATE ON evaluation_constraint_judgments
FOR EACH ROW EXECUTE FUNCTION record_evaluation_constraint_judgment_history();

CREATE TABLE evaluation_experiment_promotions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    experiment_id UUID NOT NULL REFERENCES evaluation_experiments(id),
    baseline_experiment_id UUID NOT NULL REFERENCES evaluation_experiments(id),
    reviewer TEXT NOT NULL CHECK (length(btrim(reviewer)) BETWEEN 2 AND 120),
    reason TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 5 AND 1000),
    shared_judged_query_count INTEGER NOT NULL CHECK (shared_judged_query_count >= 10),
    comparison_snapshot JSONB NOT NULL,
    promoted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (experiment_id <> baseline_experiment_id)
);

CREATE TABLE evaluation_query_promotion_history (
    id BIGSERIAL PRIMARY KEY,
    query_id UUID NOT NULL REFERENCES evaluation_queries(id),
    previous_value JSONB NOT NULL,
    new_value JSONB NOT NULL,
    reviewer TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE FUNCTION record_evaluation_query_promotion() RETURNS trigger AS $$
BEGIN
    IF OLD.origin = 'LIVE' AND NEW.origin = 'BENCHMARK' THEN
        INSERT INTO evaluation_query_promotion_history(query_id, previous_value, new_value, reviewer, reason)
        VALUES (NEW.id, to_jsonb(OLD), to_jsonb(NEW), NEW.promoted_by, NEW.promotion_reason);
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER evaluation_query_promotion_history_trigger
AFTER UPDATE OF origin ON evaluation_queries
FOR EACH ROW EXECUTE FUNCTION record_evaluation_query_promotion();

CREATE TABLE anonymous_movie_feedback (
    profile_id UUID NOT NULL,
    movie_id UUID NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    feedback_type TEXT NOT NULL CHECK (feedback_type IN ('LIKE', 'DISLIKE', 'SAVE', 'DISMISS')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (profile_id, movie_id)
);

CREATE INDEX anonymous_movie_feedback_profile_idx ON anonymous_movie_feedback(profile_id, updated_at DESC);
CREATE INDEX anonymous_movie_feedback_movie_idx ON anonymous_movie_feedback(movie_id, feedback_type);
