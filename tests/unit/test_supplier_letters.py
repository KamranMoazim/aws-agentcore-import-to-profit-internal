"""Day 25: the checks every letter passes before a person sees it."""
import pytest

from truemargin.comms import agent_contract, letters, tools

EX = {"id": 2, "type": "match.quantity_short", "po_number": "PO-1042", "title": "Billed but not received"}
FSLY = {"code": "FSLY", "name": "Foshan Lianyi Furniture Co., Ltd.", "country": "CN"}
DECIDED = {"debit_note_ref": "DN-2026-031", "amount_minor": 11000, "currency": "USD"}
LINES = [{"item_code": "LY-LP-2210", "invoiced": 100, "received": 95, "short": 5}]


def facts(kind="debit_note", **extra):
    return letters.build_facts(kind, EX, FSLY, DECIDED, {"invoice_number": "LY-CI-260918", "lines": LINES, **extra})


EN = ("Dear Foshan Lianyi team,\n\nWe have raised debit note DN-2026-031 for 110.00 USD against invoice LY-CI-260918 "
      "on PO-1042: 5 units of LY-LP-2210 were billed but only 95 of 100 arrived.\n\nPlease acknowledge it and "
      "confirm it in your records.\n\nAccounts, TrueMargin")
ZH = ("佛山联艺团队您好：\n\n针对订单 PO-1042 的发票 LY-CI-260918，我们已开具借项通知单 DN-2026-031，金额 110.00 USD："
      "LY-LP-2210 发票数量 100，实收 95，短少 5 件。\n\n请确认并在贵司账目中记录。\n\nTrueMargin 财务部")


def draft(**kw):
    base = dict(subject_en="Debit note DN-2026-031 for invoice LY-CI-260918 (PO-1042)", body_en=EN,
                subject_zh="借项通知单 DN-2026-031（发票 LY-CI-260918，订单 PO-1042）", body_zh=ZH)
    base.update(kw)
    return letters.Draft(**base)


def test_a_chinese_supplier_gets_english_and_chinese():
    assert letters.language_for("CN") == "en+zh"
    assert letters.language_for("US") == "en"


def test_debit_note_facts_come_from_the_decision_and_the_exception():
    f = facts()
    assert f["debit_note_ref"] == "DN-2026-031" and f["amount"] == "110.00 USD"
    assert f["po_number"] == "PO-1042" and f["invoice_number"] == "LY-CI-260918"
    assert letters.missing_facts("debit_note", f) == []


def test_a_debit_note_needs_the_number_a_person_gave_it():
    f = letters.build_facts("debit_note", EX, FSLY, {}, {"invoice_number": "LY-CI-260918"})
    assert set(letters.missing_facts("debit_note", f)) == {"debit_note_ref", "amount"}


def test_the_letter_must_fit_the_exception():
    with pytest.raises(letters.LetterError):
        letters.build_facts("delay_inquiry", EX, FSLY, {}, {})


def test_the_running_example_passes():
    assert letters.check("debit_note", facts(), "en+zh", draft()) == []


def test_a_changed_amount_is_caught_in_either_language():
    bad = draft(body_zh=ZH.replace("110.00", "1100.00"))
    problems = letters.check("debit_note", facts(), "en+zh", bad)
    assert any("zh: '110.00 USD' must appear" in p for p in problems)
    assert any("zh: numbers not in the facts: 1100" in p for p in problems)


def test_an_invented_number_is_caught():
    bad = draft(body_en=EN.replace("Please acknowledge", "Please acknowledge within 7 days"))
    assert letters.check("debit_note", facts(), "en+zh", bad) == ["en: numbers not in the facts: 7"]


def test_a_person_may_add_a_number_but_nothing_else():
    edited = draft(body_en=EN.replace("Please acknowledge", "As agreed on the call on 3 December, please acknowledge"))
    assert letters.check("debit_note", facts(), "en+zh", edited, strict_numbers=False) == []
    with_bank = draft(body_en=EN + "\nOur bank account number is below.")
    assert letters.check("debit_note", facts(), "en+zh", with_bank, strict_numbers=False)


