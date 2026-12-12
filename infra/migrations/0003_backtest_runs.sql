-- 0003: backtest run registry (append-only).

CREATE TABLE backtest_runs (
  run_id             UUID PRIMARY KEY,         -- derived from the manifest hash
  code_hash          TEXT NOT NULL,
  git_sha            TEXT,
  config_hash        TEXT NOT NULL,
  data_snapshot_hash TEXT NOT NULL,
  snapshot_id        BIGINT REFERENCES data_snapshots,
  seed               BIGINT NOT NULL,
  cost_model_version TEXT NOT NULL,
  engine_version     TEXT NOT NULL,
  trials_count       INT NOT NULL DEFAULT 1,
  config             JSONB NOT NULL,
  metrics            JSONB NOT NULL,
  results_hash       TEXT NOT NULL,            -- sha256 of the result files: the golden-test fingerprint
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Immutability: research history is evidence for the deflated-Sharpe trial count, so it is never rewritten.
CREATE FUNCTION forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'table % is append-only', TG_TABLE_NAME;
END
$$;

CREATE TRIGGER backtest_runs_append_only
  BEFORE UPDATE OR DELETE ON backtest_runs
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

GRANT SELECT ON backtest_runs TO app_reader;
GRANT SELECT, INSERT ON backtest_runs TO app_writer;
REVOKE UPDATE, DELETE ON backtest_runs FROM app_writer;
