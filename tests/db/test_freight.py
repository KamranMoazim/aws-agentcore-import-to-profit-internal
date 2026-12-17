"""Day 9 on a real Postgres: SHP-1042's quote, the accrual when it's loaded, demurrage and
detention when the empty is back, and Bluewater's two bills read, compared and announced.

The container's journey is the day 6 recordings, delivered through the webhook Lambda; the
duty is day 8's, priced from the example rates. The events this produces are then posted
through day 17's rules, in place of the stand-in ones, to check the books read them."""
import json
from datetime import date
from decimal import Decimal

import pytest

from db import freight_repo, tracking_repo
from tests.conftest import load_json
from tests.db.test_delays import FakeEvents
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_duty import priced  # noqa: F401  (fixture)
from tests.db.test_packing import booked, register  # noqa: F401  (fixture)
from tests.db.test_tracking import BOX, FakeSfn, deliver, tracked  # noqa: F401  (fixture)
from truemargin import bda

pytest.importorskip("psycopg")

CLERK = "arn:aws:sts::123456789012:assumed-role/ops/kamran"
QUOTE = "BWF-Q-26-0915"


def api(db, route, body=None, who=CLERK, **params):
    import lambdas.freight_api.handler as h
    ev = {"routeKey": route, "pathParameters": params, "body": json.dumps(body) if body is not None else None,
          "requestContext": {"authorizer": {"iam": {"userArn": who}}} if who else {}}
    r = h.handler(ev, db=db)
    return r["statusCode"], json.loads(r["body"])


def store_quote(db, ref=QUOTE, **changes):
    body = {**load_json("example/freight_quote_bwf.json"), **changes}
    return api(db, "PUT /freight-quotes/{quoteRef}", body, quoteRef=ref)


def journey(db, c, upto=None):
    seq = load_json("terminal49/webhooks/sequence.json")
    sfn = FakeSfn()
    for name in seq["received_in_order"] + [seq["lfd"]]:
        deliver(db, sfn, name)
        if upto and name.startswith(upto):
            break
    return sfn


def loaded_event():
    return {"source": "truemargin.logistics", "detail-type": "ContainerLoaded",
            "detail": {"shipmentRef": "SHP-1042", "containerNumber": BOX, "milestone": "vessel_loaded",
                       "at": "2026-11-03T06:20:00+00:00", "implied": False}}


def accrual(db, event, events=None):
    import lambdas.freight_accrual.handler as h
    return h.handler(event, db=db, events=events or FakeEvents())


def closed_out(db, c):
    import lambdas.container_flow.handler as flow
    out = flow.handler({"action": "close_out", "containerId": c.id}, db=db, sfn=FakeSfn())
    return {"source": "truemargin.logistics", "detail-type": "ContainerClosedOut", "detail": out}


def save_bill(db, name="fwd_bwf_4471", **changes):
    doc = register(db, name + json.dumps(changes, sort_keys=True))
    result = load_json(f"bda/{name}.result.json")
    for path, value in changes.items():
        node = result["inference_result"]
        *head, leaf = path.split(".")
        for part in head:
            node = node[int(part)] if part.isdigit() else node[part]
        node[leaf] = value
    return doc, freight_repo.save_forwarder_bill_extraction(db, doc, bda.normalize(result))


def exceptions(db, kind="freight_vs_accrual"):
    return db.execute("SELECT exception_key, type, stage, owner_role, amount_minor, raised_by FROM ops.exception "
                      "WHERE type = :t ORDER BY exception_key", {"t": kind})


@pytest.fixture()
def journeyed(priced):
    db = priced
    store_quote(db)
    c = tracking_repo.containers(db, "SHP-1042")[0]
    journey(db, c)
    return db, c


@pytest.fixture()
def accrued(journeyed):
    db, c = journeyed
    events = FakeEvents()
    out = accrual(db, loaded_event(), events)
    assert out["events"] == ["Loaded On Board", "Costs Accrued"], out
    accrual(db, closed_out(db, c))
    return db, c, events


# ---- schema and the quote ------------------------------------------------------------------------

