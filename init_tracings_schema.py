"""
One-shot: create the `tracings` table + GIN indexes on Postgres.

Idempotent: safe to re-run (uses IF NOT EXISTS).

Usage:
    DATABASE_URL=postgresql://… python init_tracings_schema.py
"""
import os
import psycopg2

DB_URL = os.environ['DATABASE_URL']
if DB_URL.startswith('postgres://'):
    DB_URL = DB_URL.replace('postgres://', 'postgresql://', 1)

DDL = """
CREATE TABLE IF NOT EXISTS tracings (
    id              SERIAL PRIMARY KEY,
    image_id        INTEGER REFERENCES images(id) ON DELETE CASCADE,
    record_id       INTEGER NOT NULL REFERENCES rockart(id) ON DELETE CASCADE,
    composite_path  VARCHAR(255) NOT NULL,
    overlay_path    VARCHAR(255),
    thumbnail_path  VARCHAR(255) NOT NULL,
    fabric_json     JSONB,
    global_tags     TEXT[]  DEFAULT ARRAY[]::TEXT[],
    region_tags     TEXT[]  DEFAULT ARRAY[]::TEXT[],
    regions         JSONB   DEFAULT '[]'::jsonb,
    scale_pixels_per_cm REAL,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    created_by      INTEGER REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS ix_tracings_record_id   ON tracings (record_id);
CREATE INDEX IF NOT EXISTS ix_tracings_global_tags ON tracings USING GIN (global_tags);
CREATE INDEX IF NOT EXISTS ix_tracings_region_tags ON tracings USING GIN (region_tags);
"""

with psycopg2.connect(DB_URL) as conn, conn.cursor() as cur:
    cur.execute(DDL)
    conn.commit()
print('tracings schema ready')
