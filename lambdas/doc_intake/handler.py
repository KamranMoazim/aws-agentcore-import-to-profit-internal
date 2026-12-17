"""First step of the document workflow: turn one S3 object into registered documents.

Input is the EventBridge "Object Created" event for the inbox bucket.

* ``mail/<id>``: a raw email that SES stored. Record the message and SES's verdicts, drop it if
  SES found a virus, and copy each PDF attachment to ``documents/<sha256>.pdf``.
* ``uploads/<name>.pdf``: a file someone uploaded by hand. Same copy, no message.

Documents are stored under their own hash, written with If-None-Match so a second copy of the
same bytes never overwrites the first, and registered so the same file seen twice is one
document with two sightings. Duplicates are returned so the workflow can skip them.
"""
from __future__ import annotations

from db import documents_repo
from db.runtime import data_api_from_env
from truemargin import mail

MAX_UPLOAD_BYTES = mail.MAX_ATTACHMENT_BYTES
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


def _store(bucket: str, data: bytes, sha: str) -> str:
    key = f"documents/{sha[:2]}/{sha}.pdf"
    try:
        s3().put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/pdf", IfNoneMatch="*")
    except s3().exceptions.ClientError as e:
        if e.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "ConditionalRequestConflict"):
            raise
    return key


def handler(event, _context=None):
    detail = event.get("detail", {})
    bucket = detail["bucket"]["name"]
    key = detail["object"]["key"]
    db = database()
    out: list[dict] = []

    if key.startswith("mail/"):
        raw = s3().get_object(Bucket=bucket, Key=key)["Body"].read()
        msg = mail.parse(raw)
        message_id = documents_repo.record_message(db, msg, key)
        if msg.infected:
            return {"documents": [], "skipped": [f"{key}: SES virus verdict FAIL"], "messageId": message_id}
        for att in msg.attachments:
            doc_key = _store(bucket, att.data, att.sha256)
            reg = documents_repo.register(db, sha256=att.sha256, bucket=bucket, key=doc_key,
                                          file_name=att.file_name, size=len(att.data), message_id=message_id)
            out.append(_item(reg, bucket, doc_key, att.file_name))
        return {"documents": out, "skipped": list(msg.skipped), "messageId": message_id}

    if key.startswith("uploads/"):
        size = int(detail["object"].get("size", 0))
        name = mail.safe_name(key.rsplit("/", 1)[-1], "upload.pdf")
        if not name.lower().endswith(".pdf") or size > MAX_UPLOAD_BYTES or size == 0:
            return {"documents": [], "skipped": [f"{key}: only PDFs up to 25 MB are read"]}
        data = s3().get_object(Bucket=bucket, Key=key)["Body"].read()
        if not data.startswith(b"%PDF-"):
            return {"documents": [], "skipped": [f"{key}: does not start like a PDF"]}
        sha = mail.sha256(data)
        doc_key = _store(bucket, data, sha)
        reg = documents_repo.register(db, sha256=sha, bucket=bucket, key=doc_key, file_name=name, size=len(data))
        return {"documents": [_item(reg, bucket, doc_key, name)], "skipped": []}

    return {"documents": [], "skipped": [f"{key}: not under mail/ or uploads/"]}


def _item(reg: documents_repo.Registered, bucket: str, key: str, name: str) -> dict:
    return {"documentId": reg.document_id, "duplicate": reg.duplicate, "status": reg.status,
            "bucket": bucket, "key": key, "fileName": name}
