"""Day 6 infrastructure: the per-container workflow, the webhook route, the poll schedule."""
from functools import lru_cache

import pytest

from tests.infra.test_documents import app_template
from tests.infra.test_stacks import _role_actions, resources
from tests.support import asl
from truemargin.logistics.milestones import WAITED
from truemargin_stack.tracking import WAITS


@lru_cache(maxsize=1)
def tpl():
    return app_template()


@lru_cache(maxsize=1)
def journey() -> dict:
    return asl.definition_from_template(tpl().to_json(), "TrackingJourney")


def stubs(log: list, *, timeouts: dict | None = None) -> dict:
    """Each wait 'returns' when its milestone happens; ``timeouts`` makes a wait time out n times."""
    timeouts = dict(timeouts or {})
    out = {}
    for m in WAITED:
        def wait(p, m=m):
            assert p["Payload"]["token"].startswith("token:") and p["Payload"]["action"] == "wait"
            if timeouts.get(m.value, 0) > 0:
                timeouts[m.value] -= 1
                raise asl.TaskFailed("States.Timeout")
            log.append(m.value)
            return {"milestone": m.value, "at": "2026-11-03T06:20:00+00:00"}
        out[f"Wait {m.value}"] = wait
        checks = {}

        def overdue(p, m=m, checks=checks):
            checks[m] = checks.get(m, 0) + 1
            log.append(f"overdue {m.value}")
            return {"attempts": checks[m], "milestone": m.value}
        out[f"Overdue {m.value}"] = overdue
    out["Announce loaded"] = lambda p: log.append(("event", p["Entries"][0]["DetailType"],
                                                   p["Entries"][0]["Detail"]["milestone"]))
    out["Announce closed out"] = lambda p: log.append(("event", p["Entries"][0]["DetailType"],
                                                       p["Entries"][0]["Detail"]["detentionDays"]))
    out["Demurrage so far"] = lambda p: {"demurrageDays": 2}
    out["Close out"] = lambda p: {"detentionDays": 2}
    return out


def test_the_workflow_is_valid_and_waits_with_task_tokens():
    d = journey()
    assert asl.validate(d) == []
    for m in WAITED:
        st = d["States"][f"Wait {m.value}"]
        assert st["Resource"].endswith(":states:::lambda:invoke.waitForTaskToken")
        assert st["Parameters"]["Payload"]["token.$"] == "$$.Task.Token"
        assert st["TimeoutSeconds"] == int(WAITS[m][0].to_seconds())
        assert st["Catch"][0]["ErrorEquals"] == ["States.Timeout"]


def test_a_journey_walks_every_milestone_and_announces_the_loading_and_the_close_out():
    log = []
    out = asl.run(journey(), {"containerId": 7, "shipmentRef": "SHP-1042", "containerNumber": "ONEU7039187"},
                  stubs(log))
    assert log == ["vessel_loaded", ("event", "ContainerLoaded", "vessel_loaded"), "vessel_departed",
                   "vessel_arrived", "vessel_discharged", "full_out", "empty_in", ("event", "ContainerClosedOut", 2)]
    assert out["freeTime"] == {"detentionDays": 2} and set(out["reached"]) == {m.value for m in WAITED}


def test_an_overdue_milestone_is_flagged_and_waited_for_again():
    log = []
    asl.run(journey(), {"containerId": 7}, stubs(log, timeouts={"vessel_arrived": 2}))
    i = log.index("overdue vessel_arrived")
    assert log[i:i + 3] == ["overdue vessel_arrived", "overdue vessel_arrived", "vessel_arrived"]


def test_it_gives_up_loudly_after_the_last_check():
    checks = WAITS[WAITED[0]][1]
    with pytest.raises(asl.ExecutionFailed, match="MilestoneNeverCame"):
        asl.run(journey(), {"containerId": 7}, stubs([], timeouts={"vessel_loaded": checks + 1}))


def test_the_webhook_route_is_open_but_the_tracking_api_is_not():
    routes = {r["RouteKey"]: r for r in resources(tpl(), "AWS::ApiGatewayV2::Route")}
    assert routes["POST /webhooks/terminal49"].get("AuthorizationType", "NONE") == "NONE"
    for key in ("PUT /shipments/{shipmentRef}/bills", "POST /shipments/{shipmentRef}/containers",
                "GET /shipments/{shipmentRef}/tracking"):
        assert routes[key]["AuthorizationType"] == "AWS_IAM"


def test_the_poll_runs_on_a_schedule():
    [s] = [s for s in resources(tpl(), "AWS::Scheduler::Schedule") if s["Name"] == "truemargin-t49-poll"]
    assert s["ScheduleExpression"] == "rate(2 hours)"


def test_permissions_are_the_ones_each_function_needs():
    tokens = {"states:SendTaskSuccess", "states:SendTaskFailure", "states:SendTaskHeartbeat"}
    secret = {"secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"}
    flow = _role_actions(tpl(), "truemargin-container-flow")
    assert tokens <= flow and "states:StartExecution" not in flow
    hook = _role_actions(tpl(), "truemargin-t49-webhook")
    assert tokens | secret | {"states:StartExecution"} <= hook
    api = _role_actions(tpl(), "truemargin-tracking-api")
    assert "states:StartExecution" in api and not tokens & api


def test_the_secret_starts_empty_and_nothing_is_deployed_with_a_key():
    [s] = [s for s in resources(tpl(), "AWS::SecretsManager::Secret") if s.get("Name") == "truemargin/terminal49"]
    assert s["SecretString"] == '{"api_key":"","webhook_secret":""}'
