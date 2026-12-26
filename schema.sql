-- Postgres schema for the Ulhasnagar traffic collector.
-- Run once: psql "$DATABASE_URL" -f schema.sql   (Supabase: SQL editor > paste)

CREATE TABLE IF NOT EXISTS segments (
    segment_id   TEXT PRIMARY KEY,
    osm_way_id   TEXT,
    name         TEXT,
    highway      TEXT,
    lanes        TEXT,
    length_m     NUMERIC,
    lat          DOUBLE PRECISION NOT NULL,
    lon          DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS traffic_readings (
    segment_id              TEXT NOT NULL,
    name                    TEXT,
    osm_way_id              TEXT,
    observed_at_utc         TIMESTAMPTZ NOT NULL,
    observed_at_ist         TIMESTAMPTZ,
    current_speed_kmh       NUMERIC,
    free_flow_speed_kmh     NUMERIC,
    current_travel_time_s   NUMERIC,
    free_flow_travel_time_s NUMERIC,
    confidence              NUMERIC,
    road_closed             SMALLINT,
    frc                     TEXT,
    congestion_index        NUMERIC,
    http_status             SMALLINT,
    error                   TEXT,
    PRIMARY KEY (segment_id, observed_at_utc)
);

CREATE INDEX IF NOT EXISTS traffic_readings_time_idx
    ON traffic_readings (observed_at_utc DESC);

CREATE INDEX IF NOT EXISTS traffic_readings_segment_time_idx
    ON traffic_readings (segment_id, observed_at_utc DESC);

-- Convenience view: the modelling table, one row per segment per reading.
CREATE OR REPLACE VIEW v_readings_clean AS
SELECT segment_id, name, observed_at_utc,
       observed_at_utc AT TIME ZONE 'Asia/Kolkata' AS observed_at_ist_local,
       current_speed_kmh, free_flow_speed_kmh, congestion_index, confidence, road_closed
FROM traffic_readings
WHERE error IS NULL AND congestion_index IS NOT NULL;
