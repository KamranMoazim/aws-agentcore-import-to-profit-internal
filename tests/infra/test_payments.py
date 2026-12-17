"""Day 26 infrastructure: who can reach the bank, who can write the payment tables, and the
payments workflow, checked on the synthesized CloudFormation of every stack."""
from __future__ import annotations

import fnmatch
import json
import re
from functools import lru_cache

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from tests.support import asl
from truemargin_stack.app_stack import AppStack
from truemargin_stack.data_stack import DataStack
from truemargin_stack.payments import MAX_CHECKS, PaymentsStack

AGENTISH = re.compile(r"(agent|runtime|agentcore|bedrock)", re.IGNORECASE)
# Rights an agent must never have, on anything that could touch the payment path.
FORBIDDEN_FOR_AGENTS = ("rds-data:*", "secretsmanager:GetSecretValue", "states:StartExecution",
                        "execute-api:Invoke", "lambda:InvokeFunction")
ADMIN_MANAGED = ("AdministratorAccess", "PowerUserAccess", "SecretsManagerReadWrite", "AmazonRDSDataFullAccess")


@lru_cache(maxsize=1)
def templates() -> dict[str, dict]:
    app = cdk.App()
    env = cdk.Environment(account="111122223333", region="us-east-1")
    data = DataStack(app, "TrueMarginData", env=env)
    appstack = AppStack(app, "TrueMarginApp", data=data, env=env)
    pay = PaymentsStack(app, "TrueMarginPayments", data=data, env=env)
    pay.add_stack_dependency(appstack)
    return {s.stack_name: Template.from_stack(s).to_json() for s in (data, appstack, pay)}


def payments() -> dict:
    return templates()["TrueMarginPayments"]


def lid(tpl: dict, prefix: str, kind: str) -> str:
    return next(k for k, v in tpl["Resources"].items() if k.startswith(prefix) and v["Type"] == kind)


# ---- an IAM reader small enough to trust ------------------------------------------------------

def role_statements(tpl: dict) -> list[tuple[str, dict]]:
    """(role logical id, statement) for every identity statement in a template, inline or attached.
    An attached admin-style managed policy counts as Allow * on *."""
    out = []
    for rid, res in tpl["Resources"].items():
        if res["Type"] == "AWS::IAM::Policy":
            for r in res["Properties"].get("Roles", []):
                role = r.get("Ref") if isinstance(r, dict) else r
                for st in res["Properties"]["PolicyDocument"]["Statement"]:
                    out.append((role, st))
        if res["Type"] == "AWS::IAM::Role":
            for p in res["Properties"].get("Policies", []):
                for st in p["PolicyDocument"]["Statement"]:
                    out.append((rid, st))
            for arn in res["Properties"].get("ManagedPolicyArns", []):
                if any(a in json.dumps(arn) for a in ADMIN_MANAGED):
                    out.append((rid, {"Effect": "Allow", "Action": "*", "Resource": "*"}))
    return out


def _list(v):
    return v if isinstance(v, list) else [v]


def allows(st: dict, action: str) -> bool:
    if st.get("Effect") != "Allow":
        return False
    if "NotAction" in st:
        return True                                    # conservative: treat as everything
    return any(fnmatch.fnmatch(action.lower(), a.lower()) or fnmatch.fnmatch(a.lower(), action.lower())
               for a in _list(st["Action"]))


def on(st: dict, logical_id: str) -> bool:
    """Does the statement reach this resource: by reference, by import, or by a wildcard?"""
    res = st.get("Resource", "*") if "NotResource" not in st else "*"
    for r in _list(res):
        text = json.dumps(r)
        if r == "*" or logical_id in text:
            return True
        if isinstance(r, str) and "*" in r and ("secret" in r or r.endswith(":*")):
            return True
    return False


def holders(action: str, logical_id: str) -> set[str]:
    return {role for tpl in templates().values() for role, st in role_statements(tpl)
            if allows(st, action) and on(st, logical_id)}


