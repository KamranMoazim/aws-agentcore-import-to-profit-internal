"""Day 13 infrastructure: the debit note workflow, who may resume it, the PDF bucket, and walks of the ASL."""
import pytest

from tests.infra.test_documents import app_template
from tests.infra.test_matching import DEFAULT_BUS, _fns
from tests.infra.test_packing import DATA_API
from tests.infra.test_receiving import _fn_id, _logical_id, _statements, _tpl
from tests.infra.test_stacks import _role_actions, resources
from tests.support import asl
from truemargin_stack.receiving import (
    DEBIT_NOTE_MACHINE,
    DECISION_WAIT,
    LEDGER_SOURCE,
    MAX_ESCALATIONS,
)

PREFIX = "ReceivingDebitNoteFlow"
# Built from its name (not a Ref) so the Lambdas that resume it and the machine that invokes them
# do not depend on each other in a circle.
MACHINE_ARN = {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"},
                                 f":states:us-east-1:111122223333:stateMachine:{DEBIT_NOTE_MACHINE}"]]}


def definition():
    return asl.definition_from_template(_tpl(), PREFIX)


def _machine():
    (m,) = [m for m in resources(app_template(), "AWS::StepFunctions::StateMachine")
            if m.get("StateMachineName") == DEBIT_NOTE_MACHINE]
    return m


def _machine_id():
    return _logical_id("AWS::StepFunctions::StateMachine", lambda p: p.get("StateMachineName") == DEBIT_NOTE_MACHINE)


def _role(fn_name):
    return _tpl()["Resources"][_fn_id(fn_name)]["Properties"]["Role"]["Fn::GetAtt"][0]


def _actions(statements):
    out = set()
    for st in statements:
        out |= set([st["Action"]] if isinstance(st["Action"], str) else st["Action"])
    return out


# ---- the state machine ------------------------------------------------------------------------------------

def test_the_workflow_is_standard_traced_logged_and_valid():
    m = _machine()
    assert m["StateMachineType"] == "STANDARD"
    assert m["TracingConfiguration"] == {"Enabled": True}
    assert m["LoggingConfiguration"]["Level"] == "ERROR"
    assert asl.validate(definition()) == []
    assert definition()["TimeoutSeconds"] == 30 * 24 * 3600


def test_the_wait_is_a_task_token_for_a_week_that_escalates_on_timeout():
    st = definition()["States"]["Wait for a person"]
    assert st["Resource"].endswith(":states:::lambda:invoke.waitForTaskToken")
    assert st["TimeoutSeconds"] == DECISION_WAIT.to_seconds() == 7 * 24 * 3600
    assert st["Parameters"]["Payload"]["token.$"] == "$$.Task.Token"
    assert [c["ErrorEquals"] for c in st["Catch"]] == [["States.Timeout"], ["DebitNoteRejected"]]
    assert "HeartbeatSeconds" not in st


def test_events_go_to_the_default_bus_with_the_ledger_source():
    for name in ("Announce the settlement", "Announce the rejection"):
        (entry,) = definition()["States"][name]["Parameters"]["Entries"]
        assert entry["Source"] == LEDGER_SOURCE and entry["EventBusName"].endswith("event-bus/default")


# ---- walks -------------------------------------------------------------------------------------------------

DRAFTED = {"outcome": "drafted", "noteNumber": "DN-2026-0001", "status": "draft", "amount": "110.00 USD"}
APPLIED_EVENT = {"detailType": "Supplier Credit Applied", "detail": {"event_id": "DN-2026-0001:applied:PO-1044"}}


class Steps:
    """Stub tasks. `decisions` is what the person does on each wait: a dict (approved, the
    SendTaskSuccess output), "reject", or "timeout"."""

    def __init__(self, decisions, draft=DRAFTED, settle=None):
        self.decisions, self.draft, self.settle = list(decisions), draft, settle
        self.calls, self.events = [], []

    def lambda_step(self, p):
        self.calls.append(p["action"])
        if p["action"] == "draft":
            return self.draft
        if p["action"] == "escalate":
            return {"noteNumber": p["noteNumber"], "attempts": self.calls.count("escalate")}
        if p["action"] == "settle":
            return self.settle or {"noteNumber": p["noteNumber"], "outcome": "applied", "appliedTo": "PO-1044",
                                   "balance": "0.00 USD", "event": APPLIED_EVENT}
        if p["action"] == "rejected":
            return {"noteNumber": p["noteNumber"], "outcome": "rejected",
                    "event": {"detailType": "Supplier Claim Rejected", "detail": {"event_id": "DN-2026-0001:rejected"}}}
        raise AssertionError(p)

    def wait(self, p):
        assert p["Payload"]["action"] == "await" and p["Payload"]["token"].startswith("token:")
        self.calls.append("await")
        d = self.decisions.pop(0)
        if d == "timeout":
            raise asl.TaskFailed("States.Timeout")
        if d == "reject":
            raise asl.TaskFailed("DebitNoteRejected", "DN-2026-0001 rejected by arn:aws:iam::1:user/c")
        return d

    def put(self, p):
        self.events.append(p["Entries"][0]["DetailType"])
        return {"FailedEntryCount": 0}

    def tasks(self):
        return {"Draft debit note": self.lambda_step, "Settle the credit": self.lambda_step,
                "Escalate to the controller": self.lambda_step, "Record the rejection": self.lambda_step,
                "Wait for a person": self.wait,
                "Announce the settlement": self.put, "Announce the rejection": self.put}


