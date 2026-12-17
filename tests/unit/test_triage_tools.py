"""Day 22: the triage agent's six tools are defined once, for the Gateway and the Lambdas."""
import pytest

from truemargin.exceptions import taxonomy
from truemargin.triage import tools


def test_five_tools_read_and_one_proposes():
    assert tools.READ_TOOLS == ("get_exception", "get_documents", "get_purchase_order", "get_shipment",
                                "get_supplier_history")
    # day 23 adds the one tool that settles, on its own target, behind the decision rights
    assert [t.name for t in tools.TOOLS if t.writes] == ["propose_resolution", "resolve_within_tolerance"]
    assert tools.BY_NAME["resolve_within_tolerance"].target == tools.RESOLVE_TARGET


def test_no_tool_pays_or_sends_and_only_the_decision_rights_tool_resolves():
    words = ("resolve_", "approve", "pay", "send", "email", "bank", "delete", "dismiss")
    assert [t.name for t in tools.TOOLS if any(w in t.name for w in words)] == ["resolve_within_tolerance"]


def test_each_gateway_target_carries_only_its_own_tools():
    read = tools.gateway_tools(tools.READ_TARGET)
    propose = tools.gateway_tools(tools.PROPOSE_TARGET)
    assert [t["name"] for t in read] == list(tools.READ_TOOLS)
    assert [t["name"] for t in propose] == ["propose_resolution"]
    p = propose[0]["inputSchema"]
    assert p["required"] == ["exception_id", "resolution", "reasoning", "evidence"]
    assert p["properties"]["evidence"] == {"type": "array", "items": {"type": "string"},
                                           "description": p["properties"]["evidence"]["description"]}
    assert "Memory notes are never evidence" in propose[0]["description"]


def test_the_lambda_learns_the_tool_from_the_gateway_name():
    assert tools.tool_name("triage-read___get_shipment") == "get_shipment"
    assert tools.tool_name("get_shipment") == "get_shipment"
    with pytest.raises(KeyError):
        tools.tool_name("triage-read___pay_supplier")


def test_arguments_are_checked_against_the_definition():
    assert tools.validate_args("get_exception", {"exception_id": "12", "extra": 1}) == {"exception_id": 12}
    with pytest.raises(ValueError, match="needs exception_id"):
        tools.validate_args("get_exception", {})
    with pytest.raises(ValueError, match="must be integer"):
        tools.validate_args("get_exception", {"exception_id": True})
    with pytest.raises(ValueError, match="must be array"):
        tools.validate_args("propose_resolution", {"exception_id": 1, "resolution": "x", "reasoning": "y",
                                                   "evidence": "document:5"})


@pytest.mark.parametrize("ref,parsed", [
    ("document:5", ("document", "5")), ("po_line:PO-1042/2", ("po_line", "PO-1042/2")),
    ("field:7/invoice.total", ("field", "7/invoice.total")), ("shipment:SHP-1042", ("shipment", "SHP-1042")),
])
def test_refs_name_a_kind_and_a_key(ref, parsed):
    assert tools.parse_ref(ref) == parsed


@pytest.mark.parametrize("ref,why", [
    ("memory:supplier-FSLY/1", "leads, not evidence"), ("bank_account:1", "unknown kind"),
    ("document 5", "not a ref"), ("", "not a ref"), ("document:5; DROP TABLE", "not a ref"),
])
def test_bad_refs_are_refused(ref, why):
    with pytest.raises(ValueError, match=why):
        tools.parse_ref(ref)


def test_an_agent_cannot_propose_what_only_a_person_or_the_matcher_records():
    assert set(tools.NOT_PROPOSABLE) == {"verified_by_callback", "cleared_by_rematch"}
    assert set(tools.NOT_PROPOSABLE) <= set(taxonomy.RESOLUTIONS)
