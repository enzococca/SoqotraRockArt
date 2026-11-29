"""Apply idempotent SQL migrations at boot (PostgreSQL only)."""
import os
import sys
from pathlib import Path

import psycopg2

url = os.environ.get('DATABASE_URL', '')
if not url.startswith(('postgres://', 'postgresql')):
    print('run_migrations: not PostgreSQL, skipping')
    sys.exit(0)

dsn = 'postgresql://' + url.split('://', 1)[1]
conn = psycopg2.connect(dsn)
try:
    with conn, conn.cursor() as cur:
        # Skip when the schema has not been created yet (create_all handles that)
        cur.execute("SELECT to_regclass('public.users')")
        if cur.fetchone()[0] is None:
            print('run_migrations: users table missing, skipping')
            sys.exit(0)
        cur.execute((Path(__file__).parent / 'migrate_user_roles.sql').read_text())
    print('run_migrations: migrate_user_roles.sql applied')
finally:
    conn.close()