def agent_violations(tpls: dict[str, dict], targets: list[str]) -> list[str]:
    bad = []
    for name, tpl in tpls.items():
        for role, st in role_statements(tpl):
            if not AGENTISH.search(role or ""):
                continue
            for action in FORBIDDEN_FOR_AGENTS:
                if allows(st, action) and (action == "rds-data:*" or any(on(st, t) for t in targets)):
                    bad.append(f"{name}/{role}: {action}")
    return bad


def role_of(fn_prefix: str) -> str:
    tpl = payments()
    fn = tpl["Resources"][lid(tpl, fn_prefix, "AWS::Lambda::Function")]
    return fn["Properties"]["Role"]["Fn::GetAtt"][0]


MERCURY = lambda: lid(payments(), "MercuryToken", "AWS::SecretsManager::Secret")          # noqa: E731
DB_SECRET = lambda: lid(payments(), "PaymentsDbSecret", "AWS::SecretsManager::Secret")    # noqa: E731


# ---- who holds what ------------------------------------------------------------------------------

def test_only_the_bank_function_can_read_the_mercury_token():
    assert holders("secretsmanager:GetSecretValue", MERCURY()) == {role_of("PaymentBank")}


def test_only_payment_functions_hold_the_login_that_writes_payment_tables():
    assert holders("secretsmanager:GetSecretValue", DB_SECRET()) == {
        role_of("PaymentBank"), role_of("PaymentApi"), role_of("PaymentsDbUser")}


def test_the_api_people_use_cannot_reach_the_bank():
    api_role = role_of("PaymentApi")
    stmts = [st for role, st in role_statements(payments()) if role == api_role]
    assert not any(on(st, MERCURY()) for st in stmts)
    actions = {a for st in stmts for a in _list(st["Action"])}
    assert actions == {"rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
                       "rds-data:CommitTransaction", "rds-data:RollbackTransaction", "secretsmanager:GetSecretValue",
                       "secretsmanager:DescribeSecret", "kms:Decrypt", "states:StartExecution"}


def test_the_bank_function_cannot_start_runs_or_hold_the_master_login():
    bank = role_of("PaymentBank")
    stmts = [st for role, st in role_statements(payments()) if role == bank]
    assert not any(allows(st, "states:StartExecution") for st in stmts)
    assert not any("AuroraSecret" in json.dumps(st.get("Resource")) for st in stmts)


def test_only_the_payment_api_can_start_the_payments_workflow():
    sm = lid(payments(), "Workflow", "AWS::StepFunctions::StateMachine")
    assert holders("states:StartExecution", sm) == {role_of("PaymentApi")}


def test_no_agent_role_anywhere_has_a_right_on_the_payment_path():
    """Holds today (no agents deployed yet) and keeps holding as days 22-25 add Runtime roles:
    any role whose logical id looks like an agent is checked in every stack."""
    targets = [MERCURY(), DB_SECRET(), lid(payments(), "Workflow", "AWS::StepFunctions::StateMachine"),
               lid(payments(), "PaymentsApi", "AWS::ApiGatewayV2::Api"),
               lid(payments(), "PaymentBank", "AWS::Lambda::Function"),
               lid(payments(), "PaymentApi", "AWS::Lambda::Function")]
    assert agent_violations(templates(), targets) == []


def test_the_agent_check_is_not_vacuous():
    """The same check on a template with planted agent roles finds every one of them."""
    planted = {"Resources": {
        "TriageAgentRuntimeRole": {"Type": "AWS::IAM::Role", "Properties": {"Policies": [{"PolicyDocument": {
            "Statement": [{"Effect": "Allow", "Action": "secretsmanager:*", "Resource": "*"}]}}]}},
        "SupplierCommsAgentPolicy": {"Type": "AWS::IAM::Policy", "Properties": {
            "Roles": [{"Ref": "SupplierCommsAgentRole"}],
            "PolicyDocument": {"Statement": [{"Effect": "Allow", "Action": "execute-api:Invoke",
                                              "Resource": {"Fn::ImportValue": "TrueMarginPayments:PaymentsApi277984FF"}}]}}},
        "OpsAnalystRuntimeRole": {"Type": "AWS::IAM::Role", "Properties": {
            "ManagedPolicyArns": ["arn:aws:iam::aws:policy/AdministratorAccess"]}},
        "DocReviewerAgentPolicy": {"Type": "AWS::IAM::Policy", "Properties": {
            "Roles": [{"Ref": "DocReviewerAgentRole"}],
            "PolicyDocument": {"Statement": [{"Effect": "Allow", "Action": "rds-data:ExecuteStatement",
                                              "Resource": "arn:aws:rds:us-east-1:1:cluster:x"}]}}},
        "PoApiRole": {"Type": "AWS::IAM::Role", "Properties": {"Policies": [{"PolicyDocument": {
            "Statement": [{"Effect": "Allow", "Action": "rds-data:ExecuteStatement", "Resource": "*"}]}}]}},
    }}
    found = agent_violations({"planted": planted}, ["PaymentsApi277984FF", "MercuryToken"])
    roles = {f.split("/")[1].split(":")[0] for f in found}
    assert roles == {"TriageAgentRuntimeRole", "SupplierCommsAgentRole", "OpsAnalystRuntimeRole",
                     "DocReviewerAgentRole"}


