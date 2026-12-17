"""Day 2 on a real Postgres: mail in, registered by hash, BDA output stored with its sources."""
import io
import json
from email.message import EmailMessage

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from db import documents_repo, purchasing_repo
from tests.conftest import FIXTURES, load_json
from truemargin import bda, mail, purchasing

pytest.importorskip("psycopg")

PDF_A = b"%PDF-1.4\n% invoice LY-CI-260918\n%%EOF\n"
PDF_B = b"%PDF-1.4\n% packing list\n%%EOF\n"


def body(data: bytes) -> StreamingBody:
    return StreamingBody(io.BytesIO(data), len(data))


def raw_mail(*pdfs, virus="PASS", msg_id="<m1@lianyi.example>"):
    m = EmailMessage()
    m["From"] = "lisa@lianyi-furniture.example"
    m["Subject"] = "CI for PO-1042"
    m["Message-ID"] = msg_id
    m["Date"] = "Sun, 18 Oct 2026 09:12:00 +0800"
    m["Authentication-Results"] = "amazonses.com; spf=pass; dkim=pass"
    m["X-SES-Virus-Verdict"] = virus
    m.set_content("attached")
    for i, data in enumerate(pdfs):
        m.add_attachment(data, maintype="application", subtype="pdf", filename=f"doc{i}.pdf")
    return m.as_bytes()


def s3_event(key):
    return {"detail": {"bucket": {"name": "inbox"}, "object": {"key": key, "size": 50}}}


@pytest.fixture()
def seeded(db):
    for name in ("po_1042", "po_1043"):
        purchasing_repo.create(db, purchasing.from_json(load_json(f"example/{name}.json")))
    return db


@pytest.fixture()
def intake(seeded, monkeypatch):
    import lambdas.doc_intake.handler as h
    client = boto3.client("s3", region_name="us-east-1")
    stub = Stubber(client)
    monkeypatch.setattr(h, "_db", seeded)
    monkeypatch.setattr(h, "_s3", client)
    with stub:
        yield h.handler, stub


def expect_put(stub, data, exists=False):
    sha = mail.sha256(data)
    params = {"Bucket": "inbox", "Key": f"documents/{sha[:2]}/{sha}.pdf", "Body": ANY,
              "ContentType": "application/pdf", "IfNoneMatch": "*"}
    if exists:
        stub.add_client_error("put_object", "PreconditionFailed", http_status_code=412, expected_params=params)
    else:
        stub.add_response("put_object", {}, params)


def test_mail_with_two_pdfs_registers_two_documents(intake, seeded):
    handler, stub = intake
    stub.add_response("get_object", {"Body": body(raw_mail(PDF_A, PDF_B))}, {"Bucket": "inbox", "Key": "mail/m1"})
    expect_put(stub, PDF_A)
    expect_put(stub, PDF_B)
    out = handler(s3_event("mail/m1"))
    assert [d["duplicate"] for d in out["documents"]] == [False, False]
    msg = seeded.execute("SELECT from_address, spf, dkim, virus_verdict FROM docs.inbound_message")
    assert msg == [{"from_address": "lisa@lianyi-furniture.example", "spf": "pass", "dkim": "pass", "virus_verdict": "PASS"}]


def test_the_same_pdf_forwarded_again_is_one_document_seen_twice(intake, seeded):
    handler, stub = intake
    stub.add_response("get_object", {"Body": body(raw_mail(PDF_A))}, {"Bucket": "inbox", "Key": "mail/m1"})
    expect_put(stub, PDF_A)
    first = handler(s3_event("mail/m1"))["documents"][0]
    stub.add_response("get_object", {"Body": body(raw_mail(PDF_A, msg_id="<fwd@oakline.example>"))},
                      {"Bucket": "inbox", "Key": "mail/m2"})
    expect_put(stub, PDF_A, exists=True)
    second = handler(s3_event("mail/m2"))["documents"][0]
    assert second["duplicate"] and second["documentId"] == first["documentId"]
    assert seeded.execute("SELECT count(*) AS n FROM docs.document")[0]["n"] == 1
    assert seeded.execute("SELECT count(*) AS n FROM docs.document_sighting")[0]["n"] == 2


