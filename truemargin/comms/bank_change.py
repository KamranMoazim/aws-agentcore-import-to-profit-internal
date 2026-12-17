"""Screen inbound email for the most dangerous message in accounts payable: "our bank account changed".

The screen is rules, not the agent. A model that reads an attacker's email can be talked out of
flagging it; a regular expression can't. A false alarm costs the controller one phone call; a miss
can cost a container's balance. So the rules lean towards flagging.

What a flagged email does, and only this:

* it becomes a vendor_bank_change exception for the controller, with the reasons and an excerpt
  where every account-like number is removed;
* the supplier's payments are held while that exception is open (truemargin.payments.runs);
* the controller calls the supplier on the number already in the supplier master, never one in
  the email, and records who confirmed (day 21's lifecycle refuses anything else).

What it never does: store the account number, create a new version of the payee's bank details,
or touch a payment. New bank details are entered by a person after the call-back (day 26), and a
second person verifies them.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr

# Phrases that ask for a change. Each is a reason on its own.
CHANGE_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("new_bank_details", re.compile(
        r"\b(new|updated?|changed?|different|correct(ed)?|alternative)\s+(company\s+)?(bank|banking|beneficiary|"
        r"receiving)\s+(account|details|information|info|bank)\b", re.I)),
    ("details_changed", re.compile(
        r"\b(bank|banking|account|beneficiary|remittance)\s+(details|information|info|account)\s+(have|has)\s+"
        r"(been\s+)?(changed|updated|moved)\b", re.I)),
    ("changed_bank", re.compile(r"\b(changed|switched|moved)\s+(our\s+)?(bank|banks|banking)\b", re.I)),
    ("pay_elsewhere", re.compile(
        r"\b(remit|send|make|transfer|pay)\s+(all\s+)?(future\s+|the\s+|this\s+|outstanding\s+)?(payments?|transfers?|"
        r"balance|deposit|amount|invoice)\s+(\w+\s+)?to\s+(our\s+|the\s+)?(new|following|below|attached|updated|"
        r"other)\b", re.I)),
    ("old_account_closed", re.compile(
        r"\b(old|previous|current|existing)\s+(bank\s+)?account\s+(is|has\s+been|was|will\s+be)\s+"
        r"(closed|frozen|suspended|under\s+audit|no\s+longer)", re.I)),
    ("zh_new_account", re.compile(r"(新的?|更换|变更|更改|更新)(的)?(公司)?(银行|收款|汇款)(账户|账号|信息|资料)")),
    ("zh_account_changed", re.compile(r"(银行|收款|汇款)(账户|账号|信息|资料).{0,8}(已|有)?(变更|更改|更新|更换|改变)")),
    ("zh_pay_elsewhere", re.compile(r"(今后|以后|请将|请把|请).{0,12}(货款|款项|余款|定金|付款).{0,10}(汇|付|转)(到|至|入)"
                                    r".{0,8}(新|以下|下列)")),
    ("zh_old_account_closed", re.compile(r"(原|旧|之前的?)(银行)?(账户|账号).{0,8}(停用|冻结|关闭|注销|不再使用|审计)")),
)
# Signals that make a flagged email more suspicious. Never a reason to flag on their own.
URGENCY = re.compile(r"\b(urgent(ly)?|immediately|as\s+soon\s+as\s+possible|asap|today|confidential)\b|紧急|立即|尽快|马上",
                     re.I)

_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b")
_SWIFT_NEAR = re.compile(r"(swift|bic|swift\s*code|银行代码)\s*[:：]?\s*[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?", re.I)
_DIGITS = re.compile(r"\d(?:[\d\s\-]{3,}\d)")      # five or more digits, with spaces or dashes between
_DATE = re.compile(r"\b(19|20)\d{2}-\d{1,2}-\d{1,2}\b")
EXCERPT_CHARS = 600


def _account_like(text: str) -> list[str]:
    """Digit runs of eight or more digits, dates aside."""
    return [m for m in _DIGITS.findall(_DATE.sub(" ", text)) if sum(c.isdigit() for c in m) >= 8]


def redact(text: str) -> str:
    """Remove anything that could be an account: IBANs, SWIFT codes after their label, runs of five or
    more digits. What's left says what the email asked; it can't be used to pay anyone."""
    text = _IBAN.sub("[IBAN removed]", text)
    text = _SWIFT_NEAR.sub(lambda m: f"{m.group(1)} [code removed]", text)
    dates = [m.group(0) for m in _DATE.finditer(text)]
    text = _DIGITS.sub("[number removed]", _DATE.sub("\x00", text))
    for d in dates:
        text = text.replace("\x00", d, 1)
    return text


@dataclass(frozen=True)
class Screened:
    flagged: bool
    reasons: tuple[str, ...]
    signals: tuple[str, ...] = ()
    excerpt: str = ""


@dataclass(frozen=True)
class Body:
    message_id: str
    from_address: str
    reply_to: str
    subject: str
    text: str
    spf: str = "none"
    dkim: str = "none"
    attachment_names: tuple[str, ...] = field(default_factory=tuple)


def _strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", s)
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


def _auth(results: str, method: str) -> str:
    m = re.search(rf"\b{method}=(\w+)", results or "", re.I)
    return m.group(1).lower() if m else "none"


def read(raw: bytes) -> Body:
    """The parts of an email the screen reads: who, the subject, the text (HTML stripped), and the
    names of attachments (a bank letter is often a PDF named like one)."""
    msg: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)
    parts: list[str] = []
    plain = msg.get_body(preferencelist=("plain",))
    rich = msg.get_body(preferencelist=("html",))
    if plain is not None:
        parts.append(plain.get_content())
    elif rich is not None:
        parts.append(_strip_html(rich.get_content()))
    names = tuple(p.get_filename() or "" for p in msg.iter_attachments())
    auth = str(msg.get("Authentication-Results", ""))
    return Body(message_id=str(msg.get("Message-ID", "")).strip(),
                from_address=parseaddr(str(msg.get("From", "")))[1].lower(),
                reply_to=parseaddr(str(msg.get("Reply-To", "")))[1].lower(), subject=str(msg.get("Subject", "")),
                text="\n".join(parts), spf=_auth(auth, "spf"), dkim=_auth(auth, "dkim"), attachment_names=names)


def domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower() if "@" in address else ""


def screen(body: Body, known_domains: set[str] | None = None) -> Screened:
    """Flag an email that asks to pay somewhere new. known_domains: the domains of the supplier contacts
    on file, used only to say how suspicious a flagged email is."""
    text = f"{body.subject}\n{body.text}\n" + " ".join(body.attachment_names)
    reasons = tuple(code for code, p in CHANGE_PATTERNS if p.search(text))
    if not reasons:
        return Screened(False, ())
    signals = []
    if body.reply_to and domain(body.reply_to) != domain(body.from_address):
        signals.append("reply_to_differs")
    if known_domains is not None and domain(body.from_address) not in known_domains:
        signals.append("sender_not_on_file")
    if body.spf not in ("pass",) or body.dkim not in ("pass",):
        signals.append("sender_not_authenticated")
    if URGENCY.search(text):
        signals.append("urgency")
    if _IBAN.search(text) or _account_like(body.text):
        signals.append("contains_account_number")
    first = min(m.start() for _, p in CHANGE_PATTERNS for m in [p.search(text)] if m)
    start = max(0, first - EXCERPT_CHARS // 3)
    excerpt = redact(text[start:start + EXCERPT_CHARS]).strip()
    return Screened(True, reasons, tuple(signals), excerpt)


SIGNAL_TEXT = {
    "reply_to_differs": "replies would go to another domain than the sender's",
    "sender_not_on_file": "the sender's domain is not one of the supplier's contacts on file",
    "sender_not_authenticated": "SES could not confirm the sender (SPF or DKIM did not pass)",
    "urgency": "it asks for speed or secrecy",
    "contains_account_number": "it carries account numbers (removed here)",
}
