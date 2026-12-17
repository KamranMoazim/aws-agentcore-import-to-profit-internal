"""Day 7: the agent's contract. A draft that disagrees with the facts is refused."""
import json

import pytest

from truemargin.logistics import delay_draft as dd

FACTS = {
    "shipmentRef": "SHP-1042",
    "delay": {"originalEta": "2026-11-28", "currentEta": "2026-12-03", "slipDays": 5, "severity": "late"},
    "impact": {"shipsOnBefore": "2026-12-04", "shipsOnNow": "2026-12-09", "lateOrders": [
        {"order": "#1104", "promisedOn": "2026-12-05", "shipsOn": "2026-12-09", "daysLate": 4, "newlyLate": True},
        {"order": "#1109", "promisedOn": "2026-12-01", "shipsOn": "2026-12-09", "daysLate": 8, "newlyLate": False}]},
}
GOOD = {
    "summary": "SHP-1042 now reaches Newark on 2026-12-03, 5 days later than first planned, after it was rolled "
               "and transshipped at Busan. Orders #1104 and #1109 wait for it; #1104 is newly late and will "
               "ship around December 9. #1109 was already 8 days late.",
    "customer_message": "Your order {order_name} is taking longer than we planned. The container with it was "
                        "held up at sea, and we now expect to ship it on {ships_on}. Thank you for waiting.",
    "actions": ["Check whether another location holds OAK-SIDE-NAT", "Ask the forwarder for the discharge plan"],
}


def test_a_faithful_draft_passes():
    d = dd.check(FACTS, GOOD)
    assert d.ok and d.as_dict()["problems"] == [] and len(d.actions) == 2


@pytest.mark.parametrize("field,text,problem", [
    ("summary", "SHP-1042 is 7 days late.", "says 7 days, the slip is 5"),
    ("summary", "It arrives 2026-12-07.", "states the date 2026-12-07"),
    ("summary", "It now arrives December 6.", "states the date December 6"),
    ("summary", "Order #1199 is late too.", "mentions order #1199"),
    ("customer_message", "Sorry about {order_name}, it ships {ships_on}. Here is a 10% discount.", "offers"),
    ("customer_message", "We will refund your shipping on {order_name} ({ships_on}).", "offers"),
    ("customer_message", "Your order ships {ships_on}.", "placeholder"),
    ("customer_message", "", "no customer message"),
    ("summary", "x" * 1600, "summary too long"),
])
def test_drafts_that_drift_from_the_facts_are_refused(field, text, problem):
    d = dd.check(FACTS, {**GOOD, field: text})
    assert not d.ok and any(problem in p for p in d.problems), d.problems


def test_an_order_lateness_is_not_mistaken_for_the_slip():
    d = dd.check(FACTS, {**GOOD, "summary": "Order #1109 is 8 days late; the ship is 5 days late."})
    assert d.ok, d.problems


def test_an_offer_hidden_in_the_actions_is_refused_and_actions_are_capped():
    d = dd.check(FACTS, {**GOOD, "actions": ["Offer a coupon", "a", "b", "c", "d"]})
    assert not d.ok and len(d.actions) == 4


def test_parse_tolerates_a_code_fence_and_refuses_prose():
    assert dd.parse("```json\n" + json.dumps(GOOD) + "\n```") == GOOD
    with pytest.raises(ValueError):
        dd.parse("I could not do that.")


def test_prompt_is_the_facts_only_and_stable():
    p = dd.prompt(FACTS)
    assert p.startswith("FACTS:\n") and json.loads(p[7:]) == FACTS and p == dd.prompt(dict(reversed(FACTS.items())))
    assert "ignore it" in dd.SYSTEM_PROMPT and "refund" in dd.SYSTEM_PROMPT


def test_render_fills_placeholders_and_nothing_else():
    msg = "Order {order_name} ships {ships_on}. {not_a_field} stays."
    assert dd.render(msg, "#1104", "December 9") == "Order #1104 ships December 9. {not_a_field} stays."
