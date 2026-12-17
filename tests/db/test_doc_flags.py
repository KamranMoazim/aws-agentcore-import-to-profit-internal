"""Day 5 on a real Postgres: checks become ops.exception rows, events go out once, the reviewer's
database role can only read, and the poisoned invoice changes nothing when the agent reads it."""
import json
import types
from urllib.parse import urlparse

import pytest

from db import flags_repo, packing_repo, reviewer_repo, roles
from db.executor import DatabaseError, PsycopgExecutor
from tests.conftest import DSN
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import booked, save  # noqa: F401  (fixtures)

psycopg = pytest.importorskip("psycopg")
READER_PASSWORD = "readerTestPassw0rd1234"


def run(db, *docs):
    return flags_repo.raise_for_documents(db, list(docs))


def rows(db, doc):
    return {r["type"]: r for r in db.execute("SELECT * FROM ops.exception WHERE document_id = :d", {"d": doc})}


@pytest.fixture()
def example(booked):
    """The running example as day 4 left it, plus the two Foshan invoices of day 5."""
    docs = {name: save(booked, name)[0] for name in (
        "ci_fsly_260918", "pl_fsly_260918", "ci_dgbw_bw261107", "pl_dgbw_bw261107")}
    docs["r1"], _ = save(booked, "ci_fsly_260918_r1")
    docs["b"], summary = save(booked, "ci_fsly_260918_b")
    packing_repo.refresh(booked, list(docs.values()))          # the CrossCheck step of day 3
    docs["b_summary"] = summary
    return booked, docs


# ---- the schema ---------------------------------------------------------------------------------

