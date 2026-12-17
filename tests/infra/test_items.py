"""Day 4 infrastructure: the MatchItems step, the item API, and who may call the embedding model."""
from pathlib import Path

from tests.infra.test_documents import app_template, definition, event, stubs
from tests.infra.test_packing import DATA_API
from tests.infra.test_stacks import _role_actions, resources
from tests.support import asl

TITAN_ARN = "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"
ROOT = Path(__file__).resolve().parents[2]


def _statements(app, fn_name):
    tpl = app.to_json()
    fn = next(r for r in tpl["Resources"].values()
              if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("FunctionName") == fn_name)
    role = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    return [st for r in tpl["Resources"].values() if r["Type"] == "AWS::IAM::Policy"
            and {"Ref": role} in r["Properties"]["Roles"] for st in r["Properties"]["PolicyDocument"]["Statement"]]


def test_matchers_reach_the_database_and_one_embedding_model_only():
    app = app_template()
    for name in ("truemargin-item-match", "truemargin-item-api"):
        assert _role_actions(app, name) == DATA_API | {"bedrock:InvokeModel"}
        bedrock = [st for st in _statements(app, name) if st["Action"] == "bedrock:InvokeModel"]
        assert len(bedrock) == 1 and bedrock[0]["Resource"] == TITAN_ARN and bedrock[0]["Effect"] == "Allow"


def test_no_other_function_may_invoke_a_model():
    app = app_template()
    for f in resources(app, "AWS::Lambda::Function"):
        name = f.get("FunctionName", "")
        if name.startswith("truemargin-") and name not in ("truemargin-item-match", "truemargin-item-api"):
            assert not any(a.startswith("bedrock:Invoke") and a != "bedrock:InvokeDataAutomationAsync"
                           for a in _role_actions(app, name)), name


def test_no_role_in_the_stack_can_call_the_api_that_confirms_mappings():
    tpl = app_template().to_json()
    for r in tpl["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy":
            for st in r["Properties"]["PolicyDocument"]["Statement"]:
                acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
                assert not any(a.startswith("execute-api:") or a == "*" for a in acts)


def test_item_functions_are_small_arm64_and_know_the_model():
    fns = {f["FunctionName"]: f for f in resources(app_template(), "AWS::Lambda::Function")
           if f.get("FunctionName", "").startswith("truemargin-item")}
    assert fns["truemargin-item-match"]["Timeout"] == 120 and fns["truemargin-item-api"]["Timeout"] == 60
    for f in fns.values():
        assert f["Architectures"] == ["arm64"] and f["MemorySize"] == 256
        assert f["Environment"]["Variables"]["EMBED_MODEL_ID"] == "amazon.titan-embed-text-v2:0"
        assert "VpcConfig" not in f


def test_item_routes_need_iam_auth():
    routes = {r["RouteKey"]: r for r in resources(app_template(), "AWS::ApiGatewayV2::Route")}
    for key in ("GET /item-matches", "POST /item-matches", "POST /sku-mappings", "POST /sku-mappings/rejections",
                "POST /sku-mappings/retire"):
        assert routes[key]["AuthorizationType"] == "AWS_IAM", key


def test_lambda_bundles_carry_the_titan_client():
    app_template()
    assert (ROOT / ".build" / "lambda" / "item_match" / "integrations" / "titan.py").exists()
    assert (ROOT / ".build" / "lambda" / "item_api" / "db" / "items_repo.py").exists()


def test_match_items_runs_after_the_map_and_before_crosscheck():
    states = definition()["States"]
    st = states["MatchItems"]
    assert st["Parameters"] == {"documents.$": "$.results"}
    assert st["ResultPath"] == "$.itemMatch" and st["Next"] == "CrossCheck"
    assert st["Catch"] == [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.itemMatchError",
                            "Next": "MatchItemsFailed"}]
    assert states["MatchItemsFailed"]["Next"] == "CrossCheck"
    assert states["EachDocument"]["Next"] == "MatchItems"
    assert asl.validate(definition()) == []


def test_match_items_gets_every_summary_once_including_duplicates():
    seen = []
    _, tasks = stubs(intake_docs=[{"documentId": 7, "duplicate": False, "bucket": "inbox", "key": "a"},
                                  {"documentId": 8, "duplicate": True, "bucket": "inbox", "key": "b"}])
    tasks["MatchItems"] = lambda e: seen.append(e) or {"documents": {"7": {"suggested": 2}}, "totals": {}}
    trace = []
    out = asl.run(definition(), event(), tasks, trace=trace)
    assert trace.count("MatchItems") == 1 and trace.index("MatchItems") < trace.index("CrossCheck")
    assert seen == [{"documents": [{"documentId": 7, "status": "extracted", "checks": []},
                                   {"documentId": 8, "status": "duplicate", "checks": []}]}]
    assert out["itemMatch"]["documents"] == {"7": {"suggested": 2}}


def test_a_failed_match_still_cross_checks_and_ends_green():
    def boom(e):
        raise asl.TaskFailed("ThrottlingException", "Bedrock is busy")
    _, tasks = stubs()
    tasks["MatchItems"] = boom
    trace = []
    out = asl.run(definition(), event(), tasks, trace=trace)
    assert trace[-5:] == ["MatchItems", "MatchItemsFailed", "CrossCheck", "RaiseFlags", "Done"]
    assert out["itemMatchError"]["Error"] == "ThrottlingException"
    assert out["results"][0]["status"] == "extracted" and "crossCheck" in out
