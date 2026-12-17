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


def test_recorded_bda_output_matches_what_is_printed_on_the_invoices(tmp_path):
    import json
    from truemargin import bda
    made = {p.name: p for p in _script().main(str(tmp_path))}
    for pdf, result in (("ci-fsly-260918.pdf", "ci_fsly_260918"), ("ci-dgbw-bw261107.pdf", "ci_dgbw_bw261107")):
        text = " ".join(PdfReader(made[pdf]).pages[0].extract_text().split())
        ex = bda.normalize(json.loads((ROOT / "tests" / "fixtures" / "bda" / f"{result}.result.json").read_text()))
        for f in ex.fields:
            if f.value and not f.value.startswith("****"):
                assert " ".join(f.value.split()) in text, (pdf, f.path, f.value)
