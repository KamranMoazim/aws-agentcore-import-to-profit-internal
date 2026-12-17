"""Day 3 on a real Postgres: packing lists stored, checked across documents, and the shipment API."""
import json

import pytest

from db import documents_repo, packing_repo, shipments_repo
from db.executor import DatabaseError
from tests.conftest import load_json
from tests.db.test_documents import normalize, run_normalize, seeded  # noqa: F401  (fixtures)
from truemargin import bda, mail

pytest.importorskip("psycopg")


def register(db, name):
    data = f"%PDF-1.4\n% {name}\n%%EOF\n".encode()
    return documents_repo.register(db, sha256=mail.sha256(data), bucket="inbox", key=f"documents/{name}.pdf",
                                   file_name=f"{name}.pdf", size=len(data)).document_id


def save(db, name, **inference_changes):
    doc = register(db, name + "".join(inference_changes))
    result = load_json(f"bda/{name}.result.json")
    result["inference_result"].update(inference_changes)
    ex = bda.normalize(result)
    saver = packing_repo.save_packing_list_extraction if name.startswith("pl_") \
        else documents_repo.save_invoice_extraction
    return doc, saver(db, doc, ex)


@pytest.fixture()
def booked(seeded):
    shipments_repo.create(seeded, shipments_repo.from_json(load_json("example/booking_shp_1042.json")))
    return seeded


# ---- schema ----------------------------------------------------------------------------------

def test_migration_adds_the_day_3_tables(seeded):
    tables = {r["t"] for r in seeded.execute(
        "SELECT table_schema || '.' || table_name AS t FROM information_schema.tables "
        "WHERE table_schema IN ('docs', 'logistics')")}
    assert {"docs.packing_list", "docs.packing_list_line", "docs.cross_check",
            "logistics.shipment", "logistics.shipment_po"} <= tables


def test_packed_quantity_is_computed_by_the_database(seeded):
    doc, _ = save(seeded, "pl_fsly_260918")
    rows = seeded.execute("""SELECT item_code, cartons, units_per_carton, stated_quantity, packed_quantity
                             FROM docs.packing_list_line WHERE document_id = :d ORDER BY line_no""", {"d": doc})
    assert [(r["stated_quantity"], r["packed_quantity"]) for r in rows] == [(240, 240), (100, 95)]
    with pytest.raises(Exception, match="generated column"):
        seeded.execute("UPDATE docs.packing_list_line SET packed_quantity = 100 WHERE document_id = :d", {"d": doc})


def test_container_types_in_the_database_are_the_ones_in_code(seeded):
    from truemargin import containers
    for i, code in enumerate(containers.TYPES):
        raw = load_json("example/booking_shp_1042.json")
        raw.update(shipment_ref=f"SHP-900{i}", booking_number=f"BK-{code}", container_type=code)
        shipments_repo.create(seeded, shipments_repo.from_json(raw))
    with pytest.raises(DatabaseError):
        seeded.execute("""INSERT INTO logistics.shipment (shipment_ref, forwarder, booking_number, container_type)
                          VALUES ('SHP-9999', 'x', 'y', '45HC')""")


# ---- packing lists through the normalize Lambda ------------------------------------------------

def test_normalize_routes_a_packing_list_by_its_blueprint(normalize, seeded):
    handler, stub = normalize
    doc = register(seeded, "pl-fsly")
    out = run_normalize(handler, stub, doc, "pl_fsly_260918.result.json")
    assert out == {"documentId": doc, "status": "needs_review", "checks": ["carton_math"]}
    head = seeded.execute("""SELECT p.packing_list_number, p.stated_gross_g, p.stated_volume_cm3, s.code, o.po_number,
                                    d.blueprint, d.doc_class
                             FROM docs.packing_list p JOIN master.supplier s ON s.id = p.supplier_id
                             JOIN purchasing.purchase_order o ON o.id = p.purchase_order_id
                             JOIN docs.document d ON d.id = p.document_id""")[0]
    assert head == {"packing_list_number": "LY-PL-260918", "stated_gross_g": 3_850_500,
                    "stated_volume_cm3": 53_297_000, "code": "FSLY", "po_number": "PO-1042",
                    "blueprint": "truemargin-packing-list", "doc_class": "Packing list"}
    field = seeded.execute("""SELECT value, page FROM docs.extracted_field
                              WHERE document_id = :d AND path = 'line_items[1].units_per_carton'""", {"d": doc})[0]
    assert field == {"value": "5", "page": 1}


