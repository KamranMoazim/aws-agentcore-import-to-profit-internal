"""policies/payments.cedar, checked offline with cedarpy: no agent on the path to money."""
import json
from functools import lru_cache
from pathlib import Path

import cedarpy
import pytest

ROOT = Path(__file__).resolve().parents[2]
NS = "TrueMargin"
AGENTS = ["triage", "supplier_comms", "ops_analyst", "document_reviewer"]
RUN_ACTIONS = ["ReadPaymentRun", "PreparePaymentRun", "ApprovePaymentRun", "CancelPaymentRun", "MarkWireSent",
               "ReleasePayment"]
BANK_ACTIONS = ["ReadBankDetails", "EnterBankDetails", "VerifyBankDetails", "RejectBankDetails"]


@lru_cache(maxsize=1)
def policy() -> str:
    return (ROOT / "policies" / "payments.cedar").read_text()


@lru_cache(maxsize=1)
def schema() -> dict:
    return json.loads((ROOT / "policies" / "payments.cedarschema.json").read_text())


def ent(kind: str, id_: str, **attrs):
    return {"uid": {"type": f"{NS}::{kind}", "id": id_}, "attrs": attrs, "parents": []}


def ref(kind: str, id_: str) -> dict:
    return {"__entity": {"type": f"{NS}::{kind}", "id": id_}}


ENTITIES = (
    [ent("Agent", a, name=a) for a in AGENTS]
    + [ent("Person", "clerk", role="ap_clerk"), ent("Person", "lead", role="ap_clerk"),
       ent("Person", "controller", role="controller"), ent("Person", "warehouse", role="ops")]
    + [ent("PaymentRun", "PR-2026-11-02", preparedBy=ref("Person", "clerk")),
       ent("PayeeAccount", "BLUEWATER-v2", enteredBy=ref("Person", "clerk"))]
)


def decide(principal: str, action: str, resource: str, extra: str = "") -> str:
    req = {"principal": principal, "action": f'{NS}::Action::"{action}"', "resource": resource, "context": {}}
    return cedarpy.is_authorized(req, policy() + extra, ENTITIES, schema=schema()).decision.value


RUN = f'{NS}::PaymentRun::"PR-2026-11-02"'
ACCT = f'{NS}::PayeeAccount::"BLUEWATER-v2"'


def person(p):
    return f'{NS}::Person::"{p}"'


def test_policy_validates_against_its_schema():
    result = cedarpy.validate_policies(policy(), schema())
    assert result.validation_passed, [str(e) for e in result.errors]


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("action", RUN_ACTIONS)
def test_no_agent_may_take_any_payment_action(agent, action):
    assert decide(f'{NS}::Agent::"{agent}"', action, RUN) == "Deny"


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("action", BANK_ACTIONS)
def test_no_agent_may_see_or_touch_bank_details(agent, action):
    assert decide(f'{NS}::Agent::"{agent}"', action, ACCT) == "Deny"


@pytest.mark.parametrize("action", RUN_ACTIONS + BANK_ACTIONS)
def test_a_later_permit_everything_cannot_open_the_path_to_agents(action):
    """Day 23's file, or a mistake in it, adds permits. The forbids here still win."""
    resource = ACCT if action in BANK_ACTIONS else RUN
    assert decide(f'{NS}::Agent::"triage"', action, resource, "\npermit (principal, action, resource);") == "Deny"


def test_preparer_cannot_approve_a_second_clerk_can():
    assert decide(person("clerk"), "ApprovePaymentRun", RUN) == "Deny"
    assert decide(person("lead"), "ApprovePaymentRun", RUN) == "Allow"


def test_preparer_still_cannot_approve_with_a_permit_everything_added():
    assert decide(person("clerk"), "ApprovePaymentRun", RUN, "\npermit (principal, action, resource);") == "Deny"


def test_controller_releases_in_the_bank_not_here():
    for p in ("clerk", "lead", "controller"):
        assert decide(person(p), "ReleasePayment", RUN) == "Deny"


def test_controller_approves_bank_detail_changes_the_clerk_entered():
    assert decide(person("controller"), "VerifyBankDetails", ACCT) == "Allow"
    assert decide(person("controller"), "RejectBankDetails", ACCT) == "Allow"
    assert decide(person("clerk"), "VerifyBankDetails", ACCT) == "Deny"      # entered it
    assert decide(person("lead"), "VerifyBankDetails", ACCT) == "Deny"       # not the controller


def test_people_outside_finance_get_nothing():
    for action in RUN_ACTIONS:
        assert decide(person("warehouse"), action, RUN) == "Deny"
    for action in BANK_ACTIONS:
        assert decide(person("warehouse"), action, ACCT) == "Deny"


def test_finance_prepares_reads_and_cancels():
    for p in ("clerk", "controller"):
        for action in ("PreparePaymentRun", "ReadPaymentRun", "CancelPaymentRun"):
            assert decide(person(p), action, RUN) == "Allow"
    assert decide(person("controller"), "MarkWireSent", RUN) == "Allow"
    assert decide(person("clerk"), "MarkWireSent", RUN) == "Deny"


def test_the_file_is_namespaced_so_day_23_can_load_it_alongside():
    text = policy()
    assert "TrueMargin::Agent" in text and "@id(\"payments-no-agent\")" in text
    assert cedarpy.validate_policies(text + "\n" + text.replace("@id(\"", "@id(\"copy-"), schema()).validation_passed
