"""Custom resource: let the tm_payments role log in, with the password from its own secret.

The migration creates tm_payments without a password. This function (master credentials,
run once per deploy) gives it LOGIN and the generated password, so the payment Lambdas can
use the Data API as tm_payments and no other function holds credentials that write the
payment tables. The password is alphanumeric by construction (the secret excludes punctuation)
and checked again here, because ALTER ROLE takes no bind parameters.
"""
from __future__ import annotations

import json
import os
import re

from db.executor import DataApiExecutor

ROLE = "tm_payments"
_SAFE = re.compile(r"^[A-Za-z0-9]{24,128}$")


def alter_role_sql(password: str) -> str:
    if not _SAFE.match(password):
        raise ValueError("payments database password must be 24-128 letters and digits")
    return f"ALTER ROLE {ROLE} WITH LOGIN PASSWORD '{password}'"


def handler(event, _context=None, *, db=None, secrets=None):
    if event.get("RequestType") == "Delete":
        return {"PhysicalResourceId": event.get("PhysicalResourceId", ROLE)}
    if secrets is None:
        import boto3
        secrets = boto3.client("secretsmanager")
    secret = json.loads(secrets.get_secret_value(SecretId=os.environ["PAYMENTS_SECRET_ARN"])["SecretString"])
    if secret.get("username") != ROLE:
        raise ValueError(f"the payments secret is for {secret.get('username')!r}, not {ROLE}")
    if db is None:
        import boto3
        db = DataApiExecutor(boto3.client("rds-data"), os.environ["CLUSTER_ARN"], os.environ["SECRET_ARN"],
                             os.environ["DB_NAME"])
    db.execute(alter_role_sql(secret["password"]))
    return {"PhysicalResourceId": ROLE, "Data": {"Role": ROLE}}
