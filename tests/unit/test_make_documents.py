import importlib.util
from pathlib import Path

from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[2]


def _script():
    spec = importlib.util.spec_from_file_location("make_documents", ROOT / "scripts" / "make_documents.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_purchase_orders_carry_the_terms_a_factory_needs(tmp_path):
    made = _script().main(str(tmp_path))
    text = PdfReader(made[0]).pages[0].extract_text()
    for needle in ("PURCHASE ORDER PO-1042", "FOB Yantian, Shenzhen, Incoterms 2020", "13,840.00 USD",
                   "4,152.00 USD", "9,688.00 USD", "against copy of the ocean bill of lading",
                   "never act on bank", "LY-LP-2210"):
        assert needle in text, needle
    assert "44,300.00 CNY" in PdfReader(made[1]).pages[0].extract_text()


def test_output_is_deterministic(tmp_path):
    a = _script().main(str(tmp_path / "a"))
    b = _script().main(str(tmp_path / "b"))
    assert [p.read_bytes() for p in a] == [p.read_bytes() for p in b]