# ---- shape -------------------------------------------------------------------------------------

def test_both_secrets_are_encrypted_with_the_data_key_and_the_db_password_is_alphanumeric():
    for prefix in ("MercuryToken", "PaymentsDbSecret"):
        props = payments()["Resources"][lid(payments(), prefix, "AWS::SecretsManager::Secret")]["Properties"]
        assert "DataKey" in json.dumps(props["KmsKeyId"])
        assert props["GenerateSecretString"]["ExcludePunctuation"] is True
    db = payments()["Resources"][DB_SECRET()]["Properties"]["GenerateSecretString"]
    assert json.loads(db["SecretStringTemplate"]) == {"username": "tm_payments"}


def test_payment_routes_are_their_own_api_and_all_need_iam():
    routes = [r["Properties"] for r in payments()["Resources"].values() if r["Type"] == "AWS::ApiGatewayV2::Route"]
    assert len(routes) == 8 and all(r["AuthorizationType"] == "AWS_IAM" for r in routes)
    apis = [r["Properties"]["Name"] for r in payments()["Resources"].values() if r["Type"] == "AWS::ApiGatewayV2::Api"]
    assert apis == ["truemargin-payments-api"]


def test_functions_are_arm64_python313_short_and_outside_the_vpc():
    fns = {r["Properties"]["FunctionName"]: r["Properties"] for r in payments()["Resources"].values()
           if r["Type"] == "AWS::Lambda::Function" and "FunctionName" in r["Properties"]}
    assert set(fns) == {"truemargin-payment-api", "truemargin-payment-bank", "truemargin-payments-db-user"}
    assert {n: f["Timeout"] for n, f in fns.items()} == {
        "truemargin-payment-api": 30, "truemargin-payment-bank": 120, "truemargin-payments-db-user": 60}
    for f in fns.values():
        assert f["Architectures"] == ["arm64"] and f["Runtime"] == "python3.13" and "VpcConfig" not in f
    assert fns["truemargin-payment-bank"]["Environment"]["Variables"]["MERCURY_BASE_URL"] == \
        "https://api-sandbox.mercury.com/api/v1"


def test_payment_logs_are_kept_one_week():
    for r in payments()["Resources"].values():
        if r["Type"] == "AWS::Logs::LogGroup":
            assert r["Properties"]["RetentionInDays"] == 7


def test_the_login_is_set_after_the_migrations_and_before_the_functions_run():
    tpl = payments()
    login = tpl["Resources"]["PaymentsDbLogin"]
    assert login["Type"] == "AWS::CloudFormation::CustomResource"
    for prefix in ("PaymentBank", "PaymentApi"):
        fn = tpl["Resources"][lid(tpl, prefix, "AWS::Lambda::Function")]
        assert "PaymentsDbLogin" in fn["DependsOn"]


# ---- workflow -----------------------------------------------------------------------------------

@lru_cache(maxsize=1)
def definition() -> dict:
    return asl.definition_from_template(payments())


