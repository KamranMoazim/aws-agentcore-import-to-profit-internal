import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FIXTURES = ROOT / "tests" / "fixtures"
DSN = os.environ.get("TRUEMARGIN_PG_DSN", "postgresql://postgres:postgres@localhost:5432/truemargin_test")


def load_json(rel: str) -> dict:
    return json.loads((FIXTURES / rel).read_text())


@pytest.fixture(scope="session")
def pg_conn():
    psycopg = pytest.importorskip("psycopg")
    try:
        conn = psycopg.connect(DSN, autocommit=True)
    except psycopg.OperationalError as e:
        pytest.skip(f"no local Postgres at {DSN}: {e}")
    yield conn
    conn.close()


def reset_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT nspname FROM pg_namespace
            WHERE nspname NOT IN ('public','information_schema') AND nspname NOT LIKE 'pg\\_%'""")
        for (name,) in cur.fetchall():
            cur.execute(f'DROP SCHEMA "{name}" CASCADE')
        cur.execute("DROP TABLE IF EXISTS public.schema_migration")


@pytest.fixture()
def db(pg_conn):
    """A freshly migrated database, seeded with the running example's master data."""
    from db import migrate, purchasing_repo
    from db.executor import PsycopgExecutor
    reset_schema(pg_conn)
    ex = PsycopgExecutor(pg_conn)
    migrate.apply(ex)
    purchasing_repo.upsert_master(ex, load_json("example/master.json"))
    return ex