def walk(steps, data=None):
    trace = []
    out = asl.run(definition(), data or {"varianceKey": "PO-1042:2:quantity_short"}, steps.tasks(), trace=trace)
    return out, trace


def test_approve_credit_settles_on_po_1044_and_tells_the_ledger():
    s = Steps([{"decision": "approve_credit", "settlement": "credit_next_po"}])
    out, trace = walk(s)
    assert trace == ["Draft debit note", "Whose loss, and is it decided?", "Wait for a person", "Settle the credit",
                     "Anything for the ledger?", "Announce the settlement", "Settled"]
    assert out["decision"]["settlement"] == "credit_next_po" and out["settled"]["appliedTo"] == "PO-1044"
    assert s.events == ["Supplier Credit Applied"]


def test_approve_refund_settles_and_announces_the_refund():
    s = Steps([{"decision": "approve_refund", "settlement": "refund"}],
              settle={"noteNumber": "DN-2026-0001", "outcome": "refund_requested", "balance": "110.00 USD",
                      "event": {"detailType": "Supplier Refund Approved", "detail": {"event_id": "DN-2026-0001:refund"}}})
    _, trace = walk(s)
    assert trace[-3:] == ["Anything for the ledger?", "Announce the settlement", "Settled"]
    assert s.events == ["Supplier Refund Approved"]


def test_a_credit_with_no_open_po_yet_settles_quietly():
    s = Steps([{"decision": "approve_credit"}],
              settle={"noteNumber": "DN-2026-0001", "outcome": "credit_waiting", "appliedTo": None,
                      "balance": "110.00 USD"})
    _, trace = walk(s)
    assert trace[-2:] == ["Anything for the ledger?", "Settled"] and s.events == []


def test_reject_records_it_and_drops_the_claim():
    s = Steps(["reject"])
    out, trace = walk(s)
    assert trace == ["Draft debit note", "Whose loss, and is it decided?", "Wait for a person", "Record the rejection",
                     "Announce the rejection", "Claim dropped"]
    assert out["rejection"]["Error"] == "DebitNoteRejected" and s.events == ["Supplier Claim Rejected"]
    assert "settle" not in s.calls


def test_a_week_of_silence_escalates_then_the_controller_approves():
    s = Steps(["timeout", {"decision": "approve_credit"}])
    out, trace = walk(s)
    assert s.calls == ["draft", "await", "escalate", "await", "settle"]
    assert trace.count("Wait for a person") == 2 and out["escalation"]["attempts"] == 1


def test_silence_after_two_escalations_fails_with_the_exception_left_open():
    s = Steps(["timeout"] * MAX_ESCALATIONS)
    with pytest.raises(asl.ExecutionFailed, match="NoDecision"):
        walk(s)
    assert s.calls == ["draft", "await", "escalate", "await", "escalate"]


@pytest.mark.parametrize("draft,end", [
    ({"outcome": "not_supplier", "varianceKey": "PO-1042:2:quantity_short"}, "Nothing to claim from the supplier"),
    ({"outcome": "within_tolerance", "varianceKey": "PO-1042:2:quantity_short"}, "Nothing to claim from the supplier"),
    ({"outcome": "exists", "noteNumber": "DN-2026-0001", "status": "rejected"}, "Claim dropped"),
])
def test_no_wait_when_there_is_nothing_to_decide(draft, end):
    s = Steps([], draft=draft)
    _, trace = walk(s)
    assert trace[-1] == end and "await" not in s.calls


def test_a_rerun_after_approval_goes_straight_to_settling():
    s = Steps([], draft={"outcome": "exists", "noteNumber": "DN-2026-0001", "status": "approved"})
    _, trace = walk(s)
    assert "Wait for a person" not in trace and s.calls == ["draft", "settle"]


# ---- who may do what -------------------------------------------------------------------------------------

def test_only_the_approval_api_can_resume_the_workflow():
    machine = MACHINE_ARN
    for fn in [f["FunctionName"] for f in resources(app_template(), "AWS::Lambda::Function")
               if f.get("FunctionName", "").startswith("truemargin-")]:
        if fn == "truemargin-debit-note-api":
            sends = [st for st in _statements(_role(fn)) if "states:SendTaskSuccess" in _actions([st])]
            assert [(sorted(st["Action"]), st["Resource"]) for st in sends] == [
                (["states:SendTaskFailure", "states:SendTaskSuccess"], machine)]
        else:                   # day 6's container flow resumes its own machine; nobody else resumes this one
            sends = [st for st in _statements(_role(fn))
                     if {"states:SendTaskSuccess", "states:SendTaskFailure"} & _actions([st])]
            assert all(st["Resource"] not in (machine, "*") for st in sends), fn


