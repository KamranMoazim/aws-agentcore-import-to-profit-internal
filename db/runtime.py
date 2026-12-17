"""Build the Data API executor a Lambda uses, from its environment."""
from __future__ import annotations

import os

from db.executor import DataApiExecutor


def data_api_from_env() -> DataApiExecutor:
    import boto3
    return DataApiExecutor(boto3.client("rds-data"), os.environ["CLUSTER_ARN"],
                           os.environ["SECRET_ARN"], os.environ["DB_NAME"])


def split_s3_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("s3://"):
        raise ValueError(f"not an s3 uri: {uri!r}")
    bucket, _, key = uri[5:].partition("/")
    return bucket, key