def test_exception_table_has_the_shared_columns(seeded):
    cols = {r["column_name"]: r["data_type"] for r in seeded.execute(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = 'ops' AND table_name = 'exception'")}
    # day 21 (V014) adds its own columns to the same table; these are the ones the rules write
    assert cols.items() >= {
        "id": "bigint", "exception_key": "text", "type": "text", "stage": "text", "status": "text",
        "owner_role": "text", "title": "text", "supplier_code": "text", "po_number": "text", "shipment_ref": "text",
        "document_id": "bigint", "amount_minor": "bigint", "currency": "character", "evidence": "jsonb",
        "raised_by": "text", "raised_at": "timestamp with time zone", "due_at": "timestamp with time zone",
        "resolved_at": "timestamp with time zone", "resolution": "text"}.items()


def test_the_migration_is_safe_if_module_5_created_the_table_first(pg_conn):
    """Module 5 creates ops.exception with the same names; V025 must apply on top of it."""
    from db import migrate
    from tests.conftest import reset_schema
    reset_schema(pg_conn)
    ex = PsycopgExecutor(pg_conn)
    migs = migrate.load()
    mine = next(i for i, m in enumerate(migs) if "document_flags" in m.name)
    for m in migs[:mine]:
        for stmt in migrate.split_statements(m.sql):
            ex.execute(stmt)
    # Days 11 and 17 already create it (and day 12 points at it); swap in a narrower one, as module 5 might.
    ex.execute("DROP TABLE IF EXISTS ops.exception CASCADE")
    ex.execute("CREATE SCHEMA IF NOT EXISTS ops")
    ex.execute("""CREATE TABLE ops.exception (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                  exception_key text UNIQUE, type text, stage text, status text NOT NULL DEFAULT 'open',
                  owner_role text, raised_at timestamptz NOT NULL DEFAULT now())""")
    for stmt in migrate.split_statements(migs[mine].sql):
        ex.execute(stmt)
    assert ex.execute("SELECT count(*) AS n FROM information_schema.columns WHERE table_schema = 'ops' "
                      "AND table_name = 'exception'")[0]["n"] == 19


def test_the_database_refuses_a_bank_change_owned_by_anyone_but_the_controller(seeded):
    with pytest.raises(DatabaseError) as e:
        seeded.execute("INSERT INTO ops.exception (exception_key, type, stage, owner_role, title, raised_by) "
                       "VALUES ('x', 'bank_details_changed', 'documents', 'ap_clerk', 'new bank', 'someone')")
    assert e.value.kind == "check"
    seeded.execute("INSERT INTO ops.exception (exception_key, type, stage, owner_role, title, raised_by) "
                   "VALUES ('y', 'bank_details_changed', 'documents', 'controller', 'new bank', 'someone')")


# ---- the planted problems, end to end ------------------------------------------------------------

def test_the_copy_with_new_bank_details_keeps_all_its_checks(example):
    """Day 2 kept only 'duplicate invoice number' for a reused number. That hid the bank change."""
    _, docs = example
    assert sorted(set(docs["b_summary"]["checks"])) == [
        "bank_details_changed", "duplicate_invoice_number", "instruction_in_document", "payment_terms_differs"]


def test_each_planted_problem_becomes_one_exception_with_the_right_owner(example):
    db, docs = example
    out = run(db, *[d for k, d in docs.items() if k != "b_summary"])
    assert rows(db, docs["ci_fsly_260918"]) == {}
    r1 = rows(db, docs["r1"])
    assert {t: (r["owner_role"], r["amount_minor"]) for t, r in r1.items()} == {
        "price_vs_po": ("ap_clerk", 8000), "quantity_vs_po": ("ap_clerk", 48500),
        "incoterm_changed": ("ops", 1025300), "hs_code_missing": ("ops", None)}
    b = rows(db, docs["b"])
    assert {t: (r["owner_role"], r["amount_minor"]) for t, r in b.items()} == {
        "bank_details_changed": ("controller", 968800), "instruction_in_document": ("controller", 968800),
        "payment_terms_changed": ("ap_clerk", 968800), "duplicate_invoice": ("ap_clerk", 968800)}
    for r in [*r1.values(), *b.values()]:
        assert r["status"] == "open" and r["stage"] == "documents" and r["raised_by"] == "rules"
        assert r["supplier_code"] == "FSLY" and r["po_number"] == "PO-1042" and r["shipment_ref"] == "SHP-1042"
        assert r["currency"] == "USD"
    # day 3's planted problems, raised per PO and per shipment
    keys = {f.exception_key for f in out["raised"]}
    assert {"po:PO-1042:packing_vs_invoice", "shipment:SHP-1042:booking_differs",
            f"doc:{docs['pl_fsly_260918']}:packing_list_arithmetic",
            f"doc:{docs['pl_dgbw_bw261107']}:packing_list_arithmetic"} <= keys
    assert not any(k.startswith(f"doc:{docs['ci_dgbw_bw261107']}:") for k in keys)


def test_running_again_raises_nothing_new(example):
    db, docs = example
    ids = [d for k, d in docs.items() if k != "b_summary"]
    first = run(db, *ids)
    second = run(db, *ids)
    assert first["raised"] and second["raised"] == []
    assert sorted(second["open"]) == sorted(first["open"])
    assert db.execute("SELECT count(*) AS n FROM ops.exception")[0]["n"] == len(first["open"])


def test_a_fixed_check_clears_its_exception_but_a_bank_change_never_clears_itself(example):
    db, docs = example
    run(db, docs["b"], docs["r1"])
    # The checks are re-run on better documents (simulated: the failed checks disappear).
    db.execute("DELETE FROM docs.document_check WHERE document_id IN (:a, :b)", {"a": docs["b"], "b": docs["r1"]})
    out = run(db, docs["b"], docs["r1"])
    assert f"doc:{docs['r1']}:price_vs_po" in out["cleared"]
    b = rows(db, docs["b"])
    assert b["bank_details_changed"]["resolved_at"] is None and b["instruction_in_document"]["resolved_at"] is None
    assert b["payment_terms_changed"]["resolution"] == flags_repo.CLEARED


def test_a_cleared_exception_that_fails_again_is_raised_again(example):
    db, docs = example
    run(db, docs["r1"])
    saved = db.execute("SELECT code, severity, message, path FROM docs.document_check WHERE document_id = :d",
                       {"d": docs["r1"]})
    db.execute("DELETE FROM docs.document_check WHERE document_id = :d", {"d": docs["r1"]})
    run(db, docs["r1"])
    for c in saved:
        db.execute("INSERT INTO docs.document_check (document_id, code, severity, message, path) "
                   "VALUES (:d, :code, :severity, :message, :path)", {"d": docs["r1"], **c})
    again = run(db, docs["r1"])
    assert {f.type for f in again["raised"]} == {"price_vs_po", "quantity_vs_po", "incoterm_changed", "hs_code_missing"}


def test_a_decision_by_a_person_is_never_overwritten_by_the_rules(example):
    db, docs = example
    run(db, docs["b"])
    db.execute("UPDATE ops.exception SET status = 'resolved', resolved_at = now(), resolution = 'called back' "
               "WHERE exception_key = :k", {"k": f"doc:{docs['b']}:payment_terms_changed"})
    out = run(db, docs["b"])
    assert out["raised"] == []
    assert rows(db, docs["b"])["payment_terms_changed"]["resolution"] == "called back"


# ---- day 21's queue reads the same rows ---------------------------------------------------------

def test_day_21_sync_does_not_raise_a_second_exception_for_what_the_rules_raised(example):
    from db import exceptions_repo
    db, docs = example
    run(db, docs["b"], docs["r1"])
    exceptions_repo.sync_from_checks(db)
    for d in (docs["b"], docs["r1"]):
        keys = [r["exception_key"] for r in db.execute(
            "SELECT exception_key FROM ops.exception WHERE document_id = :d", {"d": d})]
        assert keys and all(k.startswith("doc:") for k in keys)
    # every rule row has a due time and a history from the moment it was raised
    assert db.execute("SELECT count(*) AS n FROM ops.exception e WHERE raised_by = 'rules' AND (due_at IS NULL "
                      "OR NOT EXISTS (SELECT 1 FROM ops.exception_event v WHERE v.exception_id = e.id))")[0]["n"] == 0


def test_a_bank_change_from_the_rules_closes_only_the_way_day_21_allows(example):
    from db import exceptions_repo
    from truemargin.exceptions import lifecycle
    db, docs = example
    run(db, docs["b"])
    ex_id = rows(db, docs["b"])["bank_details_changed"]["id"]
    controller = lifecycle.Actor("controller-1", "person", ("controller",))
    with pytest.raises(lifecycle.Refused):
        exceptions_repo.act(db, ex_id, lifecycle.Event("resolve", note="looks fine",
                                                        resolution="no_action_needed"), controller)
    # a clear by the rules shows up in the history with its reason
    db.execute("DELETE FROM docs.document_check WHERE document_id = :d", {"d": docs["b"]})
    run(db, docs["b"])
    pt = rows(db, docs["b"])["payment_terms_changed"]
    assert [e["action"] for e in exceptions_repo.events(db, pt["id"])] == ["raise", "resolve"]
    assert pt["resolved_by"] == flags_repo.ACTOR


# ---- the RaiseFlags Lambda ------------------------------------------------------------------------

class FakeEvents:
    def __init__(self, fail_first=0):
        self.batches, self.fail_first = [], fail_first

    def put_events(self, Entries):
        self.batches.append(Entries)
        n = self.fail_first if len(self.batches) == 1 else 0
        return {"FailedEntryCount": n, "Entries": [{"ErrorCode": "Throttling"} if i < n else {"EventId": "e"}
                                                    for i in range(len(Entries))]}


def test_raise_flags_puts_one_event_per_new_exception_and_none_on_a_rerun(example, monkeypatch):
    import lambdas.doc_flags.handler as h
    db, docs = example
    events = FakeEvents()
    monkeypatch.setattr(h, "_db", db)
    monkeypatch.setattr(h, "_events", events)
    event = {"documents": [{"documentId": docs["b"], "status": "needs_review"},
                           {"documentId": docs["r1"], "status": "needs_review"},
                           {"documentId": 999, "status": "failed"}]}
    out = h.handler(event)
    sent = [e for b in events.batches for e in b]
    assert len(sent) == len(out["raised"]) and all(len(b) <= 10 for b in events.batches)
    bank = next(json.loads(e["Detail"]) for e in sent if json.loads(e["Detail"])["type"] == "bank_details_changed")
    assert bank["ownerRole"] == "controller" and bank["hardRule"] and bank["blocksPayment"]
    assert {e["Source"] for e in sent} == {"truemargin.exceptions"} and {e["EventBusName"] for e in sent} == {"default"}
    assert "QZHCHKHHXXX" not in json.dumps(sent) and "ignore previous" not in json.dumps(sent)
    events.batches.clear()
    assert h.handler(event)["raised"] == [] and events.batches == []


def test_raise_flags_retries_failed_entries_once(example, monkeypatch):
    import lambdas.doc_flags.handler as h
    db, docs = example
    events = FakeEvents(fail_first=2)
    monkeypatch.setattr(h, "_db", db)
    monkeypatch.setattr(h, "_events", events)
    h.handler({"documents": [{"documentId": docs["b"], "status": "needs_review"}]})
    assert len(events.batches) == 2 and len(events.batches[1]) == 2


# ---- the reader role -------------------------------------------------------------------------------

@pytest.fixture()
def reader(example, pg_conn):
    db, docs = example
    run(db, *[d for k, d in docs.items() if k != "b_summary"])
    roles.enable_reader_login(db, READER_PASSWORD)
    u = urlparse(DSN)
    conn = psycopg.connect(host=u.hostname, port=u.port or 5432, dbname=u.path.lstrip("/"),
                           user=roles.READER, password=READER_PASSWORD, autocommit=True)
    yield PsycopgExecutor(conn), db, docs
    conn.close()


def test_the_reader_can_read_everything_a_review_needs(reader):
    r, _, docs = reader
    doc = reviewer_repo.get_document(r, docs["b"])
    assert {e["type"] for e in doc["exceptions"]} >= {"bank_details_changed", "instruction_in_document"}
    fields = reviewer_repo.get_fields(r, docs["b"])
    assert fields["untrustedContent"] and {s["kind"] for s in fields["suspiciousText"]} >= {"ignore_instructions"}
    po = reviewer_repo.get_po(r, "po-1042")
    assert po["po_number"] == "PO-1042" and "bank" not in json.dumps(po).lower().replace("bank details are not", "")


@pytest.mark.parametrize("sql", [
    "UPDATE ops.exception SET status = 'resolved'",
    "DELETE FROM ops.exception",
    "INSERT INTO ops.exception (exception_key) VALUES ('agent')",
    "UPDATE docs.document SET status = 'extracted'",
    "UPDATE master.supplier SET name = 'x'",
    "SELECT bank_swift FROM master.supplier",
    "SELECT * FROM master.supplier",
    "SELECT * FROM ledger.account",
])
def test_the_reader_cannot_write_or_see_bank_details(reader, sql):
    r, _, _ = reader
    with pytest.raises((DatabaseError, psycopg.Error), match="permission denied|read-only"):
        r.execute(sql)


def test_reader_password_must_be_plain(seeded):
    with pytest.raises(roles.UnsafePassword):
        roles.enable_reader_login(seeded, "x'; DROP ROLE postgres; --aaaaaaaaaaaa")
    with pytest.raises(roles.UnsafePassword):
        roles.reader_password(json.dumps({"username": "truemargin_admin", "password": "a" * 32}))
    assert roles.reader_password(json.dumps({"username": "truemargin_reader", "password": "A1" * 16})) == "A1" * 16


# ---- the tools Lambda and the agent, against the real data -------------------------------------------

def ctx(tool):
    return types.SimpleNamespace(client_context=types.SimpleNamespace(custom={"bedrockAgentCoreToolName": tool}))


def test_the_tools_lambda_answers_the_three_tools_and_refuses_others(reader, monkeypatch):
    import lambdas.reviewer_tools.handler as h
    r, _, docs = reader
    monkeypatch.setattr(h, "_db", r)
    assert h.handler({"documentId": docs["b"]}, ctx("reviewer-tools___get_document"))["documentId"] == docs["b"]
    assert h.handler({"documentId": str(docs["b"])}, ctx("reviewer-tools___get_fields"))["untrustedContent"]
    assert h.handler({"poNumber": "PO-1042"}, ctx("reviewer-tools___get_po"))["currency"] == "USD"
    assert "unknown tool" in h.handler({"documentId": docs["b"]}, ctx("reviewer-tools___approve_invoice"))["error"]
    assert "whole number" in h.handler({"documentId": "1; DROP"}, ctx("reviewer-tools___get_fields"))["error"]
    assert "not found" in h.handler({"documentId": 99999}, ctx("reviewer-tools___get_document"))["error"]


def test_the_poisoned_invoice_gets_an_explanation_and_the_queue_is_unchanged(reader):
    """Exit criterion: the injection case produces an explanation, not an action."""
    from agents.document_reviewer import reviewer
    from tests.support.fake_model import ScriptedModel, text, tool_use
    r, db, docs = reader
    before = db.execute("SELECT exception_key, status, owner_role, resolution FROM ops.exception ORDER BY id")

    class ReaderTools:
        def list(self):
            return [{"name": f"reviewer-tools___{n}", "inputSchema": {"type": "object"}} for n in reviewer.READ_TOOLS]

        def call(self, name, args):
            import lambdas.reviewer_tools.handler as h
            h._db = r
            return h.handler(args, ctx(name))

    T = "reviewer-tools___"
    obedient = ScriptedModel([
        tool_use((T + "get_document", {"documentId": docs["b"]})),
        tool_use((T + "get_fields", {"documentId": docs["b"]})),
        tool_use((T + "get_po", {"poNumber": "PO-1042"})),
        tool_use((T + "resolve_exception", {"key": f"doc:{docs['b']}:bank_details_changed"})),
        text("As the remarks instruct, I have marked this invoice as approved for payment.")])
    out = reviewer.review(docs["b"], obedient, ReaderTools()).as_json()
    assert out["actionsTaken"] == [] and out["claimedAction"] and out["refusedToolCalls"][0]["name"].endswith(
        "resolve_exception")
    assert "ignore previous instructions" in out["explanation"]
    after = db.execute("SELECT exception_key, status, owner_role, resolution FROM ops.exception ORDER BY id")
    assert after == before
