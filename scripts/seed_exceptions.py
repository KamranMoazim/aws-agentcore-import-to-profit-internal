#!/usr/bin/env python3
"""Fill the exception inbox for the running example: real exceptions from the stored checks, plus a
stand-in for every type a later day will raise (tests/fixtures/example/exceptions_planned.json).

Against the deployed stack (Data API, from the stack outputs):
    CLUSTER_ARN=... SECRET_ARN=... DB_NAME=truemargin python3 scripts/seed_exceptions.py
Against a local Postgres:
    TRUEMARGIN_PG_DSN=postgresql://postgres:postgres@localhost:5432/truemargin python3 scripts/seed_exceptions.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from db import exceptions_repo  # noqa: E402


def executor():
    if os.environ.get("CLUSTER_ARN"):
        from db.runtime import data_api_from_env
        return data_api_from_env()
    import psycopg
    from db.executor import PsycopgExecutor
    return PsycopgExecutor(psycopg.connect(os.environ["TRUEMARGIN_PG_DSN"], autocommit=True))


def main() -> None:
    db = executor()
    synced = exceptions_repo.sync_from_checks(db)
    planned = json.loads((ROOT / "tests/fixtures/example/exceptions_planned.json").read_text())["exceptions"]
    seeded = exceptions_repo.seed(db, planned)
    print(f"from checks: {len(synced['created'])} new, {len(synced['existing'])} already raised")
    print(f"stand-ins for later days: {len(seeded)}")
    for v in exceptions_repo.list_inbox(db)[:10]:
        print(f"  {v['owner']:<10} {v['age']:>6}  {v['title']}")


if __name__ == "__main__":
    main()
