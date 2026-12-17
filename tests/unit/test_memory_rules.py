"""Day 22: memory keeps working context about a supplier, never the facts the database owns."""
import pytest

from truemargin.triage import memory_rules as mr


@pytest.mark.parametrize("note,why", [
    ("They billed USD 1,240 extra last time", "money"),
    ("Invoice came to $11,000", "money"),
    ("Usually 44300 yuan per lot", "money"),
    ("New account 6222 0210 0112 3456 at ICBC", "a long number"),
    ("Call Mr Li on +86 769 2288 1234", "a long number"),
    ("Write to li.wei@factory.example.cn about it", "an email address"),
    ("Their portal is https://factory.example.cn/orders", "a link"),
    ("They changed their bank details in October", "bank or account details"),
    ("Send the SWIFT code next time", "bank or account details"),
])
def test_facts_the_database_owns_are_refused(note, why):
    assert why in mr.refusals(note)


@pytest.mark.parametrize("note", [
    "Their packing lists often count cartons in the quantity column, not units.",
    "They reissue corrected invoices quickly when asked in Chinese.",
    "Short shipments on PO-1042 style lamp orders are usually backfilled on the next sailing.",
])
def test_working_context_is_kept(note):
    assert mr.refusals(note) == []


def test_empty_and_long_notes_are_refused():
    assert mr.refusals("  ") == ["empty"]
    assert f"longer than {mr.NOTE_MAX} characters" in mr.refusals("x" * (mr.NOTE_MAX + 1))


def test_keepable_splits_and_says_why():
    kept, refused = mr.keepable(["  They answer within a day. ", "Paid $500 deposit"])
    assert kept == ["They answer within a day."]
    assert refused == [("Paid $500 deposit", ["money"])]


def test_one_namespace_per_supplier_so_one_supplier_can_be_forgotten_whole():
    assert mr.actor_id("FSLY") == "supplier-FSLY"
    assert mr.namespace("FSLY") == "/suppliers/supplier-FSLY/working-context"
    with pytest.raises(ValueError):
        mr.namespace("../all")


def test_recalled_notes_are_framed_as_leads():
    assert mr.recall_preface([]) == "Working notes about this supplier: none."
    text = mr.recall_preface(["They count cartons."])
    assert "leads, not evidence" in text and "never cite a note" in text and "- They count cartons." in text


class FakeMemory:
    def __init__(self, pages):
        self.pages, self.deleted, self.calls = pages, [], []

    def list_memory_records(self, **kw):
        self.calls.append(kw)
        return self.pages[kw.get("nextToken", "first")]

    def delete_memory_record(self, memoryId, memoryRecordId):
        self.deleted.append((memoryId, memoryRecordId))


def test_forgetting_a_supplier_deletes_every_record_in_its_namespace():
    fake = FakeMemory({"first": {"memoryRecordSummaries": [{"memoryRecordId": "r1"}, {"memoryRecordId": "r2"}],
                                 "nextToken": "p2"},
                       "p2": {"memoryRecordSummaries": [{"memoryRecordId": "r3"}]}})
    assert mr.forget_supplier(fake, "mem-1", "DGBW") == 3
    assert fake.deleted == [("mem-1", "r1"), ("mem-1", "r2"), ("mem-1", "r3")]
    assert {c["namespace"] for c in fake.calls} == {"/suppliers/supplier-DGBW/working-context"}


def test_expiry_is_short_for_raw_events():
    assert (mr.EVENT_EXPIRY_DAYS, mr.RECORD_EXPIRY_DAYS) == (30, 90)
