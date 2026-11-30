"""
One-shot: add `role` column to users + create `audit_log` table.

Idempotent. Promotes the existing primary admin (id=1) to role='admin'.
"""
import os
import psycopg2

DB = os.environ['DATABASE_URL']
if DB.startswith('postgres://'):
    DB = DB.replace('postgres://', 'postgresql://', 1)

DDL = """
-- 1. user role
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS role VARCHAR(20) NOT NULL DEFAULT 'viewer';

-- 2. last login (for the user-monitoring panel)
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMP;

-- 3. audit log
CREATE TABLE IF NOT EXISTS audit_log (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action        VARCHAR(64) NOT NULL,
    entity_type   VARCHAR(32),
    entity_id     INTEGER,
    details       JSONB,
    ip_address    VARCHAR(45),
    user_agent    TEXT,
    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_audit_user_id    ON audit_log (user_id);
CREATE INDEX IF NOT EXISTS ix_audit_created_at ON audit_log (created_at DESC);
CREATE INDEX IF NOT EXISTS ix_audit_action     ON audit_log (action);

-- 4. promote primary user to admin if no admin exists yet
UPDATE users SET role = 'admin'
 WHERE id = 1
   AND NOT EXISTS (SELECT 1 FROM users WHERE role = 'admin');
"""

with psycopg2.connect(DB) as conn, conn.cursor() as cur:
    cur.execute(DDL)
    conn.commit()
print('RBAC schema ready (users.role, users.last_login_at, audit_log)')