def test_infected_mail_is_recorded_and_nothing_is_read(intake, seeded):
    handler, stub = intake
    stub.add_response("get_object", {"Body": body(raw_mail(PDF_A, virus="FAIL"))}, {"Bucket": "inbox", "Key": "mail/m1"})
    out = handler(s3_event("mail/m1"))
    assert out["documents"] == [] and "virus" in out["skipped"][0]
    assert seeded.execute("SELECT count(*) AS n FROM docs.document")[0]["n"] == 0


def test_manual_upload(intake):
    handler, stub = intake
    stub.add_response("get_object", {"Body": body(PDF_A)}, {"Bucket": "inbox", "Key": "uploads/LY CI 0918.pdf"})
    expect_put(stub, PDF_A)
    out = handler(s3_event("uploads/LY CI 0918.pdf"))
    assert out["documents"][0]["fileName"] == "LY_CI_0918.pdf"
    assert handler(s3_event("uploads/notes.txt"))["documents"] == []


# ---- extraction -------------------------------------------------------------------------

@pytest.fixture()
def extract(seeded, monkeypatch):
    import lambdas.doc_extract.handler as h
    client = boto3.client("bedrock-data-automation-runtime", region_name="us-east-1")
    monkeypatch.setattr(h, "_db", seeded)
    monkeypatch.setattr(h, "_bda", client)
    monkeypatch.setenv("OUTPUT_BUCKET", "inbox")
    monkeypatch.setenv("PROJECT_ARN", "arn:aws:bedrock:us-east-1:111122223333:data-automation-project/p1")
    monkeypatch.setenv("PROFILE_ARN", "arn:aws:bedrock:us-east-1:111122223333:data-automation-profile/us.data-automation-v1")
    with Stubber(client) as stub:
        yield h, stub


def register_a(db):
    return documents_repo.register(db, sha256=mail.sha256(PDF_A), bucket="inbox", key="documents/a.pdf",
                                   file_name="a.pdf", size=len(PDF_A)).document_id


def test_start_uses_the_project_and_an_idempotent_token(extract, seeded):
    h, stub = extract
    doc = register_a(seeded)
    stub.add_response("invoke_data_automation_async", {"invocationArn": "arn:inv/1"}, {
        "clientToken": f"truemargin-doc-{doc}-v1",
        "inputConfiguration": {"s3Uri": "s3://inbox/documents/a.pdf"},
        "outputConfiguration": {"s3Uri": f"s3://inbox/bda-output/{doc}/"},
        "dataAutomationConfiguration": {"dataAutomationProjectArn": ANY, "stage": "LIVE"},
        "dataAutomationProfileArn": ANY})
    job = h.start({"documentId": doc, "bucket": "inbox", "key": "documents/a.pdf"})
    assert job == {"invocationArn": "arn:inv/1", "attempts": 0, "status": "Created"}
    row = seeded.execute("SELECT status, bda_invocation_arn FROM docs.document WHERE id = :d", {"d": doc})[0]
    assert row == {"status": "extracting", "bda_invocation_arn": "arn:inv/1"}


def test_check_counts_attempts_and_passes_the_output(extract):
    h, stub = extract
    stub.add_response("get_data_automation_status", {"status": "Success",
                      "outputConfiguration": {"s3Uri": "s3://inbox/bda-output/7/job_metadata.json"}},
                      {"invocationArn": "arn:inv/1"})
    job = h.check({"invocationArn": "arn:inv/1", "attempts": 3})
    assert job["attempts"] == 4 and job["status"] == "Success" and job["outputUri"].endswith("job_metadata.json")


def test_mark_failed_keeps_the_reason(extract, seeded):
    h, _ = extract
    doc = register_a(seeded)
    h.mark_failed({"documentId": doc, "job": {"status": "ClientError", "error": "ValidationException: bad pdf"}})
    row = seeded.execute("SELECT status, error FROM docs.document WHERE id = :d", {"d": doc})[0]
    assert row == {"status": "failed", "error": "ValidationException: bad pdf"}


# ---- normalize ----------------------------------------------------------------------------

@pytest.fixture()
def normalize(seeded, monkeypatch):
    import lambdas.doc_normalize.handler as h
    client = boto3.client("s3", region_name="us-east-1")
    monkeypatch.setattr(h, "_db", seeded)
    monkeypatch.setattr(h, "_s3", client)
    with Stubber(client) as stub:
        yield h.handler, stub


