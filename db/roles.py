"""Database roles that are not the master user.

truemargin_reader is created by V025 without a login. At deploy the migration custom resource
reads the reader secret and gives the role that password, so the reviewer agent's tools connect
as a user that can only SELECT. ALTER ROLE takes no bind parameters, so the password is checked
to be plain letters and digits (the secret is generated that way) before it is put in the SQL.
"""
from __future__ import annotations

import json
import re

from db.executor import Executor

READER = "truemargin_reader"
_SAFE = re.compile(r"^[A-Za-z0-9]{20,128}$")


class UnsafePassword(ValueError):
    pass


def reader_password(secret_string: str) -> str:
    data = json.loads(secret_string)
    if data.get("username") != READER:
        raise UnsafePassword(f"secret is for {data.get('username')!r}, not {READER}")
    pw = data.get("password") or ""
    if not _SAFE.match(pw):
        raise UnsafePassword("reader password must be 20-128 letters and digits")
    return pw


def enable_reader_login(db: Executor, password: str) -> None:
    if not _SAFE.match(password):
        raise UnsafePassword("reader password must be 20-128 letters and digits")
    db.execute(f"ALTER ROLE {READER} WITH LOGIN PASSWORD '{password}'")
