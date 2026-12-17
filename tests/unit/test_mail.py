from email.message import EmailMessage

from truemargin import mail

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def raw(virus="PASS", attachments=(("ci.pdf", "application", "pdf", PDF),)):
    m = EmailMessage()
    m["From"] = "Lisa Chen <lisa@lianyi-furniture.example>"
    m["To"] = "invoices@docs.oakline.example"
    m["Subject"] = "CI and PL for PO-1042"
    m["Message-ID"] = "<abc123@lianyi-furniture.example>"
    m["Date"] = "Sun, 18 Oct 2026 09:12:00 +0800"
    m["Authentication-Results"] = "amazonses.com; spf=pass smtp.mailfrom=lianyi-furniture.example; dkim=fail header.i=@x"
    m["X-SES-Spam-Verdict"] = "PASS"
    m["X-SES-Virus-Verdict"] = virus
    m.set_content("Please see attached.")
    for name, maintype, subtype, data in attachments:
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m.as_bytes()


def test_reads_sender_checks_and_pdfs():
    m = mail.parse(raw())
    assert m.from_address == "lisa@lianyi-furniture.example"
    assert (m.spf, m.dkim, m.spam_verdict, m.virus_verdict) == ("pass", "fail", "PASS", "PASS")
    assert m.received_at == "2026-10-18T09:12:00+08:00"
    assert [a.file_name for a in m.attachments] == ["ci.pdf"]
    assert m.attachments[0].sha256 == mail.sha256(PDF)
    assert not m.infected


def test_non_pdfs_and_fake_pdfs_are_skipped_with_a_reason():
    m = mail.parse(raw(attachments=(("photo.jpg", "image", "jpeg", b"\xff\xd8"),
                                    ("invoice.pdf", "application", "pdf", b"MZ not a pdf"),
                                    ("../../etc/pl.pdf", "application", "octet-stream", PDF))))
    assert [a.file_name for a in m.attachments] == ["pl.pdf"]
    assert len(m.skipped) == 2


def test_virus_verdict():
    assert mail.parse(raw(virus="FAIL")).infected


def test_safe_names():
    assert mail.safe_name("../../x y?.pdf", "a") == "x_y_.pdf"
    assert mail.safe_name(None, "attachment-1") == "attachment-1"
