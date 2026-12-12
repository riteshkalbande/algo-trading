-- 0002: data snapshots, bars (hypertable), corporate actions.

CREATE TABLE data_snapshots (
  snapshot_id   BIGSERIAL PRIMARY KEY,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  content_hash  TEXT NOT NULL UNIQUE,          -- sha256 of the canonical bar + action content
  description   TEXT
);

CREATE TABLE bars (
  instrument_id BIGINT NOT NULL REFERENCES instruments,
  timeframe     TEXT   NOT NULL CHECK (timeframe IN ('1m','1h','1d')),
  ts            TIMESTAMPTZ NOT NULL,          -- bar CLOSE time
  session       DATE   NOT NULL,               -- exchange-local session date
  open NUMERIC NOT NULL, high NUMERIC NOT NULL, low NUMERIC NOT NULL, close NUMERIC NOT NULL,
  volume NUMERIC NOT NULL, vwap NUMERIC,
  source        TEXT NOT NULL,
  snapshot_id   BIGINT NOT NULL REFERENCES data_snapshots,
  PRIMARY KEY (instrument_id, timeframe, ts, source, snapshot_id),
  CHECK (high >= low AND high >= open AND high >= close AND low <= open AND low <= close)
);
SELECT create_hypertable('bars', 'ts', chunk_time_interval => INTERVAL '365 days');
ALTER TABLE bars SET (timescaledb.compress, timescaledb.compress_segmentby = 'instrument_id, timeframe');
SELECT add_compression_policy('bars', INTERVAL '30 days');

CREATE TABLE corporate_actions (
  instrument_id BIGINT NOT NULL REFERENCES instruments,
  ex_date       DATE NOT NULL,
  action        TEXT NOT NULL CHECK (action IN ('dividend','split')),
  ratio         NUMERIC,                       -- split: new shares per old share
  cash          NUMERIC,                       -- dividend per share
  snapshot_id   BIGINT NOT NULL REFERENCES data_snapshots,
  PRIMARY KEY (instrument_id, ex_date, action, snapshot_id)
);

GRANT SELECT ON data_snapshots, bars, corporate_actions TO app_reader;
GRANT SELECT, INSERT ON data_snapshots, bars, corporate_actions TO app_writer;
GRANT USAGE ON SEQUENCE data_snapshots_snapshot_id_seq TO app_writer;