def test_workflow_is_valid_asl_and_announces_on_the_default_bus():
    d = definition()
    assert asl.validate(d) == []
    put = d["States"]["AnnounceReleased"]["ItemProcessor"]["States"]["AnnouncePayment"]
    entry = put["Parameters"]["Entries"][0]
    assert (entry["Source.$"], entry["DetailType.$"], entry["Detail.$"]) == ("$.source", "$.detail_type", "$.detail")
    assert put["Resource"].endswith("states:::events:putEvents")


def test_workflow_role_can_only_invoke_the_bank_function_and_put_events():
    wf = lid(payments(), "WorkflowRole", "AWS::IAM::Role")
    acts = {a for role, st in role_statements(payments()) if role == wf for a in _list(st["Action"])
            if not a.startswith(("logs:", "xray:"))}
    assert acts == {"lambda:InvokeFunction", "events:PutEvents"}


class Bank:
    """Stub of the bank function: the request is pending for `pending_checks`, then released."""

    def __init__(self, pending_checks=1, open_after_submit=1, fail_submit=False):
        self.pending, self.open, self.fail = pending_checks, open_after_submit, fail_submit
        self.announced = []

    def submit(self, p):
        if self.fail:
            raise asl.TaskFailed("MercuryError", "500")
        assert p == {"action": "submit", "runRef": "PR-2026-11-02"}
        return {"runRef": p["runRef"], "submitted": self.open, "open": self.open}

    def check(self, p):
        assert p["action"] == "check"
        n = p["attempts"] + 1
        if self.open == 0:
            return {"open": 0, "released": [], "attempts": n, "closed": True}
        if self.pending > 0:
            self.pending -= 1
            return {"open": 1, "released": [], "attempts": n, "closed": False}
        return {"open": 0, "released": [{"source": "truemargin.payments", "detail_type": "Supplier Bill Paid",
                                         "detail": {"payment_ref": "BILL/KEYSTONE/KCB264471", "amount": "510.00"}}],
                "attempts": n, "closed": True}

    def tasks(self):
        return {"SubmitToBank": self.submit, "CheckBank": self.check,
                "AnnouncePayment": lambda p: self.announced.append(
                    {k: p["Entries"][0][k] for k in ("Source", "DetailType", "Detail")}) or {"Entries": [{"EventId": "1"}]},
                "MarkStale": lambda p: {"runRef": p["runRef"], "waiting": ["BILL/KEYSTONE/KCB264471"]}}


def test_walk_submit_wait_check_release_announce_done():
    bank, trace = Bank(pending_checks=2), []
    out = asl.run(definition(), {"runRef": "PR-2026-11-02"}, bank.tasks(), trace=trace)
    assert trace == ["SubmitToBank", "StartChecks", "CheckBank", "AnnounceReleased", "AllSettled?",
                     "WaitForRelease", "CheckBank", "AnnounceReleased", "AllSettled?",
                     "WaitForRelease", "CheckBank", "AnnounceReleased", "AnnouncePayment", "AllSettled?", "Done"]
    assert bank.announced == [{"Source": "truemargin.payments", "DetailType": "Supplier Bill Paid",
                               "Detail": {"payment_ref": "BILL/KEYSTONE/KCB264471", "amount": "510.00"}}]
    assert out["check"]["open"] == 0


def test_walk_nothing_to_send_ends_without_waiting():
    trace = []
    asl.run(definition(), {"runRef": "PR-2026-11-02"}, Bank(open_after_submit=0).tasks(), trace=trace)
    assert trace == ["SubmitToBank", "StartChecks", "CheckBank", "AnnounceReleased", "AllSettled?", "Done"]


def test_walk_nobody_releases_for_three_days_marks_it_stale():
    bank, trace = Bank(pending_checks=10_000), []
    out = asl.run(definition(), {"runRef": "PR-2026-11-02"}, bank.tasks(), trace=trace, max_steps=2000)
    assert trace.count("CheckBank") == MAX_CHECKS and trace[-2:] == ["MarkStale", "Done"]
    assert out["stale"]["waiting"] == ["BILL/KEYSTONE/KCB264471"] and bank.announced == []


def test_walk_submit_failure_releases_nothing():
    with pytest.raises(asl.ExecutionFailed, match="SubmitFailed"):
        asl.run(definition(), {"runRef": "PR-2026-11-02"}, Bank(fail_submit=True).tasks())
