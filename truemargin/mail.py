"""Read an inbound email the way SES stores it: raw MIME in S3.

Suppliers email invoices. Anyone can email anything, so before a PDF is read we record who
sent it, what SES's own checks said (SPF, DKIM, spam, virus), and we drop anything SES marked
as a virus. The sender is a fact about the email, never proof of who the supplier is.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime

PDF_TYPES = {"application/pdf", "application/x-pdf"}
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024


@dataclass(frozen=True)
class Attachment:
    file_name: str
    content_type: str
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


@dataclass(frozen=True)
class InboundMail:
    message_id: str
    from_address: str
    subject: str
    received_at: str | None
    spf: str
    dkim: str
    spam_verdict: str
    virus_verdict: str
    attachments: tuple[Attachment, ...]
    skipped: tuple[str, ...]

    @property
    def infected(self) -> bool:
        return self.virus_verdict.upper() == "FAIL"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _auth(results: str, method: str) -> str:
    m = re.search(rf"\b{method}=(\w+)", results or "", re.I)
    return m.group(1).lower() if m else "none"


def safe_name(name: str | None, fallback: str) -> str:
    base = (name or fallback).replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or fallback
    return base[:120]


def parse(raw: bytes) -> InboundMail:
    msg: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)
    auth = str(msg.get("Authentication-Results", ""))
    date_hdr = msg.get("Date")
    try:
        received = parsedate_to_datetime(str(date_hdr)).isoformat() if date_hdr else None
    except (TypeError, ValueError):
        received = None
    atts: list[Attachment] = []
    skipped: list[str] = []
    for i, part in enumerate(msg.iter_attachments()):
        name = safe_name(part.get_filename(), f"attachment-{i + 1}")
        ctype = part.get_content_type()
        if ctype == "application/octet-stream" and name.lower().endswith(".pdf"):
            ctype = "application/pdf"
        data = part.get_payload(decode=True) or b""
        if ctype not in PDF_TYPES:
            skipped.append(f"{name}: {ctype} is not a PDF")
        elif not data.startswith(b"%PDF-"):
            skipped.append(f"{name}: does not start like a PDF")
        elif len(data) > MAX_ATTACHMENT_BYTES:
            skipped.append(f"{name}: larger than {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB")
        else:
            atts.append(Attachment(name, "application/pdf", data))
    return InboundMail(
        message_id=str(msg.get("Message-ID", "")).strip() or f"<no-id-{sha256(raw)[:16]}>",
        from_address=parseaddr(str(msg.get("From", "")))[1].lower(),
        subject=str(msg.get("Subject", ""))[:300],
        received_at=received,
        spf=_auth(auth, "spf"),
        dkim=_auth(auth, "dkim"),
        spam_verdict=str(msg.get("X-SES-Spam-Verdict", "UNKNOWN")).upper(),
        virus_verdict=str(msg.get("X-SES-Virus-Verdict", "UNKNOWN")).upper(),
        attachments=tuple(atts),
        skipped=tuple(skipped),
    )