def test_migration_adds_the_day_9_tables(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables WHERE table_schema = 'logistics'")}
    assert {"logistics.freight_quote", "logistics.freight_bill", "logistics.cost_line",
            "logistics.cost_accrual"} <= tables


def test_a_quote_is_kept_with_who_stored_it_and_never_changed(booked):
    assert store_quote(booked) == (201, {"quoteRef": QUOTE, "stored": True, "storedBy": CLERK})
    assert store_quote(booked)[0] == 200                          # the same quote again: nothing changes
    status, body = store_quote(booked, lines=[{"code": "ocean_freight", "amount": "2500.00", "basis": "container"}])
    assert status == 400 and "new reference" in body["errors"][0]
    assert store_quote(booked, "BWF-Q-X", lane="Yantian to Newark")[0] == 400
    assert store_quote(booked, "BWF-Q-Y", lines=[{"code": "tea", "amount": "1", "basis": "container"}])[0] == 400
    assert api(booked, "PUT /freight-quotes/{quoteRef}", load_json("example/freight_quote_bwf.json"), who=None,
               quoteRef="BWF-Q-W")[0] == 403
    [row] = booked.execute("SELECT stored_by, lane, container_type FROM logistics.freight_quote")
    assert (row["stored_by"], row["lane"], row["container_type"]) == (CLERK, "CNYTN-USNWK", "40HC")


def test_the_estimate_is_the_valid_quote_and_a_new_one_supersedes_it(booked):
    assert api(booked, "POST /shipments/{shipmentRef}/freight-estimate", {}, shipmentRef="SHP-1042")[0] == 404
    store_quote(booked)
    status, est = api(booked, "POST /shipments/{shipmentRef}/freight-estimate", {}, shipmentRef="SHP-1042")
    assert status == 201 and est["quoteRef"] == QUOTE and est["total"] == "4200.00" and est["notes"] == []
    store_quote(booked, "BWF-Q-26-1001", validFrom="2026-10-01", validTo="2026-12-31",
                lines=[{"code": "ocean_freight", "amount": "2900.00", "basis": "container"}])
    _, newer = api(booked, "POST /shipments/{shipmentRef}/freight-estimate", {}, shipmentRef="SHP-1042")
    assert newer["quoteRef"] == "BWF-Q-26-1001" and newer["total"] == "2900.00"
    _, named = api(booked, "POST /shipments/{shipmentRef}/freight-estimate", {"quoteRef": QUOTE},
                   shipmentRef="SHP-1042")
    assert named["total"] == "4200.00"
    states = [r["state"] for r in booked.execute("SELECT state FROM logistics.cost_line ORDER BY id")]
    assert states.count("estimate") == 8 and states.count("superseded") == 9
    _, view = api(booked, "GET /shipments/{shipmentRef}/costs", shipmentRef="SHP-1042")
    assert view["estimate"] == "4200.00" and view["current"]["freight"] == "0.00"
    assert api(booked, "GET /shipments/{shipmentRef}/costs", shipmentRef="SHP-9999")[0] == 404


def test_the_database_keeps_the_cost_lines_honest(booked):
    s = booked.execute("SELECT id FROM logistics.shipment")[0]["id"]
    with pytest.raises(Exception, match="cost_line"):
        booked.execute("""INSERT INTO logistics.cost_line (shipment_id, state, kind, code, allocation, amount_minor,
                          source) VALUES (:s, 'replaced', 'freight', 'chassis', 'volume', 100, 'x')""", {"s": s})
    with pytest.raises(Exception, match="cost_line"):
        booked.execute("""INSERT INTO logistics.cost_line (shipment_id, state, kind, code, allocation, amount_minor,
                          source) VALUES (:s, 'accrued', 'duty', 'duty', 'exact', 100, 'x')""", {"s": s})


# ---- the accrual -------------------------------------------------------------------------------

def test_loading_accrues_freight_and_duty_once_and_announces_it(accrued):
    db, c, events = accrued
    kinds = [e["DetailType"] for e in events.put]
    assert kinds == ["Loaded On Board", "Costs Accrued"]
    lob, costs = (json.loads(e["Detail"]) for e in events.put)
    assert lob["event_id"] == "bl:BWFNYC2611087" and lob["on_board_date"] == "2026-11-03"
    assert [(p["po_number"], p["supplier_code"], p["currency"], p.get("deposit")) for p in lob["pos"]] == [
        ("PO-1042", "FSLY", "USD", "4152.00"), ("PO-1043", "DGBW", "CNY", "13290.00")]
    assert costs == {"event_id": "accrual:SHP-1042:departure", "shipment_ref": "SHP-1042",
                     "accrued_on": "2026-11-03", "freight": "4200.00", "duty": costs["duty"], "mpf": costs["mpf"],
                     "hmf": costs["hmf"]}
    assert Decimal(costs["duty"]) > 0 and Decimal(costs["mpf"]) > 0
    # the second box, a retry, the same event twice: the same two events, nothing more on the books
    again = FakeEvents()
    out = accrual(db, loaded_event(), again)
    assert out["accrued"] == 0 and [json.loads(e["Detail"]) for e in again.put] == [lob, costs]
    view = freight_repo.costs_view(db, "SHP-1042")
    assert view["current"]["freight"] == "4750.00"          # 4,200 at the quote + 550 demurrage and detention
    duty_lines = [ln for ln in view["lines"] if ln["kind"] == "duty"]
    assert {ln["sku"] for ln in duty_lines} == {"OAK-SIDE-NAT", "LAMP-CER-SAGE", "THROW-LIN-130", "THROW-LIN-150"}
    assert sum(Decimal(ln["amount"]) for ln in duty_lines) == Decimal(costs["duty"])


def test_free_time_is_accrued_per_container_once_and_not_announced(accrued):
    db, c, events = accrued
    dd = [ln for ln in freight_repo.costs_view(db, "SHP-1042")["lines"] if ln["source"] == f"free_time:{BOX}"]
    assert [(ln["code"], ln["quantity"], ln["amount"]) for ln in dd] == [("demurrage", "2", "300.00"),
                                                                        ("detention", "2", "250.00")]
    assert accrual(db, closed_out(db, c))["notes"] == ["already accrued"]
    assert len(events.put) == 2


def test_free_time_waits_for_the_empty(priced):
    db = priced
    c = tracking_repo.containers(db, "SHP-1042")[0]
    journey(db, c, upto="10_")
    with pytest.raises(freight_repo.Invalid, match="not back empty"):
        freight_repo.accrue_free_time(db, BOX, shipment_ref="SHP-1042")


def test_with_no_quote_the_accrual_waits_and_says_so(priced):
    db = priced
    journey(db, tracking_repo.containers(db, "SHP-1042")[0])
    events = FakeEvents()
    out = accrual(db, loaded_event(), events)
    assert out["accrued"] == 0 and "no 40HC quote from Bluewater Freight" in out["waiting"]
    assert events.put == []
    store_quote(db)
    assert accrual(db, loaded_event(), events)["events"] == ["Loaded On Board", "Costs Accrued"]


def test_events_the_accrual_does_not_take(priced):
    assert accrual(priced, {"detail-type": "Something", "detail": {"shipmentRef": "SHP-1042"}})["skipped"]
    assert accrual(priced, {"detail-type": "ContainerLoaded", "detail": {}})["skipped"]
    assert "not found" in accrual(priced, {"detail-type": "ContainerLoaded",
                                           "detail": {"shipmentRef": "SHP-9999", "at": "2026-11-03T06:20:00Z"}})[
        "skipped"]


# ---- the bills ---------------------------------------------------------------------------------

def test_the_freight_bill_replaces_the_accrual_and_two_differences_go_to_ap(accrued):
    db, c, _ = accrued
    doc, out = save_bill(db)
    assert out["status"] == "extracted" and out["final"] is True and out["variance"] == "285.00"
    assert out["vendorCode"] == "BWF"
    [ev] = out["events"]
    assert ev["DetailType"] == "Freight Billed" and ev["Detail"] == {
        "event_id": "bill:BWF-INV-26-4471", "shipment_ref": "SHP-1042", "vendor": "Bluewater Freight",
        "bill_ref": "BWF-INV-26-4471", "billed_on": "2026-12-28", "amount": "4485.00", "final": True,
        "supplier_code": "BWF"}
    assert [(e["exception_key"], e["owner_role"], e["amount_minor"]) for e in exceptions(db)] == [
        ("freight:BWF-INV-26-4471:amount_differs:chassis", "ap_clerk", 9000),
        ("freight:BWF-INV-26-4471:seller_pays:origin_thc", "ap_clerk", 19500)]
    view = freight_repo.costs_view(db, "SHP-1042")
    # the bill's 4,485 replaces the quote's 4,200; the free time stays accrued for its own bill
    assert view["current"]["freight"] == "5035.00"
    states = {(ln["code"], ln["state"]) for ln in view["lines"] if ln["kind"] == "freight"}
    assert ("chassis", "replaced") in states and ("chassis", "actual") in states
    assert ("demurrage", "accrued") in states and ("demurrage", "replaced") not in states
    [b] = view["bills"]
    assert b["final"] and b["freight"] == "4485.00" and b["comparison"]["accrued"] == "4200.00"


def test_the_demurrage_bill_settles_the_free_time_and_flags_a_day_of_detention(accrued):
    db, c, _ = accrued
    save_bill(db)
    _, out = save_bill(db, "fwd_bwf_0009")
    assert out["final"] is False and out["variance"] == "125.00"
    assert out["events"][0]["Detail"]["amount"] == "675.00" and out["events"][0]["Detail"]["final"] is False
    assert "freight:BWF-INV-27-0009:free_time_differs:detention:ONEU7039187" in out["exceptionsRaised"]
    view = freight_repo.costs_view(db, "SHP-1042")
    assert view["current"]["freight"] == "5160.00"                     # 4,485 + 675, everything billed
    assert not [ln for ln in view["lines"] if ln["state"] == "accrued" and ln["kind"] == "freight"]


def test_a_bill_read_twice_raises_nothing_twice_and_another_document_with_its_number_is_held(accrued):
    db, _, _ = accrued
    doc, first = save_bill(db)
    again = freight_repo.save_forwarder_bill_extraction(db, doc, bda.normalize(load_json(
        "bda/fwd_bwf_4471.result.json")))
    assert again["exceptionsRaised"] == [] and len(exceptions(db)) == 2
    assert again["events"] == first["events"]
    assert len([ln for ln in freight_repo.costs_view(db, "SHP-1042")["lines"] if ln["state"] == "actual"]) == 9
    _, dup = save_bill(db, **{"reference": "copy"})
    assert dup["status"] == "needs_review" and "duplicate_bill_ref" in dup["checks"] and "events" not in dup


def test_a_bill_that_does_not_add_up_is_not_announced(accrued):
    db, _, _ = accrued
    doc, out = save_bill(db, total_amount="4500.00")
    assert out["status"] == "needs_review" and "bill_total_mismatch" in out["checks"] and "events" not in out
    assert db.execute("SELECT count(*) AS n FROM logistics.freight_bill")[0]["n"] == 0
    assert db.execute("SELECT status FROM docs.document WHERE id = :d", {"d": doc})[0]["status"] == "needs_review"


def test_a_bill_for_no_known_shipment(accrued):
    db, _, _ = accrued
    _, out = save_bill(db, bl_number="NOSUCHBL", reference="")
    assert out["status"] == "needs_review" and out["checks"] == ["bill_shipment_not_found"]


def test_a_bill_found_by_reference_when_the_bl_is_missing(accrued):
    db, _, _ = accrued
    _, out = save_bill(db, bl_number="")
    assert out["shipmentRef"] == "SHP-1042" and out["status"] == "extracted"


def test_doc_normalize_routes_the_forwarder_invoice():
    from lambdas.doc_normalize.handler import SAVERS
    assert SAVERS["truemargin-forwarder-invoice"] is freight_repo.save_forwarder_bill_extraction


# ---- the contract with the books (day 17) ------------------------------------------------------

def test_the_events_post_as_day_17_reads_them(accrued):
    """The stand-in events for SHP-1042 with ours in their place: Loaded On Board and Costs
    Accrued at loading, Freight Billed for both bills. The 2100 accrual clears, and the bill's
    $285.00 over the quote lands on the goods, the demurrage bill's $675.00 too."""
    from tests.support.fx import rates_by_currency
    from truemargin.posting import Event, Journal
    db, _, events = accrued
    ours = {e["DetailType"]: json.loads(e["Detail"]) for e in events.put}
    _, bill = save_bill(db)
    _, dd = save_bill(db, "fwd_bwf_0009")
    raw = load_json("ledger/shp_1042_events.json")["events"]
    replaced = []
    for e in raw:
        if e["detail-type"] in ours:
            e = {**e, "detail": ours[e["detail-type"]]}
        if e["detail-type"] == "Freight Billed":
            e = {**e, "detail": bill["events"][0]["Detail"]}
        replaced.append(e)
    replaced.append({**raw[-1], "id": "dd", "detail": dd["events"][0]["Detail"]})
    j = Journal(rates=rates_by_currency())
    posted = [j.post(Event.from_eventbridge(e)) for e in replaced]
    for entry in posted:
        usd = [((ln.functional or ln.amount).minor, ln.side.name) for ln in entry.lines]
        assert sum(m for m, side in usd if side == "DEBIT") == sum(m for m, side in usd if side == "CREDIT")
    freight, demurrage = posted[-2], posted[-1]

    def amount(entry, account, side):
        return sum(ln.amount.minor for ln in entry.lines if ln.account == account and ln.side.name == side)
    assert amount(freight, "2100", "DEBIT") == 420_000                # the whole accrual cleared
    assert amount(freight, "2000", "CREDIT") == 448_500               # owed to Bluewater
    debits = sum(ln.amount.minor for ln in freight.lines if ln.side.name == "DEBIT")
    assert debits - 420_000 == 28_500                                 # the variance, onto the goods
    assert amount(demurrage, "2100", "DEBIT") == 0
    assert amount(demurrage, "2000", "CREDIT") == 67_500
    assert {ln.supplier_code for ln in freight.lines if ln.account == "2000"} == {"BWF"}
