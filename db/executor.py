"""One way to run SQL, two backends.

In AWS the Lambdas sit outside the VPC and talk to Aurora through the RDS Data API (HTTPS,
IAM, no connection pool, no NAT). Locally the tests use psycopg against Postgres 16.
Both take the same SQL with :name parameters and return rows as dicts, so a repository
cannot tell which one it is running on.
"""
from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterator, Protocol

Row = dict[str, Any]


class Executor(Protocol):
    def execute(self, sql: str, params: dict[str, Any] | None = None) -> list[Row]: ...
    def transaction(self) -> Any: ...


class DatabaseError(Exception):
    """A constraint or check failed in the database. `kind` is 'unique', 'check' or 'other'."""

    def __init__(self, message: str, kind: str = "other"):
        super().__init__(message)
        self.kind = kind


# ---- Data API --------------------------------------------------------------------------

def _to_field(value: Any) -> tuple[dict, str | None]:
    """Python value -> Data API field and optional typeHint."""
    if value is None:
        return {"isNull": True}, None
    if isinstance(value, bool):
        return {"booleanValue": value}, None
    if isinstance(value, int):
        return {"longValue": value}, None
    if isinstance(value, Decimal):
        return {"stringValue": str(value)}, "DECIMAL"
    if isinstance(value, float):
        raise TypeError("floats are not sent to the database; use int minor units or Decimal")
    if isinstance(value, datetime):
        return {"stringValue": value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]}, "TIMESTAMP"
    if isinstance(value, date):
        return {"stringValue": value.isoformat()}, "DATE"
    if isinstance(value, (dict, list)):
        return {"stringValue": json.dumps(value)}, "JSON"
    return {"stringValue": str(value)}, None


def to_parameters(params: dict[str, Any] | None) -> list[dict]:
    out = []
    for name, value in (params or {}).items():
        field, hint = _to_field(value)
        p = {"name": name, "value": field}
        if hint:
            p["typeHint"] = hint
        out.append(p)
    return out


class DataApiExecutor:
    """RDS Data API. Retries while a paused Aurora Serverless v2 cluster wakes up."""

    RESUME_ERRORS = {"DatabaseResumingException", "DatabaseNotFoundException"}

    def __init__(self, client, cluster_arn: str, secret_arn: str, database: str,
                 *, resume_wait_s: float = 5.0, resume_tries: int = 12, sleep=time.sleep):
        self.client = client
        self.cluster_arn = cluster_arn
        self.secret_arn = secret_arn
        self.database = database
        self.resume_wait_s = resume_wait_s
        self.resume_tries = resume_tries
        self._sleep = sleep
        self._tx: str | None = None

    def _base(self) -> dict:
        return {"resourceArn": self.cluster_arn, "secretArn": self.secret_arn, "database": self.database}

    def _call(self, fn, **kwargs):
        for attempt in range(self.resume_tries):
            try:
                return fn(**kwargs)
            except self.client.exceptions.ClientError as e:  # botocore ClientError
                code = e.response.get("Error", {}).get("Code", "")
                if code in self.RESUME_ERRORS and attempt + 1 < self.resume_tries:
                    self._sleep(self.resume_wait_s)
                    continue
                if code == "DatabaseErrorException" or code == "BadRequestException":
                    msg = e.response.get("Error", {}).get("Message", str(e))
                    raise DatabaseError(msg, _kind_from_message(msg)) from e
                raise
        raise RuntimeError("unreachable")

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> list[Row]:
        kwargs = {**self._base(), "sql": sql, "parameters": to_parameters(params),
                  "formatRecordsAs": "JSON"}
        if self._tx:
            kwargs["transactionId"] = self._tx
        resp = self._call(self.client.execute_statement, **kwargs)
        return json.loads(resp.get("formattedRecords") or "[]")

    @contextmanager
    def transaction(self) -> Iterator["DataApiExecutor"]:
        if self._tx:
            yield self
            return
        resp = self._call(self.client.begin_transaction, **self._base())
        self._tx = resp["transactionId"]
        try:
            yield self
        except BaseException:
            tx, self._tx = self._tx, None
            self.client.rollback_transaction(resourceArn=self.cluster_arn, secretArn=self.secret_arn, transactionId=tx)
            raise
        tx, self._tx = self._tx, None
        self._call(self.client.commit_transaction, resourceArn=self.cluster_arn,
                   secretArn=self.secret_arn, transactionId=tx)


def _kind_from_message(msg: str) -> str:
    m = msg.lower()
    if "duplicate key" in m or "unique constraint" in m:
        return "unique"
    if "check constraint" in m or "violates check" in m or "check_violation" in m or "add up to" in m \
            or "payment terms are" in m or "has no lines" in m:
        return "check"
    return "other"


# ---- psycopg (tests, local) -------------------------------------------------------------

_NAMED = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")


def to_pyformat(sql: str) -> str:
    """':name' -> '%(name)s', leaving '::casts' alone and escaping literal percent signs."""
    return _NAMED.sub(r"%(\1)s", sql.replace("%", "%%"))


class PsycopgExecutor:
    def __init__(self, conn):
        self.conn = conn
        self._depth = 0

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> list[Row]:
        import psycopg
        from psycopg.rows import dict_row
        p = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in (params or {}).items()}
        try:
            with self.conn.cursor(row_factory=dict_row) as cur:
                cur.execute(to_pyformat(sql), p)
                rows = cur.fetchall() if cur.description else []
        except psycopg.errors.UniqueViolation as e:
            raise DatabaseError(str(e), "unique") from e
        except (psycopg.errors.CheckViolation, psycopg.errors.RaiseException) as e:
            raise DatabaseError(str(e), "check") from e
        if self._depth == 0 and not self.conn.autocommit:
            self.conn.commit()
        return [_jsonable(r) for r in rows]

    @contextmanager
    def transaction(self):
        import psycopg
        self._depth += 1
        try:
            with self.conn.transaction():
                yield self
        except (psycopg.errors.CheckViolation, psycopg.errors.RaiseException) as e:
            raise DatabaseError(str(e), "check") from e
        except psycopg.errors.UniqueViolation as e:
            raise DatabaseError(str(e), "unique") from e
        finally:
            self._depth -= 1


def _jsonable(row: Row) -> Row:
    """Make psycopg rows look like Data API JSON rows (dates as strings, Decimals as str)."""
    out = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            v = v.isoformat(sep=" ")
        elif isinstance(v, date):
            v = v.isoformat()
        elif isinstance(v, Decimal):
            v = str(v)
        out[k] = v
    return out
