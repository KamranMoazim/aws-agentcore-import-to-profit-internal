"""Day 8 infrastructure: the departure rule, the HTS schedule, the duty API, who may announce a 7501."""
from functools import lru_cache

from tests.infra.test_documents import app_template
from tests.infra.test_stacks import _role_actions, resources

DATA_API = {"rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
            "rds-data:CommitTransaction", "rds-data:RollbackTransaction",
            "secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret", "kms:Decrypt"}


@lru_cache(maxsize=1)
def tpl():
    return app_template()


def test_container_loaded_starts_the_departure_estimate():
    [rule] = [r for r in resources(tpl(), "AWS::Events::Rule") if r.get("Name") == "truemargin-duty-at-departure"]
    assert rule["EventPattern"] == {"source": ["truemargin.logistics"], "detail-type": ["ContainerLoaded"]}
    [target] = rule["Targets"]
    assert target["RetryPolicy"]["MaximumRetryAttempts"] == 2
    assert "DutyEstimate" in target["Arn"]["Fn::GetAtt"][0]


def test_hts_sync_runs_weekly():
    [s] = [s for s in resources(tpl(), "AWS::Scheduler::Schedule") if s["Name"] == "truemargin-hts-sync"]
    assert s["ScheduleExpression"] == "rate(7 days)"


def test_duty_lambdas_reach_the_database_and_nothing_else():
    for name in ("truemargin-duty-estimate", "truemargin-hts-sync", "truemargin-duty-api"):
        assert _role_actions(tpl(), name) == DATA_API, name


def _put_events_statements():
    out = []
    for r in tpl().to_json()["Resources"].values():
        if r["Type"] != "AWS::IAM::Policy":
            continue
        for st in r["Properties"]["PolicyDocument"]["Statement"]:
            if st["Action"] == "events:PutEvents":
                out.append(st)
    return out


def test_only_a_checked_entry_summary_may_be_announced_as_truemargin():
    conds = [s.get("Condition", {}).get("StringEquals", {}) for s in _put_events_statements()]
    ours = [c for c in conds if c.get("events:detail-type") == "Entry Summary Filed"]
    assert ours == [{"events:source": "truemargin", "events:detail-type": "Entry Summary Filed"}]
    assert "events:PutEvents" in _role_actions(tpl(), "truemargin-doc-normalize")