def test_normalize_sends_an_unknown_blueprint_to_a_person(normalize, seeded):
    handler, stub = normalize
    doc = register(seeded, "bol")
    result = load_json("bda/pl_fsly_260918.result.json")
    result["matched_blueprint"]["name"] = "someone-elses-bill-of-lading"
    stub.add_response("get_object", {"Body": _body(json.dumps(load_json("bda/job_metadata.json")).encode())},
                      {"Bucket": "inbox", "Key": "bda-output/7/job_metadata.json"})
    stub.add_response("get_object", {"Body": _body(json.dumps(result).encode())},
                      {"Bucket": "truemargin-inbox", "Key": "bda-output/7/bda-job-0001/0/custom_output/0/result.json"})
    out = handler({"documentId": doc, "job": {"outputUri": "s3://inbox/bda-output/7/job_metadata.json"}})
    assert out == {"documentId": doc, "status": "needs_review", "checks": ["unknown_blueprint"]}


def _body(data):
    import io
    from botocore.response import StreamingBody
    return StreamingBody(io.BytesIO(data), len(data))


def test_dongguan_list_is_stored_with_its_mistyped_total(seeded):
    doc, out = save(seeded, "pl_dgbw_bw261107")
    assert out["status"] == "needs_review" and out["checks"] == ["total_gross_weight"]
    row = seeded.execute("SELECT stated_gross_g FROM docs.packing_list WHERE document_id = :d", {"d": doc})[0]
    assert row["stated_gross_g"] == 693_400                  # stored as printed; the check says it's wrong
    lines = seeded.execute("SELECT sum(gross_g) AS g FROM docs.packing_list_line WHERE document_id = :d", {"d": doc})
    assert int(lines[0]["g"]) == 639_400


def test_the_same_packing_list_number_in_another_file(seeded):
    save(seeded, "pl_fsly_260918")
    doc, out = save(seeded, "pl_fsly_260918", packing_list_date="Oct. 19, 2026")
    assert out == {"documentId": doc, "status": "needs_review", "checks": ["duplicate_packing_list_number"]}


def test_packing_list_for_an_unknown_po_or_an_item_not_ordered(seeded):
    _, out = save(seeded, "pl_fsly_260918", po_number="PO-9999", shipping_marks="OAKLINE / PO-9999")
    assert "po_not_found" in out["checks"]
    result = load_json("bda/pl_dgbw_bw261107.result.json")
    result["inference_result"]["line_items"][0]["item_code"] = "BW-TH-99999"
    doc = register(seeded, "odd")
    out = packing_repo.save_packing_list_extraction(seeded, doc, bda.normalize(result))
    assert "item_not_on_po" in out["checks"]


def test_packing_list_from_a_seller_who_is_not_the_po_supplier(seeded):
    _, out = save(seeded, "pl_fsly_260918", seller_name="Dongguan Brightway Textiles Co., Ltd.")
    assert "seller_not_po_supplier" in out["checks"]


# ---- cross checks: any order, any number of emails ---------------------------------------------------

def test_cross_checks_find_the_planted_problems(booked):
    docs = [save(booked, n)[0] for n in ("ci_fsly_260918", "ci_dgbw_bw261107", "pl_fsly_260918", "pl_dgbw_bw261107")]
    out = packing_repo.refresh(booked, docs)
    assert out == {"pos": {"PO-1042": ["invoiced_vs_packed"], "PO-1043": []},
                   "shipments": {"SHP-1042": ["booked_packages_differ", "booked_volume_differs"]}}
    row = booked.execute("""SELECT severity, invoice_document_id, packing_list_document_id FROM docs.cross_check
                            WHERE scope = 'po' AND scope_ref = 'PO-1042'""")[0]
    assert row == {"severity": "error", "invoice_document_id": docs[0], "packing_list_document_id": docs[2]}


def test_packing_list_first_then_invoice_gives_the_same_verdict(booked):
    pl, _ = save(booked, "pl_fsly_260918")
    assert packing_repo.refresh(booked, [pl])["pos"] == {"PO-1042": []}       # nothing to compare yet
    shipment = packing_repo.cross_checks(booked, "shipment", "SHP-1042")
    assert [c["code"] for c in shipment] == ["waiting_for_packing_list"]
    inv, _ = save(booked, "ci_fsly_260918")
    assert packing_repo.refresh(booked, [inv])["pos"] == {"PO-1042": ["invoiced_vs_packed"]}


def test_a_rerun_replaces_the_verdict_instead_of_adding_to_it(booked):
    docs = [save(booked, n)[0] for n in ("ci_fsly_260918", "pl_fsly_260918")]
    packing_repo.refresh(booked, docs)
    packing_repo.refresh(booked, docs)
    assert booked.execute("SELECT count(*) AS n FROM docs.cross_check WHERE scope = 'po'")[0]["n"] == 1


