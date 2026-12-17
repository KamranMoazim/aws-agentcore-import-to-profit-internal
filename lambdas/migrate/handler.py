"""CloudFormation custom resource: apply db/migrations to Aurora through the Data API.

Runs on Create and Update (the stack passes the migrations' checksum, so changing a file
triggers an Update). Delete does nothing: dropping the schema is never automatic.
"""
from __future__ import annotations

import os

from db import migrate
from db.executor import DataApiExecutor


def handler(event, _context=None):
    kind = event["RequestType"]
    physical_id = event.get("PhysicalResourceId") or "truemargin-schema"
    if kind == "Delete":
        return {"PhysicalResourceId": physical_id}
    import boto3
    db = DataApiExecutor(boto3.client("rds-data"), os.environ["CLUSTER_ARN"],
                         os.environ["SECRET_ARN"], os.environ["DB_NAME"],
                         resume_wait_s=10, resume_tries=30)
    applied = migrate.apply(db)
    return {"PhysicalResourceId": physical_id,
            "Data": {"Applied": ",".join(map(str, applied)) or "none",
                     "Checksum": event["ResourceProperties"].get("Checksum", "")}}
