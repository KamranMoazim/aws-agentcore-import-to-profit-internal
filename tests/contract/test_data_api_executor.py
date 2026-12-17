"""The Data API executor against botocore's Stubber: the exact requests Aurora will receive."""
from datetime import date
from decimal import Decimal

import boto3
import pytest
from botocore.stub import Stubber

from db.executor import DataApiExecutor, DatabaseError, to_parameters

ARN = "arn:aws:rds:us-east-1:111122223333:cluster:truemargin"
SECRET = "arn:aws:secretsmanager:us-east-1:111122223333:secret:tm-abc"


def make(**kw):
    client = boto3.client("rds-data", region_name="us-east-1",
                          aws_access_key_id="x", aws_secret_access_key="x")
    sleeps = []
    ex = DataApiExecutor(client, ARN, SECRET, "truemargin", sleep=sleeps.append, **kw)
    return ex, Stubber(client), sleeps


def test_parameters_carry_type_hints():
    params = to_parameters({"n": 5, "flag": True, "d": date(2026, 9, 1), "p": Decimal("1.50"),
                            "s": "FOB", "none": None, "j": {"a": 1}})
    by = {p["name"]: p for p in params}
    assert by["n"]["value"] == {"longValue": 5}
    assert by["flag"]["value"] == {"booleanValue": True}
    assert by["d"] == {"name": "d", "value": {"stringValue": "2026-09-01"}, "typeHint": "DATE"}
    assert by["p"]["typeHint"] == "DECIMAL"
    assert by["none"]["value"] == {"isNull": True}
    assert by["j"]["typeHint"] == "JSON"
    with pytest.raises(TypeError):
        to_parameters({"f": 1.5})


def test_execute_returns_json_rows():
    ex, stub, _ = make()
    stub.add_response("execute_statement", {"formattedRecords": '[{"id": 7, "po_number": "PO-1042"}]'},
                      {"resourceArn": ARN, "secretArn": SECRET, "database": "truemargin",
                       "sql": "SELECT id, po_number FROM purchasing.purchase_order WHERE po_number = :po",
                       "parameters": [{"name": "po", "value": {"stringValue": "PO-1042"}}],
                       "formatRecordsAs": "JSON"})
    with stub:
        rows = ex.execute("SELECT id, po_number FROM purchasing.purchase_order WHERE po_number = :po",
                          {"po": "PO-1042"})
    assert rows == [{"id": 7, "po_number": "PO-1042"}]


def test_transaction_passes_its_id_and_commits():
    ex, stub, _ = make()
    stub.add_response("begin_transaction", {"transactionId": "tx-1"},
                      {"resourceArn": ARN, "secretArn": SECRET, "database": "truemargin"})
    stub.add_response("execute_statement", {"numberOfRecordsUpdated": 1},
                      {"resourceArn": ARN, "secretArn": SECRET, "database": "truemargin", "sql": "SELECT 1",
                       "parameters": [], "formatRecordsAs": "JSON", "transactionId": "tx-1"})
    stub.add_response("commit_transaction", {"transactionStatus": "Transaction Committed"},
                      {"resourceArn": ARN, "secretArn": SECRET, "transactionId": "tx-1"})
    with stub, ex.transaction() as tx:
        assert tx.execute("SELECT 1") == []
    stub.assert_no_pending_responses()


def test_transaction_rolls_back_on_error():
    ex, stub, _ = make()
    stub.add_response("begin_transaction", {"transactionId": "tx-2"}, None)
    stub.add_response("rollback_transaction", {"transactionStatus": "Rollback Complete"},
                      {"resourceArn": ARN, "secretArn": SECRET, "transactionId": "tx-2"})
    with stub, pytest.raises(RuntimeError):
        with ex.transaction():
            raise RuntimeError("boom")
    stub.assert_no_pending_responses()


def test_waits_while_a_paused_cluster_resumes():
    ex, stub, sleeps = make(resume_wait_s=5)
    for _ in range(2):
        stub.add_client_error("execute_statement", "DatabaseResumingException", "resuming", 400)
    stub.add_response("execute_statement", {"formattedRecords": "[]"}, None)
    with stub:
        assert ex.execute("SELECT 1") == []
    assert sleeps == [5, 5]


def test_database_errors_are_classified():
    ex, stub, _ = make()
    stub.add_client_error("execute_statement", "DatabaseErrorException",
                          'ERROR: duplicate key value violates unique constraint "purchase_order_po_number_key"', 400)
    with stub, pytest.raises(DatabaseError) as e:
        ex.execute("INSERT ...")
    assert e.value.kind == "unique"
