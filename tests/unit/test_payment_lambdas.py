"""The small Lambdas on the payment path, without AWS."""
import json

import pytest

from lambdas.payment_mercury import handler as bankfn
from lambdas.payments_db_user import handler as dbuser


class FakeSecrets:
    def __init__(self, value):
        self.value = value

    def get_secret_value(self, SecretId):
        return {"SecretString": json.dumps(self.value)}


class FakeDb:
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        return []


def test_login_is_set_from_the_secret(monkeypatch):
    monkeypatch.setenv("PAYMENTS_SECRET_ARN", "arn:secret")
    db = FakeDb()
    out = dbuser.handler({"RequestType": "Create"}, db=db,
                         secrets=FakeSecrets({"username": "tm_payments", "password": "A" * 40}))
    assert db.sql == [f"ALTER ROLE tm_payments WITH LOGIN PASSWORD '{'A' * 40}'"]
    assert out["PhysicalResourceId"] == "tm_payments"


@pytest.mark.parametrize("pw", ["short1", "x' ; DROP ROLE postgres; --" + "a" * 30, "a" * 20 + "'" + "b" * 10, ""])
def test_a_password_that_could_break_the_statement_is_refused(pw):
    with pytest.raises(ValueError):
        dbuser.alter_role_sql(pw)


def test_secret_for_another_user_is_refused(monkeypatch):
    monkeypatch.setenv("PAYMENTS_SECRET_ARN", "arn:secret")
    with pytest.raises(ValueError, match="not tm_payments"):
        dbuser.handler({"RequestType": "Update"}, db=FakeDb(),
                       secrets=FakeSecrets({"username": "truemargin_admin", "password": "A" * 40}))


def test_delete_leaves_the_role_alone():
    db = FakeDb()
    assert dbuser.handler({"RequestType": "Delete", "PhysicalResourceId": "tm_payments"}, db=db) == {
        "PhysicalResourceId": "tm_payments"}
    assert db.sql == []


def test_bank_function_does_only_the_three_steps():
    assert set(bankfn.ACTIONS) == {"submit", "check", "stale"}
    with pytest.raises(ValueError, match="unknown action"):
        bankfn.handler({"action": "release", "runRef": "PR-2026-11-02"})
