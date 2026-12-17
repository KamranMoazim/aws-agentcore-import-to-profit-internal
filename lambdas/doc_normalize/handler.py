"""Read BDA's output for one document and store what it found, checked against the PO.

BDA writes ``job_metadata.json``; it points at one ``custom_output/<n>/result.json`` per
segment. A document that matched no blueprint is not an error in BDA's eyes, but it is for
us: it goes to a person. The blueprint BDA matched decides which parser reads it: the
commercial invoice (day 2) or the packing list (day 3).
"""
from __future__ import annotations

import json

from db import documents_repo, packing_repo
from db.runtime import data_api_from_env, split_s3_uri
from truemargin import bda

SAVERS = {
    "truemargin-commercial-invoice": documents_repo.save_invoice_extraction,
    "truemargin-packing-list": packing_repo.save_packing_list_extraction,
}

_db = None
_s3 = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return _s3


def _read_json(uri: str) -> dict:
    bucket, key = split_s3_uri(uri)
    return json.loads(s3().get_object(Bucket=bucket, Key=key)["Body"].read())


def handler(event, _context=None):
    doc_id = int(event["documentId"])
    db = database()
    meta = _read_json(event["job"]["outputUri"])
    matched = [path for status, path in bda.custom_output_paths(meta) if status == "MATCH" and path]
    if not matched:
        documents_repo.mark(db, doc_id, "needs_review", error="no blueprint matched this document")
        return {"documentId": doc_id, "status": "needs_review", "checks": ["no_blueprint_match"]}
    extraction = bda.normalize(_read_json(matched[0]))
    save = SAVERS.get(extraction.blueprint or "")
    if save is None:
        documents_repo.mark(db, doc_id, "needs_review", error=f"no parser for blueprint {extraction.blueprint!r}")
        return {"documentId": doc_id, "status": "needs_review", "checks": ["unknown_blueprint"]}
    summary = save(db, doc_id, extraction)
    if len(matched) > 1:
        summary["checks"].append("more_than_one_document_in_file")
    return summary
