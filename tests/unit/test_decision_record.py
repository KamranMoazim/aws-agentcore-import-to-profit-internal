"""Day 22: decision records chain by hash, so a changed or missing record shows."""
from datetime import datetime, timezone

from hypothesis import given, strategies as st

from truemargin.triage import decision_record as dr

AT = datetime(2026, 10, 9, 15, 0, tzinfo=timezone.utc)


def body(n: int) -> dict:
    return {"kind": "proposal", "exceptionId": n, "resolution": "accepted_variance",
            "details": {"amount_minor": 11000 + n, "currency": "USD"}, "evidence": ["variance:3"], "at": AT}


def chain(n: int) -> list[dict]:
    out, prev = [], dr.GENESIS
    for i in range(n):
        b = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in body(i).items()}
        row = {"exception_id": i, "kind": "proposal", "actor": "agent:triage", "actor_kind": "agent",
               "evidence": ["variance:3"], "prev_hash": prev, "body": b}
        row["hash"] = dr.chain_hash(prev, dr.sealed_row(row))
        out.append(row)
        prev = row["hash"]
    return out


def test_canonical_bytes_do_not_depend_on_key_order_or_spacing():
    a = dr.canonical({"b": 1, "a": {"y": "ü", "x": [2, 1]}})
    assert a == '{"a":{"x":[2,1],"y":"ü"},"b":1}'.encode()
    assert dr.canonical({"at": AT}) == b'{"at":"2026-10-09T15:00:00+00:00"}'


def test_a_hash_covers_the_body_and_the_record_before():
    h = dr.chain_hash(dr.GENESIS, body(1))
    assert len(h) == 64 and h == dr.chain_hash(dr.GENESIS, body(1))
    assert h != dr.chain_hash("1" * 64, body(1))
    assert h != dr.chain_hash(dr.GENESIS, body(2))


def test_an_intact_chain_verifies():
    assert dr.first_break(chain(5)) is None
    assert dr.first_break([]) is None


def test_a_changed_amount_breaks_the_chain_at_that_record():
    c = chain(5)
    c[2]["body"]["details"]["amount_minor"] = 1
    assert dr.first_break(c) == 2


def test_a_removed_record_breaks_the_chain_where_it_was():
    c = chain(5)
    del c[1]
    assert dr.first_break(c) == 1


def test_a_record_rewritten_with_a_fresh_hash_still_breaks_the_next_link():
    c = chain(4)
    c[1]["body"]["resolution"] = "debit_note"
    c[1]["hash"] = dr.chain_hash(c[1]["prev_hash"], dr.sealed_row(c[1]))
    assert dr.first_break(c) == 2


def test_the_columns_beside_the_body_are_in_the_hash_too():
    for col, val in (("exception_id", 99), ("kind", "approval"), ("actor", "user:ana@example.com"),
                     ("actor_kind", "person"), ("evidence", [])):
        c = chain(3)
        c[1][col] = val
        assert dr.first_break(c) == 1, col
    c = chain(3)
    c[1]["evidence"] = ["variance:3", "variance:3"]          # order and repeats don't change what was cited
    assert dr.first_break(c) is None


@given(st.integers(min_value=1, max_value=12), st.data())
def test_any_single_change_is_found_at_or_before_the_changed_record(n, data):
    c = chain(n)
    i = data.draw(st.integers(min_value=0, max_value=n - 1))
    c[i]["body"]["exceptionId"] = -1
    assert dr.first_break(c) == i


def test_a_proposal_body_records_what_the_agent_saw_and_said():
    b = dr.proposal_body(exception={"id": 7, "type": "match.quantity_short", "status": "open"},
                         resolution="debit_note", details={"amount_minor": 11000}, reasoning="  Five lamps short.  ",
                         evidence=["variance:3", "match:9", "variance:3"], actor="agent:triage",
                         model_id="us.anthropic.claude-sonnet-5", at=AT)
    assert b["evidence"] == ["match:9", "variance:3"]
    assert (b["reasoning"], b["exceptionType"], b["model"]) == ("Five lamps short.", "match.quantity_short",
                                                                "us.anthropic.claude-sonnet-5")
