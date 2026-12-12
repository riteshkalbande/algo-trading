-- 0001: extensions, roles, reference data.
-- Money/quantity columns are NUMERIC, never floating point. All timestamps are TIMESTAMPTZ (UTC).

CREATE EXTENSION IF NOT EXISTS timescaledb;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_writer') THEN
    CREATE ROLE app_writer NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_reader') THEN
    CREATE ROLE app_reader NOLOGIN;
  END IF;
END
$$;

CREATE TABLE instruments (
  instrument_id   BIGSERIAL PRIMARY KEY,
  symbol          TEXT NOT NULL,
  venue           TEXT NOT NULL,
  asset_class     TEXT NOT NULL CHECK (asset_class IN ('equity','etf','future','option','crypto_spot','crypto_perp')),
  currency        TEXT NOT NULL,
  multiplier      NUMERIC NOT NULL DEFAULT 1,
  tick_size       NUMERIC NOT NULL,
  lot_size        NUMERIC NOT NULL,
  sector          TEXT,
  expiry          DATE,
  strike          NUMERIC,
  option_right    CHAR(1) CHECK (option_right IN ('C','P')),
  underlying_id   BIGINT REFERENCES instruments,
  valid_from      TIMESTAMPTZ NOT NULL,
  valid_to        TIMESTAMPTZ,
  UNIQUE (symbol, venue, valid_from)
);

GRANT SELECT ON instruments TO app_reader;
GRANT SELECT, INSERT ON instruments TO app_writer;
GRANT USAGE ON SEQUENCE instruments_instrument_id_seq TO app_writer;
