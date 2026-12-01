ALTER TABLE evaluation_queries
    ADD COLUMN dataset_version TEXT;

ALTER TABLE evaluation_runs
    ADD COLUMN dataset_version TEXT,
    ADD COLUMN technical_trace JSONB;

CREATE INDEX evaluation_runs_dataset_version_idx
    ON evaluation_runs(dataset_version, started_at DESC)
    WHERE dataset_version IS NOT NULL;

CREATE FUNCTION protect_terminal_evaluation_run() RETURNS trigger AS $$
BEGIN
    IF OLD.status <> 'RUNNING' THEN
        RAISE EXCEPTION 'terminal evaluation runs are immutable';
    END IF;
    IF NEW.status NOT IN ('RUNNING', 'COMPLETED', 'FAILED') THEN
        RAISE EXCEPTION 'invalid evaluation run state transition';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER evaluation_runs_terminal_immutable
BEFORE UPDATE ON evaluation_runs
FOR EACH ROW EXECUTE FUNCTION protect_terminal_evaluation_run();
