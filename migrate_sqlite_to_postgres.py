"""
One-shot migration: copy all rows from a local SQLite database into a target
PostgreSQL database (typically the Railway-provisioned one).

Usage:
    export SOURCE_SQLITE="sqlite:///rockart.db"     # local SQLite (default)
    export TARGET_DATABASE_URL="postgresql://..."    # Railway Postgres URL
    python migrate_sqlite_to_postgres.py

What it does:
    1. Creates the schema on the target via SQLAlchemy create_all()
    2. Aborts if the target already has rockart records (safety guard)
    3. Copies users, rockart, images, type_descriptions in dependency order
    4. Resets the Postgres sequences so future inserts don't collide

The script is idempotent in the sense that re-running it on a populated
target is a no-op (it refuses to proceed).
"""
import os
import sys
from sqlalchemy import Boolean, create_engine, MetaData, Table, inspect, select, text
from sqlalchemy.orm import sessionmaker


SOURCE_URL = os.environ.get('SOURCE_SQLITE', 'sqlite:///rockart.db')
TARGET_URL = os.environ.get('TARGET_DATABASE_URL')

if not TARGET_URL:
    print("ERROR: TARGET_DATABASE_URL is not set.")
    print("  Get it with: railway variables --kv | grep DATABASE_URL")
    sys.exit(1)

# Render-style URL fix (postgres:// → postgresql://)
if TARGET_URL.startswith('postgres://'):
    TARGET_URL = TARGET_URL.replace('postgres://', 'postgresql://', 1)

print(f"Source: {SOURCE_URL}")
print(f"Target: {TARGET_URL.split('@')[-1]}\n")  # hide credentials in log

# --- Create schema on target via the app's models -----------------------------
# Import the Flask app context so SQLAlchemy uses the same metadata.
os.environ['DATABASE_URL'] = TARGET_URL
from app import app, db  # noqa: E402

with app.app_context():
    db.create_all()
    print("✓ Schema created on target")

# --- Check target is empty ----------------------------------------------------
target_engine = create_engine(TARGET_URL)
with target_engine.connect() as conn:
    existing = conn.execute(text("SELECT COUNT(*) FROM rockart")).scalar()
    if existing > 0:
        print(f"\n✗ Target already has {existing} rockart rows — aborting.")
        print("  Drop the target tables manually if you want to re-migrate.")
        sys.exit(1)

# --- Copy each table ----------------------------------------------------------
source_engine = create_engine(SOURCE_URL)
src_meta = MetaData()
src_meta.reflect(bind=source_engine)

# Order matters: users + type_descriptions first, then rockart, then images (FK)
TABLES = ['users', 'type_descriptions', 'rockart', 'images']

# Inspect target to discover columns that need bool/int coercion
# (SQLite stores BOOL as 0/1; Postgres rejects ints in BOOLEAN columns.)
target_meta = MetaData()
target_meta.reflect(bind=target_engine)

with source_engine.connect() as src_conn, target_engine.begin() as tgt_conn:
    for table_name in TABLES:
        if table_name not in src_meta.tables:
            print(f"  - {table_name}: missing in source, skipping")
            continue
        src_table = src_meta.tables[table_name]
        tgt_table = target_meta.tables.get(table_name)
        bool_cols = {c.name for c in tgt_table.columns
                     if isinstance(c.type, Boolean)} if tgt_table is not None else set()

        rows = [dict(r._mapping) for r in src_conn.execute(select(src_table))]
        if not rows:
            print(f"  - {table_name}: 0 rows")
            continue
        if bool_cols:
            for row in rows:
                for col in bool_cols:
                    if col in row and row[col] is not None and not isinstance(row[col], bool):
                        row[col] = bool(row[col])
        tgt_conn.execute(tgt_table.insert(), rows)
        print(f"  ✓ {table_name}: {len(rows)} rows copied")

# --- Reset Postgres sequences -------------------------------------------------
# After explicit INSERTs with id values, sequences need to be advanced past
# the max id, otherwise the next nextval() collides.
with target_engine.begin() as conn:
    for table_name in TABLES:
        try:
            conn.execute(text(f"""
                SELECT setval(
                    pg_get_serial_sequence('{table_name}', 'id'),
                    COALESCE((SELECT MAX(id) FROM {table_name}), 1),
                    true
                )
            """))
        except Exception as e:
            print(f"  ! sequence reset for {table_name}: {e}")
    print("✓ Sequences reset")

print("\nMigration complete.")
