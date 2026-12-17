"""Day 10 infrastructure: what starts a landed-cost run, what the two functions may do, the routes."""
from functools import lru_cache

from tests.infra.test_documents import app_template
from tests.infra.test_duty import DATA_API
from tests.infra.test_stacks import _role_actions, resources


@lru_cache(maxsize=1)
def tpl():
    return app_template()


def test_the_three_cost_events_start_a_run():
    [rule] = [r for r in resources(tpl(), "AWS::Events::Rule") if r.get("Name") == "truemargin-landed-cost"]
    assert rule["EventPattern"] == {"source": ["truemargin"],
                                    "detail-type": ["Costs Accrued", "Freight Billed", "Entry Summary Filed"]}
    [target] = rule["Targets"]
    assert target["RetryPolicy"]["MaximumRetryAttempts"] == 2
    assert "LandedCost" in target["Arn"]["Fn::GetAtt"][0]


def test_the_rule_matches_what_day_8_and_day_9_announce():
    from db.duty_repo import ENTRY_SUMMARY_FILED
    from db.freight_repo import COSTS_ACCRUED, EVENT_SOURCE, FREIGHT_BILLED
    from lambdas.landed_cost.handler import TAKES
    assert set(TAKES) == {COSTS_ACCRUED, FREIGHT_BILLED, ENTRY_SUMMARY_FILED} and EVENT_SOURCE == "truemargin"


def test_neither_function_announces_anything():
    assert _role_actions(tpl(), "truemargin-landed-cost") == DATA_API
    assert _role_actions(tpl(), "truemargin-landed-cost-api") == DATA_API


def test_the_api_is_signed():
    routes = {r["RouteKey"]: r for r in resources(tpl(), "AWS::ApiGatewayV2::Route")}
    for key in ("GET /shipments/{shipmentRef}/landed-cost", "POST /shipments/{shipmentRef}/landed-cost",
                "GET /skus/{sku}/landed-cost"):
        assert routes[key]["AuthorizationType"] == "AWS_IAM"


def test_the_functions_wait_for_the_schema():
    fns = {k: r for k, r in tpl().to_json()["Resources"].items() if r["Type"] == "AWS::Lambda::Function"
           and r["Properties"].get("FunctionName", "").startswith("truemargin-landed-cost")}
    assert len(fns) == 2
    assert all(any("Schema" in d for d in r.get("DependsOn", [])) for r in fns.values())