def test_the_workflow_step_lambda_writes_pdfs_and_nothing_else_outside_the_database():
    assert _role_actions(app_template(), "truemargin-debit-note") == DATA_API | {"s3:PutObject"}
    (put,) = [st for st in _statements(_role("truemargin-debit-note")) if st["Action"] == "s3:PutObject"]
    assert put["Resource"]["Fn::Join"][1][-1] == "/debit-notes/*"


def test_the_api_reads_pdfs_resumes_and_uses_the_database():
    assert _role_actions(app_template(), "truemargin-debit-note-api") == DATA_API | {
        "s3:GetObject", "states:SendTaskSuccess", "states:SendTaskFailure"}
    (get,) = [st for st in _statements(_role("truemargin-debit-note-api")) if st["Action"] == "s3:GetObject"]
    assert get["Resource"]["Fn::Join"][1][-1] == "/debit-notes/*"
    env = _fns()["truemargin-debit-note-api"]["Environment"]["Variables"]
    assert env["SYSTEM_ROLES"] == {"Ref": _role("truemargin-debit-note")}


def test_match_lambdas_may_start_this_workflow_and_put_only_truemargin_events():
    machine = MACHINE_ARN
    for fn in ("truemargin-match-on-receipt", "truemargin-match-api"):
        sts = _statements(_role(fn))
        assert [st for st in sts if st["Action"] == "states:StartExecution"] == [
            {"Action": "states:StartExecution", "Effect": "Allow", "Resource": machine}]
        assert [st for st in sts if st["Action"] == "events:PutEvents"] == [
            {"Action": "events:PutEvents", "Effect": "Allow", "Resource": DEFAULT_BUS,
             "Condition": {"StringEquals": {"events:source": LEDGER_SOURCE}}}]
        env = _fns()[fn]["Environment"]["Variables"]
        assert env["DEBIT_NOTE_MACHINE_ARN"] == machine and env["EVENT_BUS_NAME"] == "default"


def test_the_state_machine_role_invokes_its_lambda_and_puts_events_on_the_default_bus_only():
    m = _tpl()["Resources"][_machine_id()]["Properties"]
    role = m["RoleArn"]["Fn::GetAtt"][0]
    puts = [st for st in _statements(role) if st["Action"] == "events:PutEvents"]
    assert len(puts) == 1 and str(puts[0]["Resource"]).endswith("event-bus/default']]}")
    invokes = [st for st in _statements(role) if "lambda:InvokeFunction" in _actions([st])]
    fn = _fn_id("truemargin-debit-note")
    assert invokes and all(fn in str(st["Resource"]) for st in invokes)
    assert not {"states:SendTaskSuccess", "s3:PutObject", "rds-data:ExecuteStatement"} & _actions(_statements(role))


# ---- the bucket, the functions, the routes -------------------------------------------------------------

def test_the_pdf_bucket_is_private_encrypted_versioned_and_tls_only():
    tpl = _tpl()
    (bid,) = [lid for lid, r in tpl["Resources"].items()
              if r["Type"] == "AWS::S3::Bucket" and lid.startswith("ReceivingDebitNotes")]
    b = tpl["Resources"][bid]
    assert b["DeletionPolicy"] == "Retain"
    p = b["Properties"]
    assert p["PublicAccessBlockConfiguration"] == {"BlockPublicAcls": True, "BlockPublicPolicy": True,
                                                   "IgnorePublicAcls": True, "RestrictPublicBuckets": True}
    assert p["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"] == {
        "SSEAlgorithm": "AES256"}
    assert p["VersioningConfiguration"] == {"Status": "Enabled"}
    (pol,) = [r for r in tpl["Resources"].values() if r["Type"] == "AWS::S3::BucketPolicy"
              and r["Properties"]["Bucket"] == {"Ref": bid}]
    deny = [st for st in pol["Properties"]["PolicyDocument"]["Statement"] if st["Effect"] == "Deny"]
    assert deny and deny[0]["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


def test_timeouts_architecture_and_the_bucket_name_in_the_environment():
    fns = _fns()
    assert (fns["truemargin-debit-note"]["Timeout"], fns["truemargin-debit-note-api"]["Timeout"]) == (60, 30)
    for name in ("truemargin-debit-note", "truemargin-debit-note-api"):
        assert fns[name]["Architectures"] == ["arm64"] and "VpcConfig" not in fns[name]
        assert "NOTES_BUCKET" in fns[name]["Environment"]["Variables"]


def test_the_three_routes_are_behind_iam_and_go_to_the_api_function():
    keys = ("GET /debit-notes/{noteNumber}", "POST /debit-notes/{noteNumber}/decision",
            "GET /suppliers/{supplierCode}/credit")
    routes = [r for r in resources(app_template(), "AWS::ApiGatewayV2::Route") if r["RouteKey"] in keys]
    assert len(routes) == 3 and all(r["AuthorizationType"] == "AWS_IAM" for r in routes)
