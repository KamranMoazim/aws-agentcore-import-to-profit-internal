"""Day 9 infrastructure: the accrual rule, who may announce what, the freight API, the blueprint."""
from functools import lru_cache

from tests.infra.test_documents import app_template
from tests.infra.test_duty import DATA_API
from tests.infra.test_stacks import _role_actions, resources
from truemargin import bda


@lru_cache(maxsize=1)
def tpl():
    return app_template()


def test_loading_and_close_out_start_the_accrual():
    [rule] = [r for r in resources(tpl(), "AWS::Events::Rule") if r.get("Name") == "truemargin-freight-accrual"]
    assert rule["EventPattern"] == {"source": ["truemargin.logistics"],
                                    "detail-type": ["ContainerLoaded", "ContainerClosedOut"]}
    [target] = rule["Targets"]
    assert target["RetryPolicy"]["MaximumRetryAttempts"] == 2
    assert "FreightAccrual" in target["Arn"]["Fn::GetAtt"][0]


def _statements(fn_name):
    tpl_json = tpl().to_json()
    fn = next(r for r in tpl_json["Resources"].values()
              if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("FunctionName") == fn_name)
    role = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    return [st for r in tpl_json["Resources"].values()
            if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]
            for st in r["Properties"]["PolicyDocument"]["Statement"]]


def test_the_accrual_may_announce_exactly_its_two_events():
    assert _role_actions(tpl(), "truemargin-freight-accrual") == DATA_API | {"events:PutEvents"}
    [put] = [st for st in _statements("truemargin-freight-accrual") if st["Action"] == "events:PutEvents"]
    assert put["Condition"]["StringEquals"] == {"events:source": "truemargin",
                                                "events:detail-type": ["Loaded On Board", "Costs Accrued"]}


def test_the_normalizer_may_announce_a_checked_freight_bill():
    puts = [st["Condition"]["StringEquals"] for st in _statements("truemargin-doc-normalize")
            if st["Action"] == "events:PutEvents"]
    assert {"events:source": "truemargin", "events:detail-type": "Freight Billed"} in puts


def test_the_freight_api_reaches_the_database_and_nothing_else():
    assert _role_actions(tpl(), "truemargin-freight-api") == DATA_API
    routes = {r["RouteKey"]: r for r in resources(tpl(), "AWS::ApiGatewayV2::Route")}
    for key in ("PUT /freight-quotes/{quoteRef}", "POST /shipments/{shipmentRef}/freight-estimate",
                "GET /shipments/{shipmentRef}/costs"):
        assert routes[key]["AuthorizationType"] == "AWS_IAM"


def test_forwarder_invoice_blueprint_is_the_file_in_the_repo():
    tpl().has_resource_properties("AWS::Bedrock::Blueprint", {
        "BlueprintName": "truemargin-forwarder-invoice", "Type": "DOCUMENT",
        "Schema": bda.load_blueprint("forwarder_invoice")})


def test_the_journey_announces_the_close_out_after_the_last_close_out():
    from tests.infra.test_tracking import journey
    d = journey()
    assert d["States"]["Close out"]["Next"] == "Announce closed out"
    put = d["States"]["Announce closed out"]
    entry = put["Parameters"]["Entries"][0]
    assert entry["DetailType"] == "ContainerClosedOut" and entry["Detail.$"] == "$.freeTime"
