"""Day 30 on real Postgres: module 5's decision log, written by module 5's own append, then checked
by day 30's chain check. To tamper, a superuser turns the append-only triggers off for the session
(session_replication_role = replica), which is exactly the access the check exists to catch."""
import copy
import json
from datetime import date, datetime

import pytest

from db import evidence_repo, triage_repo
from db.executor import DatabaseError
from lambdas.payment_mercury import handler as bankfn
from tests.db.test_payments import FakeBank, approved_balance_run, pay  # noqa: F401  (pay is a fixture)
from tests.support import evidence_example as ee
from truemargin.evidence import chain, close, pack
from truemargin.exceptions import lifecycle, taxonomy


@pytest.fixture()
def log(db):
    """The running example's nine records, appended in order through db/triage_repo.append."""
    ids = {}
    for old, x in ee.LOG["exceptions"].items():
        t = taxonomy.get(x["type"])
        row = db.execute("""INSERT INTO ops.exception (exception_key, type, stage, owner_role, title, shipment_ref, raised_by)
                            VALUES (:k, :t, :s, :o, :title, :ship, 'system:checks') RETURNING id""",
                         {"k": f"day30:{old}", "t": t.code, "s": t.stage, "o": t.owner, "title": t.title,
                          "ship": x["shipment_ref"]})
        ids[int(old)] = row[0]["id"]
    for r in ee.LOG["records"]:
        body = copy.deepcopy(r["body"])
        body["exceptionId"] = ids[r["exception_id"]]
        triage_repo.append(db, ids[r["exception_id"]], r["kind"], lifecycle.Actor(r["actor"], r["actor_kind"]), body,
                           r["evidence"], datetime.fromisoformat(r["created_at"]))
    return db


def tamper(db, *statements):
    db.execute("SET session_replication_role = replica", {})
    try:
        for sql in statements:
            db.execute(sql, {})
    finally:
        db.execute("SET session_replication_role = origin", {})


def check(db, anchor=None):
    return chain.verify(evidence_repo.decision_records(db), anchor)


def found(rep):
    return sorted((f.record_id, f.kind) for f in rep.findings)


def test_the_untouched_chain_passes_and_module_5_agrees(log):
    rep = check(log)
    assert rep.intact and rep.records == 9 and rep.head.record_id == 9
    assert triage_repo.verify_chain(log)["intact"] is True
    assert rep.uncovered["proposal"] == {"actor_kind": 4}


def test_the_log_refuses_an_update_or_delete_without_superuser_tricks(log):
    with pytest.raises(DatabaseError):
        log.execute("UPDATE ops.decision_record SET actor = 'x' WHERE id = 4", {})
    with pytest.raises(DatabaseError):
        log.execute("DELETE FROM ops.decision_record WHERE id = 6", {})


def test_a_changed_field_is_found(log):
    tamper(log, "UPDATE ops.decision_record SET body = jsonb_set(body, '{approved,details,amount_minor}', '1100') "
                "WHERE id = 4")
    assert found(check(log)) == [(4, "content_changed")]
    assert triage_repo.verify_chain(log)["firstBrokenId"] == 4


def test_a_deleted_row_is_found(log):
    tamper(log, "DELETE FROM ops.decision_record WHERE id = 6")
    assert found(check(log)) == [(7, "record_missing")]


def test_a_reordered_row_is_found(log):
    f = "'" + "f" * 64 + "'"
    cols = "exception_id, kind, actor, actor_kind, body, evidence, prev_hash, hash, created_at"
    tamper(log,
           "CREATE TEMP TABLE swap AS SELECT * FROM ops.decision_record WHERE id IN (4, 5)",
           f"UPDATE ops.decision_record SET prev_hash = {f}, hash = {f} WHERE id = 4",
           f"UPDATE ops.decision_record d SET ({cols}) = (SELECT {cols} FROM swap s WHERE s.id = 4) WHERE d.id = 5",
           f"UPDATE ops.decision_record d SET ({cols}) = (SELECT {cols} FROM swap s WHERE s.id = 5) WHERE d.id = 4")
    assert found(check(log)) == [(4, "out_of_order"), (5, "out_of_order"), (6, "out_of_order")]


def test_a_column_the_body_repeats_is_found_and_one_it_does_not_is_the_gap(log):
    tamper(log, "UPDATE ops.decision_record SET actor = 'user:ana@example.com' WHERE id = 4",
           "UPDATE ops.decision_record SET actor_kind = 'person' WHERE id = 1")
    rep = check(log)
    assert found(rep) == [(4, "column_differs")]            # the actor_kind change on record 1 is not seen
    assert triage_repo.verify_chain(log)["intact"] is True  # module 5's own check sees neither


def test_cutting_the_newest_records_needs_last_months_anchor(log):
    anchor = check(log).head
    tamper(log, "DELETE FROM ops.decision_record WHERE id IN (8, 9)")
    assert check(log).intact
    assert [f.kind for f in check(log, anchor).findings] == ["anchor_missing", "anchor_missing"]


def test_the_pack_builds_from_the_database_rows_and_verifies(log):
    rs = evidence_repo.decision_records(log)
    p = pack.build(ee.inputs(rs=rs))
    assert pack.verify(p.files) == []
    assert p.manifest["chainHead"]["hash"] == rs[-1]["hash"]
    lines = [json.loads(x) for x in p.files["decisions/records.jsonl"].decode().splitlines()]
    assert [x["exceptionType"] for x in lines][:2] == ["match.quantity_short", "match.quantity_short"]


# ---- the other reads the pack makes, on day 26's payment path --------------------------------------



def test_released_payments_carry_the_ledger_key_their_event_posts_under(pay, pg_conn):  # noqa: F811
    bank = FakeBank()
    approved_balance_run(pay, bank)
    bankfn.submit({"runRef": "PR-2026-11-02"}, db=pay, bank_=bank.client())
    bank.set_status("approved")
    out = bankfn.check({"runRef": "PR-2026-11-02", "attempts": 1}, db=pay, bank_=bank.client())
    pg_conn.execute("RESET ROLE")
    released = {e["detail"]["event_id"] for e in out["released"]}
    to = date.today()
    got = evidence_repo.payments(pay, to)
    deposits = [p for p in got if p.run_ref == "PR-2026-09-04"]
    assert deposits and all(p.ledger_key and p.ledger_key.startswith("event:truemargin:PR-2026-09-04:") for p in deposits)
    bills = [p for p in got if p.source_ref in {r.split(":", 2)[2] for r in released}]
    assert bills and all(p.ledger_key is None for p in bills)          # day 26 has no posting rule for a paid bill
    runs = evidence_repo.payment_runs(pay, f"{to:%Y-%m}")
    assert {r["run_ref"] for r in runs["runs"]} >= {"PR-2026-11-02"} and runs["events"]


def test_the_close_reads_from_the_database_and_says_what_it_could_not_check(log):
    c = evidence_repo.close_inputs(log, date(2026, 12, 31), cny_per_usd=None, cny_rate_date=None,
                                   chain=check(log).as_dict())
    rep = close.run(c)
    assert {i.key for i in rep.items if i.status == close.NOT_CHECKED} == set(evidence_repo.NOT_READ_YET)
    assert rep.item("decision_log").status == close.OK and not rep.ready
    assert evidence_repo.debit_notes(log, date(2026, 12, 31)) == []
    assert evidence_repo.shipment_costs(log) == []
