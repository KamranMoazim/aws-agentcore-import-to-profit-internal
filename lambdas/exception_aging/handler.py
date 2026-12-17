"""Hourly, in business hours: raise exceptions from new checks, then publish how old the queue is.

Runs on a schedule that only fires Monday to Friday during New York office hours (the CDK cron is
in UTC and covers both offsets). Every run touches the database, and the database is Aurora
Serverless v2 at 0 ACU when idle: a 15-minute schedule around the clock would keep it awake all
month. Business hours are when the numbers can change anyway.

Metrics, namespace TrueMargin/Exceptions:
    Open, Breached, OldestBusinessHours             for the whole queue
    Open, Breached by Owner                          one series per role
"""
from __future__ import annotations

import os

from db import exceptions_repo
from db.runtime import data_api_from_env

NAMESPACE = "TrueMargin/Exceptions"
_db = None
_cw = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def cloudwatch():
    global _cw
    if _cw is None:
        import boto3
        _cw = boto3.client("cloudwatch")
    return _cw


def metrics(summary: dict) -> list[dict]:
    data = [
        {"MetricName": "Open", "Value": summary["open"], "Unit": "Count"},
        {"MetricName": "Breached", "Value": summary["breached"], "Unit": "Count"},
        {"MetricName": "OldestBusinessHours", "Value": round(summary["oldestSeconds"] / 3600, 1), "Unit": "None"},
    ]
    for owner, o in sorted(summary["byOwner"].items()):
        dims = [{"Name": "Owner", "Value": owner}]
        data.append({"MetricName": "Open", "Dimensions": dims, "Value": o["open"], "Unit": "Count"})
        data.append({"MetricName": "Breached", "Dimensions": dims, "Value": o["breached"], "Unit": "Count"})
    return data


def handler(event=None, _context=None):
    db = database()
    synced = exceptions_repo.sync_from_checks(db)
    summary = exceptions_repo.aging_summary(db)
    cloudwatch().put_metric_data(Namespace=os.environ.get("METRIC_NAMESPACE", NAMESPACE), MetricData=metrics(summary))
    return {"raised": len(synced["created"]), "cleared": len(synced["cleared"]), **summary}
