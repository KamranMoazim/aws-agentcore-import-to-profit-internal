"""Day 24 infrastructure: the approval workflow waits for a person with a task token, loops to the
controller on escalate, announces an approval, and only the approval backend can resume it."""
from functools import lru_cache

import pytest

from tests.infra.test_documents import app_template
from tests.infra.test_stacks import _role_actions, resources
from tests.support import asl
from truemargin_stack.approvals import EVENT_SOURCE, STATE_MACHINE_NAME, WAIT


@lru_cache(maxsize=1)
def tpl():
    return app_template()


@lru_cache(maxsize=1)
def flow() -> dict:
    return asl.definition_from_template(tpl().to_json(), "ApprovalsWorkflow")


def stubs(log: list, decisions: list, timeouts: int = 0) -> dict:
    left = {"timeouts": timeouts}

    def wait(p):
        pl = p["Payload"]
        assert pl["action"] == "request" and pl["token"].startswith("token:")
        log.append(("wait", pl["route"].get("requiredRole"), pl["route"].get("escalatedFrom")))
        if left["timeouts"]:
            left["timeouts"] -= 1
            raise asl.TaskFailed("States.Timeout")
        return decisions.pop(0)

    def overdue(p):
        assert p["action"] == "overdue"            # payload only: the Lambda's own answer
        log.append(("overdue", p["waitedDays"]))
        return {"overdue": True}

    def announce(p):
        [e] = p["Entries"]
        log.append(("event", e["Source"], e["DetailType"], e["Detail"]["decision"]["decision"]))
        return {}
    return {"Wait for a person": wait, "Say it is overdue": overdue, "Announce the approval": announce}


START = {"exceptionId": 2, "proposalRecordId": 31, "executionName": "approval-2-31"}


def test_the_workflow_is_valid_and_waits_for_a_person_with_a_task_token():
    d = flow()
    assert asl.validate(d) == []
    st = d["States"]["Wait for a person"]
    assert st["Resource"].endswith(":states:::lambda:invoke.waitForTaskToken")
    assert st["Parameters"]["Payload"]["token.$"] == "$$.Task.Token"
    assert st["TimeoutSeconds"] == int(WAIT.to_seconds())
    [sm] = [r for r in resources(tpl(), "AWS::StepFunctions::StateMachine")
            if r.get("StateMachineName") == STATE_MACHINE_NAME]
    assert sm["StateMachineType"] == "STANDARD" and sm["TracingConfiguration"] == {"Enabled": True}


def test_an_approval_is_announced_and_the_workflow_ends():
    log = []
    asl.run(flow(), dict(START), stubs(log, [{"decision": "approve", "approvalId": 1, "decidedBy": "user:ana"}]))
    assert log == [("wait", None, None), ("event", EVENT_SOURCE, "ExceptionApproved", "approve")]
    log = []
    asl.run(flow(), dict(START), stubs(log, [{"decision": "edit", "approvalId": 1}]))
    assert log[-1] == ("event", EVENT_SOURCE, "ExceptionApproved", "edit")


@pytest.mark.parametrize("decision", ["reject", "closed"])
def test_a_rejection_or_nothing_left_to_approve_ends_quietly(decision):
    log, trace = [], []
    asl.run(flow(), dict(START), stubs(log, [{"decision": decision, "approvalId": 1}]), trace=trace)
    assert log == [("wait", None, None)]
    assert "Announce the approval" not in trace


def test_escalating_waits_again_for_the_controller_naming_who_asked():
    log = []
    out = asl.run(flow(), dict(START), stubs(log, [
        {"decision": "escalate", "approvalId": 7, "decidedBy": "user:ana", "requiredRole": "controller",
         "requestedBy": "user:ana"},
        {"decision": "approve", "approvalId": 8, "decidedBy": "user:cara"}]))
    assert log == [("wait", None, None), ("wait", "controller", 7),
                   ("event", EVENT_SOURCE, "ExceptionApproved", "approve")]
    assert out["route"] == {"requiredRole": "controller", "requestedBy": "user:ana", "escalatedFrom": 7}


def test_no_decision_in_three_days_is_flagged_and_waited_for_again():
    log = []
    asl.run(flow(), dict(START), stubs(log, [{"decision": "reject", "approvalId": 1}], timeouts=2))
    assert log == [("wait", None, None), ("overdue", 3), ("wait", None, None), ("overdue", 3),
                   ("wait", None, None)]


def test_the_routes_are_on_the_signed_in_inbox_api():
    routes = {r["RouteKey"]: r for r in resources(tpl(), "AWS::ApiGatewayV2::Route")}
    for key in ("GET /exceptions/{id}/approval", "POST /exceptions/{id}/approval"):
        assert routes[key]["AuthorizationType"] == "JWT"


def _statements(fn_name):
    t = tpl().to_json()
    fn = next(r for r in t["Resources"].values()
              if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("FunctionName") == fn_name)
    role = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    return [st for r in t["Resources"].values()
            if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]
            for st in r["Properties"]["PolicyDocument"]["Statement"]]


def _states_actions(fn_name):
    out = {}
    for st in _statements(fn_name):
        acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        for a in acts:
            if a.startswith("states:"):
                out[a] = str(st["Resource"])
    return out


def test_only_the_approval_backend_can_resume_the_workflow_and_only_the_proposer_starts_it():
    sends = {}
    for r in resources(tpl(), "AWS::Lambda::Function"):
        name = r.get("FunctionName", "")
        if name.startswith("truemargin-") and "states:SendTaskSuccess" in _role_actions(tpl(), name):
            sends[name] = _states_actions(name)["states:SendTaskSuccess"]
    approvals = {"truemargin-approval-flow", "truemargin-approvals-api"}
    assert approvals <= set(sends)
    for name in set(sends) - approvals:          # day 6's tracking functions resume their own machine only
        assert STATE_MACHINE_NAME not in sends[name]
    for name in ("truemargin-approval-flow", "truemargin-approvals-api"):
        assert f"stateMachine:{STATE_MACHINE_NAME}" in sends[name]
    propose = _states_actions("truemargin-triage-propose")
    assert set(propose) == {"states:StartExecution"}
    assert f"stateMachine:{STATE_MACHINE_NAME}" in propose["states:StartExecution"]
    assert not _states_actions("truemargin-triage-worker") and not _states_actions("truemargin-triage-read")


@pytest.mark.parametrize("fn", ["truemargin-approval-flow", "truemargin-approvals-api"])
def test_the_approval_backend_touches_no_payment_no_email_and_no_agent(fn):
    actions = _role_actions(tpl(), fn)
    assert not {a for a in actions if a.startswith(("ses:", "sns:", "bedrock", "lambda:", "events:", "secretsmanager:Put",
                                                    "states:StartExecution", "states:SendTaskFailure"))}
    s3 = {a for a in actions if a.startswith("s3:")}
    assert s3 <= {"s3:GetObject*", "s3:GetBucket*", "s3:List*"}
    if fn == "truemargin-approval-flow":
        assert not s3


def test_the_api_links_only_stored_documents():
    [st] = [st for st in _statements("truemargin-approvals-api")
            if any(a.startswith("s3:") for a in (st["Action"] if isinstance(st["Action"], list) else [st["Action"]]))]
    assert "documents/*" in str(st["Resource"])


def test_the_inbox_shows_the_packet_and_sends_the_hash_it_was_shown():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[2] / "web/inbox/app.js").read_text()
    assert "/approval`" in js and "packetHash: p.packetHash" in js
    assert 'style="' not in js                  # the CSP allows no inline styles; boxes are placed from script
    assert 'rel="noopener noreferrer"' in js
