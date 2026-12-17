"""Day 25: the screen for "our bank account changed"."""
import pytest

from truemargin.comms import bank_change


def body(text, subject="Re: PO-1042 balance", sender="lisa@fslyfurniture.com", reply_to="", spf="pass",
         dkim="pass", names=()):
    return bank_change.Body("<m1@x>", sender, reply_to, subject, text, spf, dkim, tuple(names))


@pytest.mark.parametrize("text", [
    "Please note our company has new bank account details. Kindly remit the balance to the new account below.",
    "Our bank details have been changed due to the annual audit.",
    "We have changed our bank. Please make all future payments to the following account.",
    "Our old account is frozen, please transfer the deposit to our new beneficiary account.",
    "请注意，我司收款账户已变更，今后货款请汇至以下新账户。",
    "由于年度审计，原账户暂停使用，请将余款汇到以下新的银行账户。",
    "通知：公司银行信息更改",
])
def test_bank_change_requests_are_flagged(text):
    s = bank_change.screen(body(text))
    assert s.flagged and s.reasons


@pytest.mark.parametrize("text", [
    "Please find attached invoice LY-CI-260918. Bank details as per our contract.",
    "Our office is closed on Monday for the bank holiday.",
    "Your account manager has changed: please contact Amy from now on.",
    "The goods for PO-1042 are ready. We will load on 2026-10-20.",
    "附件是发票，请查收。",
])
def test_ordinary_supplier_mail_is_not_flagged(text):
    assert not bank_change.screen(body(text)).flagged


def test_an_attachment_named_like_a_bank_letter_counts():
    s = bank_change.screen(body("Please see attached.", names=["New bank account details.pdf"]))
    assert s.flagged and "new_bank_details" in s.reasons


def test_signals_say_how_suspicious_it_is():
    s = bank_change.screen(body("URGENT: our bank details have changed. Account 6222 0212 3456 7890 123.",
                                sender="lisa@fsly-furniture.co", reply_to="finance@gmail.com", spf="fail"),
                           known_domains={"fslyfurniture.com"})
    assert set(s.signals) == {"reply_to_differs", "sender_not_on_file", "sender_not_authenticated", "urgency",
                              "contains_account_number"}


def test_a_known_authenticated_sender_still_gets_flagged():
    s = bank_change.screen(body("Our bank details have been updated."), known_domains={"fslyfurniture.com"})
    assert s.flagged and s.signals == ()


def test_the_excerpt_never_keeps_an_account_number():
    text = ("Our bank account has been changed. New account: Bank of China, account no. 6222-0212-3456-7890, "
            "SWIFT: BKCHCNBJ45A, IBAN GB82 WEST 1234 5698 7654 32. 新账号：6217 0000 1234 5678")
    s = bank_change.screen(body(text))
    assert s.flagged
    for leaked in ("6222", "7890", "BKCHCNBJ", "GB82", "5698", "6217"):
        assert leaked not in s.excerpt
    assert "[number removed]" in s.excerpt and "[code removed]" in s.excerpt


def test_dates_and_po_numbers_are_not_account_numbers():
    s = bank_change.screen(body("Our bank details have changed from 2026-11-01 for PO-1042."))
    assert "contains_account_number" not in s.signals


def test_read_takes_the_text_from_html_mail():
    raw = (b"From: Lisa <lisa@fslyfurniture.com>\r\nReply-To: pay@other.cn\r\nSubject: =?utf-8?b?6YeN6KaB6YCa55+l?=\r\n"
           b"Message-ID: <a1@fsly>\r\nAuthentication-Results: amazonses.com; spf=pass; dkim=fail\r\n"
           b"MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
           b"<p>Dear customer,</p><p>Our <b>bank account</b> details have been updated.</p>")
    b = bank_change.read(raw)
    assert b.from_address == "lisa@fslyfurniture.com" and b.reply_to == "pay@other.cn"
    assert b.subject == "重要通知" and b.spf == "pass" and b.dkim == "fail"
    assert "details have been updated" in " ".join(b.text.split())
    assert bank_change.screen(b).flagged
