"""Apply db/migrations/V###__name.sql in order, once each, each in its own transaction.

The same runner applies migrations to Aurora (through the Data API, from a CloudFormation
custom resource) and to the local Postgres the tests use. The Data API runs one statement
per call, so files are split into statements here; the splitter understands quotes,
comments and $$-quoted function bodies.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from db.executor import Executor

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_FILE = re.compile(r"^V(\d{3})__([a-z0-9_]+)\.sql$")


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()


class MigrationError(Exception):
    pass


def load(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    found = []
    for p in sorted(directory.glob("*.sql")):
        m = _FILE.match(p.name)
        if not m:
            raise MigrationError(f"{p.name} does not match V###__name.sql")
        found.append(Migration(int(m.group(1)), m.group(2), p.read_text()))
    versions = [m.version for m in found]
    if versions != list(range(1, len(found) + 1)):
        raise MigrationError(f"migration versions must be 1..n with no gaps, got {versions}")
    return found


def checksum_all(directory: Path = MIGRATIONS_DIR) -> str:
    """One hash for the whole set; the custom resource reruns when it changes."""
    h = hashlib.sha256()
    for m in load(directory):
        h.update(f"{m.version}:{m.checksum}\n".encode())
    return h.hexdigest()


def split_statements(sql: str) -> list[str]:
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            buf.append("\n")
            continue
        if ch == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            if j < 0:
                raise MigrationError("unclosed block comment")
            i = j + 2
            continue
        if ch in ("'", '"'):
            j = i + 1
            while True:
                j = sql.find(ch, j)
                if j < 0:
                    raise MigrationError("unclosed quote")
                if sql.startswith(ch * 2, j):
                    j += 2
                    continue
                break
            buf.append(sql[i:j + 1])
            i = j + 1
            continue
        if ch == "$":
            m = re.match(r"\$[A-Za-z_]*\$", sql[i:])
            if m:
                tag = m.group(0)
                j = sql.find(tag, i + len(tag))
                if j < 0:
                    raise MigrationError(f"unclosed {tag} block")
                buf.append(sql[i:j + len(tag)])
                i = j + len(tag)
                continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


BOOKKEEPING = """
CREATE TABLE IF NOT EXISTS public.schema_migration (
    version     integer PRIMARY KEY,
    name        text NOT NULL,
    checksum    text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
)"""


def apply(db: Executor, directory: Path = MIGRATIONS_DIR) -> list[int]:
    """Apply pending migrations. Refuses to run if an applied file was edited afterwards."""
    db.execute(BOOKKEEPING)
    applied = {r["version"]: r["checksum"] for r in db.execute(
        "SELECT version, checksum FROM public.schema_migration ORDER BY version")}
    done: list[int] = []
    for m in load(directory):
        if m.version in applied:
            if applied[m.version] != m.checksum:
                raise MigrationError(f"V{m.version:03d}__{m.name}.sql changed after it was applied; "
                                     f"add a new migration instead")
            continue
        with db.transaction() as tx:
            for stmt in split_statements(m.sql):
                tx.execute(stmt)
            tx.execute("INSERT INTO public.schema_migration (version, name, checksum) VALUES (:v, :n, :c)",
                       {"v": m.version, "n": m.name, "c": m.checksum})
        done.append(m.version)
    return done