def run_normalize(handler, stub, doc, result_file, meta=None):
    meta = meta or load_json("bda/job_metadata.json")
    stub.add_response("get_object", {"Body": body(json.dumps(meta).encode())},
                      {"Bucket": "inbox", "Key": "bda-output/7/job_metadata.json"})
    if result_file:
        stub.add_response("get_object", {"Body": body((FIXTURES / "bda" / result_file).read_bytes())},
                          {"Bucket": "truemargin-inbox", "Key": "bda-output/7/bda-job-0001/0/custom_output/0/result.json"})
    return handler({"documentId": doc, "job": {"outputUri": "s3://inbox/bda-output/7/job_metadata.json"}})


def test_usd_invoice_is_stored_with_sources_and_no_checks(normalize, seeded):
    handler, stub = normalize
    doc = register_a(seeded)
    out = run_normalize(handler, stub, doc, "ci_fsly_260918.result.json")
    assert out == {"documentId": doc, "status": "extracted", "checks": []}
    f = seeded.execute("""SELECT value, confidence, page, bbox FROM docs.extracted_field
                          WHERE document_id = :d AND path = 'total_amount'""", {"d": doc})[0]
    assert f["value"] == "13,840.00" and f["page"] == 1
    assert set(json.loads(f["bbox"]) if isinstance(f["bbox"], str) else f["bbox"]) == {"left", "top", "width", "height"}
    inv = seeded.execute("""SELECT i.invoice_number, i.currency, i.total_minor, s.code, p.po_number
                            FROM docs.commercial_invoice i JOIN master.supplier s ON s.id = i.supplier_id
                            JOIN purchasing.purchase_order p ON p.id = i.purchase_order_id""")[0]
    assert inv == {"invoice_number": "LY-CI-260918", "currency": "USD", "total_minor": 1384000,
                   "code": "FSLY", "po_number": "PO-1042"}
    acct = seeded.execute("""SELECT value FROM docs.extracted_field
                             WHERE document_id = :d AND path = 'bank.account_number'""", {"d": doc})[0]
    assert acct["value"] == "****4587"


def test_cny_invoice_needs_no_review_but_keeps_its_warnings(normalize, seeded):
    handler, stub = normalize
    doc = register_a(seeded)
    out = run_normalize(handler, stub, doc, "ci_dgbw_bw261107.result.json")
    assert out["status"] == "extracted"
    assert sorted(out["checks"]) == ["low_confidence", "named_place_differs"]
    assert seeded.execute("SELECT currency FROM docs.commercial_invoice")[0]["currency"] == "CNY"
    flagged = seeded.execute("SELECT path FROM docs.extracted_field WHERE needs_review AND document_id = :d", {"d": doc})
    assert flagged == [{"path": "line_items[1].hs_code"}]


def test_same_invoice_number_in_a_new_file_goes_to_review(normalize, seeded):
    handler, stub = normalize
    first = register_a(seeded)
    run_normalize(handler, stub, first, "ci_fsly_260918.result.json")
    second = documents_repo.register(seeded, sha256=mail.sha256(PDF_B), bucket="inbox", key="documents/b.pdf",
                                     file_name="b.pdf", size=len(PDF_B)).document_id
    out = run_normalize(handler, stub, second, "ci_fsly_260918.result.json")
    assert out == {"documentId": second, "status": "needs_review", "checks": ["duplicate_invoice_number"]}


def test_no_blueprint_match_goes_to_a_person(normalize, seeded):
    handler, stub = normalize
    doc = register_a(seeded)
    meta = load_json("bda/job_metadata.json")
    meta["output_metadata"][0]["segment_metadata"][0]["custom_output_status"] = "NO_MATCH"
    out = run_normalize(handler, stub, doc, None, meta)
    assert out["status"] == "needs_review" and out["checks"] == ["no_blueprint_match"]


def test_invoice_for_an_unknown_po(seeded):
    doc = register_a(seeded)
    result = load_json("bda/ci_fsly_260918.result.json")
    result["inference_result"]["po_number"] = "PO-9999"
    out = documents_repo.save_invoice_extraction(seeded, doc, bda.normalize(result))
    assert out["status"] == "needs_review" and out["checks"] == ["po_not_found"]


def test_changed_bank_details_hold_the_invoice(seeded):
    doc = register_a(seeded)
    result = load_json("bda/ci_fsly_260918.result.json")
    result["inference_result"]["bank"]["swift_code"] = "HKBAHKHHXXX"
    out = documents_repo.save_invoice_extraction(seeded, doc, bda.normalize(result))
    assert out["status"] == "needs_review" and out["checks"] == ["bank_details_changed"]