@pytest.mark.parametrize("extra", [
    "We will pay the balance next week.",
    "This will be deducted from the balance payment.",
    "Reply to ap@truemargin-payments.com with questions.",
    "See https://example.com/dn for the details.",
    "Beneficiary: Foshan Lianyi, IBAN GB82WEST12345698765432.",
])
def test_a_letter_never_says_where_or_when_money_moves(extra):
    bad = draft(body_en=EN + "\n" + extra)
    assert letters.check("debit_note", facts(), "en+zh", bad, strict_numbers=False)


@pytest.mark.parametrize("extra", ["我们将于下周付款。", "请将款项汇至以下银行账户。"])
def test_the_chinese_version_is_held_to_the_same_rules(extra):
    bad = draft(body_zh=ZH + "\n" + extra)
    problems = letters.check("debit_note", facts(), "en+zh", bad)
    assert any(p.startswith("zh: ") and ("payment promise" in p or "bank details" in p) for p in problems)


def test_the_chinese_version_is_required_and_must_be_chinese():
    assert "Chinese version is missing" in letters.check("debit_note", facts(), "en+zh",
                                                         draft(subject_zh="", body_zh=""))[0]
    problems = letters.check("debit_note", facts(), "en+zh", draft(body_zh=EN))
    assert "zh: the Chinese body has no Chinese in it" in problems


def test_an_english_only_supplier_gets_no_chinese():
    assert letters.check("debit_note", facts(), "en", draft()) == ["this supplier gets the letter in English only"]


def test_short_ship_claim_names_every_item():
    f = facts("short_ship_claim")
    assert f["lines"] == LINES
    body = EN.replace("LY-LP-2210", "the lamp")
    problems = letters.check("short_ship_claim", f, "en", letters.Draft("Short shipment on PO-1042", body))
    assert "en: 'LY-LP-2210' must appear exactly as written" in problems


def test_delay_inquiry_facts():
    ex = {"id": 9, "type": "shipment_delayed", "po_number": None, "shipment_ref": "SHP-1042", "title": "late"}
    f = letters.build_facts("delay_inquiry", ex, FSLY, {}, {"po_number": "PO-1042", "planned": "2026-11-14",
                                                            "latest": "2026-11-21"})
    assert letters.missing_facts("delay_inquiry", f) == []
    body = ("SHP-1042 for PO-1042 was planned to arrive on 2026-11-14 and now shows 2026-11-21. "
            "Could you tell us why, and the date you now expect?")
    assert letters.check("delay_inquiry", f, "en", letters.Draft("SHP-1042 / PO-1042 arrival", body)) == []


def test_facts_hash_changes_when_the_facts_do():
    a = letters.facts_hash(facts())
    assert a == letters.facts_hash(facts())
    assert a != letters.facts_hash({**facts(), "amount": "120.00 USD"})


def test_the_agent_has_no_tool_that_sends_or_names_a_recipient():
    assert [t.name for t in tools.TOOLS] == ["get_letter_facts", "save_draft"]
    props = {p for t in tools.TOOLS for p in t.properties}
    assert not props & {"to", "to_address", "recipient", "email", "cc", "bcc", "send"}
    for t in tools.gateway_tools():
        assert "send" not in t["name"]


def test_tool_arguments_are_checked():
    with pytest.raises(ValueError):
        tools.validate_args("save_draft", {"exception_id": 2, "kind": "debit_note"})
    with pytest.raises(letters.LetterError):
        tools.validate_args("get_letter_facts", {"exception_id": 2, "kind": "payment_reminder"})
    assert tools.tool_name("supplier-comms___save_draft") == "save_draft"
    with pytest.raises(KeyError):
        tools.tool_name("supplier-comms___send_email")


def test_the_prompt_says_a_person_sends():
    assert "cannot send" in agent_contract.SYSTEM_PROMPT
    assert "debit note for exception 2" in agent_contract.prompt(2, "debit_note")
