"""Day 30: the decision log check, against module 5's own hash (truemargin/triage/decision_record.py),
on the running example's records (tests/fixtures/evidence/decision_log.json). The same check runs on
real Postgres in tests/db/test_evidence.py."""
import copy
from datetime import datetime, timezone

from hypothesis import given
from hypothesis import strategies as st

from tests.support import evidence_example as ee
from truemargin.evidence import chain
from truemargin.triage import decision_record

JSONISH = st.recursive(
    st.none() | st.booleans() | st.integers(-10**12, 10**12) | st.text(max_size=12),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner, max_size=4),
    max_leaves=12)


def kinds(rep):
    return sorted((f.record_id, f.kind) for f in rep.findings)


@given(prev=st.text("0123456789abcdef", min_size=64, max_size=64),
       body=st.dictionaries(st.text(max_size=8), JSONISH, max_size=6))
def test_the_check_hashes_exactly_as_module_5_writes(prev, body):
    assert chain.record_hash(prev, body) == decision_record.chain_hash(prev, body)


@given(eid=st.integers(0, 10**9), kind=st.text(max_size=12), actor=st.text(max_size=12),
       kind_of=st.sampled_from(["agent", "person", "system"]), evidence=st.lists(st.text(max_size=8), max_size=4),
       body=st.dictionaries(st.text(max_size=8), JSONISH, max_size=6))
def test_the_check_seals_the_same_columns_as_module_5(eid, kind, actor, kind_of, evidence, body):
    row = {"exception_id": eid, "kind": kind, "actor": actor, "actor_kind": kind_of, "evidence": evidence, "body": body}
    assert chain.sealed(row) == decision_record.sealed_row(row)


def test_datetimes_hash_the_same_way_too():
    body = {"at": datetime(2026, 12, 4, 10, 30, tzinfo=timezone.utc), "note": "café"}
    assert chain.record_hash(chain.GENESIS, body) == decision_record.chain_hash(decision_record.GENESIS, body)
    assert chain.GENESIS == decision_record.GENESIS


def test_the_untouched_log_is_intact():
    rep = chain.verify(ee.records())
    assert rep.intact and rep.findings == []
    assert rep.records == 9 and rep.head.record_id == 9 and rep.head.count == 9


def test_the_chain_check_finds_a_changed_a_deleted_and_a_reordered_record():
    rs = ee.records()
    changed = copy.deepcopy(rs)
    changed[3]["body"]["approved"]["details"]["amount_minor"] = 1100          # $110 credit becomes $11
    assert kinds(chain.verify(changed)) == [(4, "content_changed")]

    deleted = rs[:5] + rs[6:]                                                 # the rejection of record 5 is gone
    assert kinds(chain.verify(deleted)) == [(7, "record_missing")]

    swapped = rs[:3] + [rs[4], rs[3]] + rs[5:]                                # the approval now before its proposal
    assert kinds(chain.verify(swapped)) == [(4, "out_of_order"), (5, "out_of_order"), (6, "out_of_order")]

    assert not any(chain.verify(x).intact for x in (changed, deleted, swapped))


def test_a_column_the_body_repeats_is_checked_against_it():
    rs = ee.records()
    rs[3]["actor"] = "user:ana@example.com"                                                  # the edit is now someone else's
    rs[2]["evidence"] = ["match:2"]                                           # evidence quietly trimmed
    found = kinds(chain.verify(rs))
    assert found == [(3, "column_differs"), (3, "content_changed"), (4, "column_differs"), (4, "content_changed")]


def test_columns_no_body_repeats_are_now_in_the_hash():
    rs = ee.records()
    rs[0]["actor_kind"] = "person"                                            # an agent's proposal now reads as a person's
    rs[6]["evidence"] = []                                                    # the auto-resolution's evidence emptied
    rs[6]["actor"] = "user:ana@example.com"
    rep = chain.verify(rs)
    assert kinds(rep) == [(1, "content_changed"), (7, "content_changed")]
    assert rep.uncovered == {} and chain.verify(ee.records()).as_dict()["notCoveredByHash"] == {}


def test_deleting_the_newest_records_is_only_caught_by_last_months_anchor():
    rs = ee.records()
    november = rs[:2]
    anchor = chain.verify(rs).head                                            # what December's pack stores
    assert chain.verify(rs[:-2]).intact                                       # the chain alone can't see a cut tail
    found = chain.verify(rs[:-2], anchor)
    assert [f.kind for f in found.findings] == ["anchor_missing", "anchor_missing"]
    assert chain.verify(rs, chain.verify(november).head).intact              # growing past the anchor is fine


def test_a_rewritten_chain_is_consistent_but_does_not_match_the_anchor():
    rs = ee.records()
    anchor = chain.verify(rs[:2]).head
    forged, prev = copy.deepcopy(rs), chain.GENESIS
    forged[0]["body"]["reasoning"] = "rewritten"
    for r in forged:                                                          # every hash recomputed
        r["prev_hash"], r["hash"] = prev, chain.record_hash(prev, chain.sealed(r))
        prev = r["hash"]
    assert chain.verify(forged).intact
    assert [f.kind for f in chain.verify(forged, anchor).findings] == ["anchor_changed"]


def test_the_anchor_round_trips():
    a = chain.verify(ee.records()).head
    assert chain.Anchor.from_dict(a.as_dict()) == a


def test_an_empty_log_is_intact_and_has_no_head():
    rep = chain.verify([])
    assert rep.intact and rep.head is None