def test_crosscheck_lambda_skips_failures_and_rechecks_on_a_resend(booked, monkeypatch):
    import lambdas.doc_crosscheck.handler as h
    monkeypatch.setattr(h, "_db", booked)
    inv, _ = save(booked, "ci_fsly_260918")
    pl, _ = save(booked, "pl_fsly_260918")
    out = h.handler({"documents": [{"documentId": inv, "status": "extracted", "checks": []},
                                   {"documentId": pl, "status": "needs_review", "checks": ["carton_math"]},
                                   {"documentId": 999, "status": "duplicate", "checks": []},
                                   {"documentId": 998, "status": "failed"}]})
    assert out["pos"] == {"PO-1042": ["invoiced_vs_packed"]}
    assert h.handler({"documents": [{"documentId": 998, "status": "failed"}]}) == {"pos": {}, "shipments": {}}
    resend = h.handler({"documents": [{"documentId": pl, "status": "duplicate", "checks": []}]})
    assert resend["pos"] == {"PO-1042": ["invoiced_vs_packed"]}


# ---- shipment API --------------------------------------------------------------------------------------

@pytest.fixture()
def api(seeded, monkeypatch):
    import lambdas.shipment_api.handler as h
    monkeypatch.setattr(h, "_db", seeded)
    return h.handler


def post(api, body):
    r = api({"routeKey": "POST /shipments", "body": json.dumps(body)})
    return r["statusCode"], json.loads(r["body"])


def get(api, ref):
    r = api({"routeKey": "GET /shipments/{shipmentRef}", "pathParameters": {"shipmentRef": ref}})
    return r["statusCode"], json.loads(r["body"])


def test_book_the_container_and_read_the_load_check(api, seeded):
    code, body = post(api, load_json("example/booking_shp_1042.json"))
    assert (code, body) == (201, {"shipmentRef": "SHP-1042", "poNumbers": ["PO-1042", "PO-1043"]})
    docs = [save(seeded, n)[0] for n in ("ci_fsly_260918", "ci_dgbw_bw261107", "pl_fsly_260918", "pl_dgbw_bw261107")]
    packing_repo.refresh(seeded, docs)
    code, report = get(api, "shp-1042")
    assert code == 200
    assert {k: report[k] for k in ("container", "packages", "grossKg", "volumeCbm", "volumeUsedPct",
                                   "vgmEstimateKg", "waitingFor")} == {
        "container": "1 x 40HC", "packages": 292, "grossKg": "4489.9", "volumeCbm": "57.017",
        "volumeUsedPct": "83.8", "vgmEstimateKg": "8389.9", "waitingFor": []}
    assert [c["code"] for c in report["checks"]] == ["booked_packages_differ", "booked_volume_differs"]
    assert [c["code"] for c in report["documents"]["PO-1042"]] == ["invoiced_vs_packed"]
    assert report["documents"]["PO-1043"] == []


def test_booking_before_any_packing_list(api):
    post(api, load_json("example/booking_shp_1042.json"))
    code, report = get(api, "SHP-1042")
    assert code == 200 and report["packages"] == 0 and report["waitingFor"] == ["PO-1042", "PO-1043"]


def test_same_booking_twice_is_a_conflict(api):
    post(api, load_json("example/booking_shp_1042.json"))
    code, body = post(api, load_json("example/booking_shp_1042.json"))
    assert code == 409 and "already exists" in body["errors"][0]


def test_booking_for_a_po_we_never_issued_stores_nothing(api, seeded):
    raw = load_json("example/booking_shp_1042.json")
    raw["po_numbers"] = ["PO-1042", "PO-7777"]
    code, body = post(api, raw)
    assert code == 422 and "PO-7777" in body["errors"][0]
    assert seeded.execute("SELECT count(*) AS n FROM logistics.shipment")[0]["n"] == 0


@pytest.mark.parametrize("change,message", [
    ({"container_type": "45HC"}, "unknown container type"),
    ({"shipment_ref": "1042"}, "must look like SHP-1042"),
    ({"po_numbers": []}, "at least one PO"),
    ({"booked_gross_kg": 4300.0}, "not floating point"),
    ({"booked_volume_cbm": "48,0"}, "decimal comma"),
])
def test_bad_bookings_are_refused_before_the_database(api, change, message):
    raw = {**load_json("example/booking_shp_1042.json"), **change}
    code, body = post(api, raw)
    assert code == 400 and message in body["errors"][0]


def test_unknown_shipment_and_route(api):
    assert get(api, "SHP-0001")[0] == 404
    assert api({"routeKey": "DELETE /shipments/{shipmentRef}"})["statusCode"] == 404
    assert api({"routeKey": "POST /shipments", "body": "{"})["statusCode"] == 400
