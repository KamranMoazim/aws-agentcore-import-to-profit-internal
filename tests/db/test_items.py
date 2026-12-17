"""Day 4 on a real Postgres with pgvector: supplier codes to SKUs, confirmed once by a person."""
import json

import pytest

from db import items_repo
from db.executor import DatabaseError
from db.purchasing_repo import Conflict, NotFound
from tests.conftest import load_json
from tests.db.test_documents import seeded  # noqa: F401  (fixture)
from tests.db.test_packing import save
from tests.support.fake_embeddings import HashingEmbedder
from truemargin import sku_match

pytest.importorskip("psycopg")

PERSON = "arn:aws:iam::111122223333:user/ops-reviewer"
OTHER_PERSON = "arn:aws:sts::111122223333:assumed-role/OaklineOps/ap-clerk"
LAMBDA = "arn:aws:sts::111122223333:assumed-role/TrueMarginApp-ItemMatchServiceRole1A2B/truemargin-item-match"
QUOTE = "quote:FSLY:LY-Q-261120"


@pytest.fixture()
def emb():
    return HashingEmbedder()


def confirm(db, item, sku, uom="EA", per=1, by=PERSON, supplier="FSLY", reason=None):
    return items_repo.confirm(db, items_repo.Confirmation(supplier, item, sku, uom, per, by, reason))


def by_code(rows):
    return {r["item_code"]: r for r in rows}


def run_quote(db, emb):
    supplier, ref, lines = sku_match.lines_from_quote(load_json("example/quote_fsly_q261120.json"))
    summary = items_repo.match_lines(db, emb, supplier, ref, lines, source="quote")
    return summary, by_code(items_repo.matches(db, ref))


@pytest.fixture()
def invoices(seeded, emb):
    """Both factory invoices stored and matched for the first time."""
    docs = {name: save(seeded, name)[0] for name in ("ci_fsly_260918", "ci_dgbw_bw261107")}
    for d in docs.values():
        items_repo.match_document(seeded, emb, d)
    return docs


@pytest.fixture()
def confirmed(seeded, invoices):
    """A person has confirmed the four codes of the running example, once."""
    confirm(seeded, "LY-ST-0458", "OAK-SIDE-NAT")
    confirm(seeded, "LY-LP-2210", "LAMP-CER-SAGE")
    confirm(seeded, "BW-TH-13017", "THROW-LIN-130", supplier="DGBW")
    confirm(seeded, "BW-TH-15020", "THROW-LIN-150", supplier="DGBW")
    return invoices


# ---- schema ----------------------------------------------------------------------------------

def test_pgvector_and_the_hnsw_indexes(seeded):
    assert seeded.execute("SELECT extname FROM pg_extension WHERE extname = 'vector'")
    idx = {r["indexname"]: r["indexdef"] for r in seeded.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'master' AND indexdef LIKE '%hnsw%'")}
    assert set(idx) == {"sku_embedding_hnsw", "supplier_item_embedding_hnsw"}
    assert all("vector_cosine_ops" in d and "m='16'" in d for d in idx.values())
    col = seeded.execute("""SELECT format_type(atttypid, atttypmod) AS t FROM pg_attribute
                            WHERE attrelid = 'master.sku'::regclass AND attname = 'embedding'""")
    assert col == [{"t": "vector(1024)"}]


def test_sku_descriptions_are_seeded_from_the_item_master(seeded):
    rows = {r["sku"]: r["description"] for r in seeded.execute("SELECT sku, description FROM master.sku")}
    assert rows["LAMP-CER-SAGE"] == "Sage glaze, linen shade, US plug, UL listed."


def test_the_candidate_query_uses_the_index_and_similarity_desc_would_not(seeded, emb, pg_conn):
    items_repo.embed_pending(seeded, emb)
    q = seeded.execute("SELECT embedding::text AS v FROM master.supplier_item LIMIT 1")[0]["v"]

    def plan(order):
        with pg_conn.transaction():
            pg_conn.execute("SET LOCAL enable_seqscan = off")
            return " ".join(r[0] for r in pg_conn.execute(
                f"EXPLAIN SELECT id FROM master.sku WHERE embedding IS NOT NULL "
                f"ORDER BY {order} LIMIT 10", {"q": q}).fetchall())
    assert "Index Scan using sku_embedding_hnsw" in plan("embedding <=> CAST(%(q)s AS vector)")
    worse = plan("1 - (embedding <=> CAST(%(q)s AS vector)) DESC")
    assert "Seq Scan" in worse and "Sort" in worse


# ---- embeddings ------------------------------------------------------------------------------

def test_everything_is_embedded_once_and_again_only_when_its_text_changes(seeded, emb):
    assert items_repo.embed_pending(seeded, emb) == 8          # 4 SKUs, 4 supplier items
    assert items_repo.embed_pending(seeded, emb) == 0
    seeded.execute("UPDATE master.sku SET description = 'Sage glaze, linen shade, US plug.' WHERE sku = 'LAMP-CER-SAGE'")
    assert items_repo.embed_pending(seeded, emb) == 1
    assert emb.calls[-1].startswith("ceramic table lamp sage. sage glaze")


def test_vectors_from_another_model_are_never_compared(seeded, emb):
    items_repo.embed_pending(seeded, emb)
    seeded.execute("UPDATE master.sku SET embedding_model = 'amazon.titan-embed-text-v1' WHERE sku = 'THROW-LIN-130'")
    item = seeded.execute("SELECT id FROM master.supplier_item WHERE code = 'BW-TH-13017'")[0]["id"]
    assert "THROW-LIN-130" not in {c.sku for c in items_repo.candidates(seeded, item, emb.model_id)}
    with pytest.raises(ValueError, match="was embedded with"):
        items_repo.candidates(seeded, item, "amazon.titan-embed-text-v1")


# ---- the running example, first time ---------------------------------------------------------

def test_first_time_every_invoice_line_is_only_a_suggestion(seeded, invoices):
    for name, doc in invoices.items():
        rows = items_repo.matches(seeded, f"document:{doc}")
        assert [r["status"] for r in rows] == ["suggested", "suggested"]
        assert all(r["sku"] is None and r["base_quantity"] is None and not r["usable"] for r in rows)
    assert seeded.execute("SELECT count(*) AS n FROM master.sku_mapping") == [{"n": 0}]


def test_the_right_sku_is_first_and_the_other_size_says_why(seeded, invoices):
    rows = by_code(items_repo.matches(seeded, f"document:{invoices['ci_dgbw_bw261107']}"))
    top, second = rows["BW-TH-15020"]["suggestions"][:2]
    assert (top["sku"], top["similarity"], top["conflicts"]) == ("THROW-LIN-150", "0.745", [])
    assert (second["sku"], second["conflicts"]) == ("THROW-LIN-130", ["size 150x200cm vs 130x170cm"])
    assert rows["BW-TH-13017"]["suggestions"][0]["sku"] == "THROW-LIN-130"
    lamp = by_code(items_repo.matches(seeded, f"document:{invoices['ci_fsly_260918']}"))["LY-LP-2210"]
    assert [s["sku"] for s in lamp["suggestions"]] == ["LAMP-CER-SAGE"]


def test_the_review_queue_lists_each_open_code_once(seeded, invoices):
    queue = items_repo.review_queue(seeded)
    assert sorted(q["item_code"] for q in queue) == ["BW-TH-13017", "BW-TH-15020", "LY-LP-2210", "LY-ST-0458"]
    assert all(q["status"] == "suggested" and q["suggestions"] for q in queue)


# ---- a person confirms once, every later line reuses it ---------------------------------------

def test_confirming_turns_the_open_lines_exact_with_evidence(seeded, invoices):
    out = confirm(seeded, "LY-LP-2210", "LAMP-CER-SAGE")
    assert out["rematched"] == 1
    assert out["evidence"] == {"basis": "suggestion", "sourceRef": f"document:{invoices['ci_fsly_260918']}",
                               "rank": 1, "similarity": "0.854", "via": "sku", "conflicts": []}
    lamp = by_code(items_repo.matches(seeded, f"document:{invoices['ci_fsly_260918']}"))["LY-LP-2210"]
    assert (lamp["status"], lamp["sku"], lamp["base_quantity"], lamp["usable"]) == ("exact", "LAMP-CER-SAGE", 100, True)
    row = seeded.execute("SELECT confirmed_by, supplier_uom, base_per_uom FROM master.sku_mapping")[0]
    assert row == {"confirmed_by": PERSON, "supplier_uom": "EA", "base_per_uom": 1}


def test_the_packing_list_reuses_the_mapping_without_calling_the_model(seeded, confirmed, emb):
    before = len(emb.calls)
    doc, _ = save(seeded, "pl_fsly_260918")
    assert items_repo.match_document(seeded, emb, doc) == {"exact": 2, "suggested": 0, "unknown": 0, "usable": 2}
    assert len(emb.calls) == before
    rows = by_code(items_repo.matches(seeded, f"document:{doc}"))
    # the cartons hold 95 lamps, whatever the quantity column says
    assert {c: (r["sku"], r["base_quantity"]) for c, r in rows.items()} == {
        "LY-ST-0458": ("OAK-SIDE-NAT", 240), "LY-LP-2210": ("LAMP-CER-SAGE", 95)}


def test_dongguan_packing_list_with_its_part_carton(seeded, confirmed, emb):
    doc, _ = save(seeded, "pl_dgbw_bw261107")
    items_repo.match_document(seeded, emb, doc)
    rows = items_repo.matches(seeded, f"document:{doc}")
    assert [(r["item_code"], r["sku"], r["base_quantity"]) for r in rows] == [
        ("BW-TH-13017", "THROW-LIN-130", 400), ("BW-TH-15020", "THROW-LIN-150", 192),
        ("BW-TH-15020", "THROW-LIN-150", 8)]


def test_a_second_confirmation_of_the_same_code_is_a_conflict(seeded, confirmed):
    with pytest.raises(Conflict, match="already mapped"):
        confirm(seeded, "LY-LP-2210", "LAMP-CER-SAGE", by=OTHER_PERSON)


# ---- the reorder quote: the planted problems ----------------------------------------------------

def test_the_quote_finds_exact_suggested_and_unknown(seeded, confirmed, emb):
    summary, rows = run_quote(seeded, emb)
    assert summary == {"exact": 1, "suggested": 3, "unknown": 1, "usable": 1}
    assert (rows["LY-ST-0458"]["status"], rows["LY-ST-0458"]["sku"]) == ("exact", "OAK-SIDE-NAT")

    walnut = rows["LY-ST-0458-WN"]
    assert walnut["status"] == "suggested"
    assert [(s["sku"], s["via"], s["similarity"], s["conflicts"]) for s in walnut["suggestions"]] == [
        ("OAK-SIDE-NAT", "supplier_item", "0.701", ["colour walnut vs natural"])]
    assert [c["code"] for c in walnut["checks"]] == ["only_other_variants"]

    uk = rows["LY-LP-2210-UK"]
    assert uk["suggestions"][0]["sku"] == "LAMP-CER-SAGE" and uk["suggestions"][0]["conflicts"] == ["plug UK vs US"]

    gift = rows["LY-LP-2210-S2"]
    assert gift["suggestions"][0]["sku"] == "LAMP-CER-SAGE" and gift["suggestions"][0]["conflicts"] == []
    assert gift["pack_hint"] == {"uom": "SET", "count": 2, "evidence": "set of 2"}

    mirror = rows["LY-MR-0800"]
    assert (mirror["status"], mirror["suggestions"]) == ("unknown", [])
    assert [c["code"] for c in mirror["checks"]] == ["no_similar_sku"]


def test_new_codes_from_a_quote_are_recorded_as_the_supplier_wrote_them(seeded, confirmed, emb):
    run_quote(seeded, emb)
    rows = seeded.execute("""SELECT code, uom, source FROM master.supplier_item WHERE source = 'quote' ORDER BY code""")
    assert rows == [{"code": "LY-LP-2210-S2", "uom": "SET", "source": "quote"},
                    {"code": "LY-LP-2210-UK", "uom": "PC", "source": "quote"},
                    {"code": "LY-MR-0800", "uom": "PC", "source": "quote"},
                    {"code": "LY-ST-0458-WN", "uom": "PC", "source": "quote"}]


def test_the_gift_set_confirmed_as_two_lamps_costs_21_a_lamp(seeded, confirmed, emb):
    run_quote(seeded, emb)
    confirm(seeded, "LY-LP-2210-S2", "LAMP-CER-SAGE", uom="SET", per=2)
    gift = by_code(items_repo.matches(seeded, QUOTE))["LY-LP-2210-S2"]
    assert (gift["status"], gift["base_quantity"], gift["usable"]) == ("exact", 100, True)
    assert gift["cost_per_base_minor"] == "2100.0000"         # 42.00 a set of 2, against 22.00 on PO-1042


def test_another_variant_needs_a_reason_in_words(seeded, confirmed, emb):
    run_quote(seeded, emb)
    with pytest.raises(items_repo.Refused, match="colour walnut vs natural"):
        confirm(seeded, "LY-ST-0458-WN", "OAK-SIDE-NAT")
    with pytest.raises(items_repo.Refused):
        confirm(seeded, "LY-ST-0458-WN", "OAK-SIDE-NAT", reason="same")
    out = confirm(seeded, "LY-ST-0458-WN", "OAK-SIDE-NAT", reason="Sold as one listing; stain is a free option")
    assert out["evidence"]["conflicts"] == ["colour walnut vs natural"]


def test_the_database_itself_refuses_a_variant_without_a_reason(seeded, confirmed, emb):
    run_quote(seeded, emb)
    item = seeded.execute("SELECT id FROM master.supplier_item WHERE code = 'LY-LP-2210-UK'")[0]["id"]
    sku = seeded.execute("SELECT id FROM master.sku WHERE sku = 'LAMP-CER-SAGE'")[0]["id"]
    with pytest.raises(DatabaseError):
        seeded.execute("""INSERT INTO master.sku_mapping (supplier_item_id, sku_id, supplier_uom, base_per_uom,
                          confirmed_by, evidence) VALUES (:i, :k, 'EA', 1, :by, :ev)""",
                       {"i": item, "k": sku, "by": PERSON, "ev": {"basis": "manual", "conflicts": ["plug UK vs US"]}})


def test_a_rejected_suggestion_is_not_suggested_again(seeded, confirmed, emb):
    run_quote(seeded, emb)
    items_repo.reject(seeded, "FSLY", "LY-LP-2210-UK", "LAMP-CER-SAGE", PERSON, "UK store gets its own SKU")
    _, rows = run_quote(seeded, emb)
    assert rows["LY-LP-2210-UK"]["status"] == "unknown"
    with pytest.raises(items_repo.Refused, match="rejected before"):
        confirm(seeded, "LY-LP-2210-UK", "LAMP-CER-SAGE", reason="changed my mind about the plug")


def test_a_crowd_of_unconfirmed_neighbours_does_not_hide_the_confirmed_one(seeded, confirmed, emb):
    sup = seeded.execute("SELECT id FROM master.supplier WHERE code = 'FSLY'")[0]["id"]
    for i in range(25):   # near copies nobody has confirmed, all closer than the confirmed item
        items_repo.ensure_item(seeded, sup, f"LY-LP-X{i:02d}", f"Ceramic table lamp sage glaze, linen shade, US plug v{i}",
                               "PCS", "quote")
    _, rows = run_quote(seeded, emb)
    vias = {s["via"] for s in rows["LY-LP-2210-S2"]["suggestions"]}
    assert rows["LY-LP-2210-S2"]["suggestions"][0]["sku"] == "LAMP-CER-SAGE" and "supplier_item" in vias


# ---- only a person ---------------------------------------------------------------------------

@pytest.mark.parametrize("who", [LAMBDA, "", "system", "ops-reviewer", None])
def test_only_a_person_confirms(seeded, invoices, who):
    with pytest.raises(items_repo.Refused):
        confirm(seeded, "LY-LP-2210", "LAMP-CER-SAGE", by=who)
    assert seeded.execute("SELECT count(*) AS n FROM master.sku_mapping") == [{"n": 0}]


def test_the_database_refuses_a_mapping_without_an_identity(seeded, invoices):
    with pytest.raises(DatabaseError):
        seeded.execute("""INSERT INTO master.sku_mapping (supplier_item_id, sku_id, supplier_uom, base_per_uom,
                          confirmed_by, evidence)
                          SELECT i.id, k.id, 'EA', 1, 'auto-matcher', '{"basis": "suggestion"}'
                          FROM master.supplier_item i, master.sku k WHERE i.code = 'LY-LP-2210' AND k.sku = 'LAMP-CER-SAGE'""")


def test_an_each_is_one_and_a_dozen_is_twelve_in_the_database_too(seeded, invoices):
    with pytest.raises(DatabaseError):
        seeded.execute("""INSERT INTO master.sku_mapping (supplier_item_id, sku_id, supplier_uom, base_per_uom,
                          confirmed_by, evidence)
                          SELECT i.id, k.id, 'EA', 2, :by, '{"basis": "manual"}'
                          FROM master.supplier_item i, master.sku k WHERE i.code = 'LY-LP-2210' AND k.sku = 'LAMP-CER-SAGE'""",
                       {"by": PERSON})


class Recording:
    """An executor that keeps every statement, to see what the matcher writes."""

    def __init__(self, inner):
        self.inner, self.sql = inner, []

    def execute(self, sql, params=None):
        self.sql.append(" ".join(sql.split()))
        return self.inner.execute(sql, params)

    def transaction(self):
        inner = self.inner.transaction()
        outer = self

        class Tx:
            def __enter__(self):
                inner.__enter__()
                return outer

            def __exit__(self, *a):
                return inner.__exit__(*a)
        return Tx()


def test_the_matcher_never_writes_a_mapping(seeded, emb):
    rec = Recording(seeded)
    for name in ("ci_fsly_260918", "ci_dgbw_bw261107", "pl_fsly_260918"):
        doc, _ = save(seeded, name)
        items_repo.match_document(rec, emb, doc)
    supplier, ref, lines = sku_match.lines_from_quote(load_json("example/quote_fsly_q261120.json"))
    items_repo.match_lines(rec, emb, supplier, ref, lines, source="quote")
    writes = [s for s in rec.sql if s.split()[0] in ("INSERT", "UPDATE", "DELETE")]
    assert writes and not any("sku_mapping" in s.split("WHERE")[0] or "sku_match_rejection" in s for s in writes)
    assert {s.split()[2] for s in writes if s.startswith(("INSERT", "DELETE"))} <= {"master.supplier_item",
                                                                                 "master.item_match"}


def test_an_exact_row_must_carry_its_mapping_s_sku(seeded, confirmed):
    row = seeded.execute("SELECT id FROM master.item_match WHERE status = 'exact' LIMIT 1")[0]
    other = seeded.execute("SELECT id FROM master.sku WHERE sku = 'THROW-LIN-150'")[0]["id"]
    with pytest.raises(DatabaseError, match="active confirmed mapping"):
        seeded.execute("UPDATE master.item_match SET sku_id = :k WHERE id = :id", {"k": other, "id": row["id"]})
    with pytest.raises(DatabaseError):
        seeded.execute("UPDATE master.item_match SET status = 'suggested' WHERE id = :id", {"id": row["id"]})


def test_retiring_a_mapping_reopens_its_lines_and_keeps_the_history(seeded, confirmed, emb):
    doc = confirmed["ci_fsly_260918"]
    items_repo.retire(seeded, "FSLY", "LY-LP-2210", OTHER_PERSON)
    lamp = by_code(items_repo.matches(seeded, f"document:{doc}"))["LY-LP-2210"]
    assert (lamp["status"], lamp["usable"], lamp["checks"][0]["code"]) == ("unknown", False, "mapping_retired")
    items_repo.match_document(seeded, emb, doc)
    assert by_code(items_repo.matches(seeded, f"document:{doc}"))["LY-LP-2210"]["status"] == "suggested"
    confirm(seeded, "LY-LP-2210", "LAMP-CER-SAGE", by=OTHER_PERSON)
    hist = seeded.execute("""SELECT confirmed_by, retired_by FROM master.sku_mapping m
                             JOIN master.supplier_item i ON i.id = m.supplier_item_id
                             WHERE i.code = 'LY-LP-2210' ORDER BY m.id""")
    assert hist == [{"confirmed_by": PERSON, "retired_by": OTHER_PERSON},
                    {"confirmed_by": OTHER_PERSON, "retired_by": None}]
    with pytest.raises(NotFound):
        items_repo.retire(seeded, "FSLY", "LY-MR-0800", PERSON)


def test_documents_that_are_not_invoices_or_packing_lists_are_skipped(seeded, emb):
    from tests.db.test_packing import register
    assert items_repo.match_document(seeded, emb, register(seeded, "a-cat-photo")) is None


def test_unknown_supplier_is_not_found(seeded, emb):
    with pytest.raises(NotFound):
        items_repo.match_lines(seeded, emb, "NOPE", "quote:NOPE:1", [(1, sku_match.Line("NOPE", "X", "x", "PCS"))])


# ---- Lambdas ---------------------------------------------------------------------------------

@pytest.fixture()
def item_api(seeded, emb, monkeypatch):
    import lambdas.item_api.handler as h
    monkeypatch.setattr(h, "_db", seeded)
    monkeypatch.setattr(h, "_embedder", emb)

    def call(route, body=None, who=PERSON):
        ev = {"routeKey": route, "body": json.dumps(body) if body is not None else None,
              "requestContext": {"authorizer": {"iam": {"userArn": who}}} if who else {}}
        out = h.handler(ev)
        return out["statusCode"], json.loads(out["body"])
    return call


def test_api_quote_review_confirm_and_reuse(item_api, confirmed):
    status, body = item_api("POST /item-matches", load_json("example/quote_fsly_q261120.json"))
    assert status == 200 and body["summary"] == {"exact": 1, "suggested": 3, "unknown": 1, "usable": 1}
    status, queue = item_api("GET /item-matches")
    assert status == 200 and {q["item_code"] for q in queue["open"]} == {
        "LY-ST-0458-WN", "LY-LP-2210-UK", "LY-LP-2210-S2", "LY-MR-0800"}
    status, out = item_api("POST /sku-mappings", {"supplier_code": "FSLY", "item_code": "LY-LP-2210-S2",
                                                  "sku": "LAMP-CER-SAGE", "supplier_uom": "SET", "base_per_uom": 2,
                                                  "confirmed_by": "arn:aws:iam::111122223333:user/someone-else"})
    assert status == 201 and out["rematched"] == 1
    status, body = item_api("POST /item-matches", load_json("example/quote_fsly_q261120.json"))
    gift = by_code(body["lines"])["LY-LP-2210-S2"]
    assert (gift["status"], gift["base_quantity"], gift["cost_per_base_minor"]) == ("exact", 100, "2100.0000")


def test_api_confirmed_by_is_the_signed_caller(item_api, seeded, invoices):
    item_api("POST /sku-mappings", {"supplier_code": "FSLY", "item_code": "LY-LP-2210", "sku": "LAMP-CER-SAGE",
                                    "supplier_uom": "PCS", "base_per_uom": 1,
                                    "confirmed_by": "arn:aws:iam::111122223333:user/someone-else"})
    assert seeded.execute("SELECT confirmed_by FROM master.sku_mapping") == [{"confirmed_by": PERSON}]


@pytest.mark.parametrize("route,body,who,status", [
    ("POST /sku-mappings", {"supplier_code": "FSLY", "item_code": "LY-LP-2210", "sku": "LAMP-CER-SAGE",
                            "supplier_uom": "PCS", "base_per_uom": 1}, LAMBDA, 403),
    ("POST /sku-mappings", {"supplier_code": "FSLY", "item_code": "LY-LP-2210", "sku": "LAMP-CER-SAGE",
                            "supplier_uom": "PCS", "base_per_uom": 1}, None, 403),
    ("POST /sku-mappings", {"supplier_code": "FSLY", "item_code": "LY-LP-2210", "sku": "NO-SUCH",
                            "supplier_uom": "PCS", "base_per_uom": 1}, PERSON, 404),
    ("POST /sku-mappings", {"supplier_code": "FSLY", "item_code": "LY-LP-2210", "sku": "LAMP-CER-SAGE",
                            "supplier_uom": "PCS", "base_per_uom": 2}, PERSON, 400),
    ("POST /sku-mappings", {"supplier_code": "FSLY", "item_code": "LY-LP-2210", "sku": "LAMP-CER-SAGE",
                            "supplier_uom": "ROLL", "base_per_uom": 1}, PERSON, 400),
    ("POST /sku-mappings", {"supplier_code": "FSLY", "item_code": "LY-LP-2210", "sku": "LAMP-CER-SAGE",
                            "supplier_uom": "SET", "base_per_uom": "2"}, PERSON, 400),
    ("POST /sku-mappings/rejections", {"supplier_code": "FSLY", "item_code": "LY-LP-2210",
                                       "sku": "LAMP-CER-SAGE"}, LAMBDA, 403),
    ("POST /sku-mappings/retire", {"supplier_code": "FSLY", "item_code": "LY-LP-2210"}, PERSON, 404),
    ("POST /item-matches", {"supplier_code": "FSLY"}, PERSON, 400),
    ("DELETE /sku-mappings", {}, PERSON, 404),
])
def test_api_refusals(item_api, invoices, route, body, who, status):
    assert item_api(route, body, who)[0] == status


def test_api_bad_json(item_api):
    import lambdas.item_api.handler as h
    assert h.handler({"routeKey": "POST /item-matches", "body": "{not json"})["statusCode"] == 400


def test_workflow_step_matches_each_stored_document(seeded, emb, monkeypatch):
    import lambdas.item_match.handler as h
    monkeypatch.setattr(h, "_db", seeded)
    monkeypatch.setattr(h, "_embedder", emb)
    inv, _ = save(seeded, "ci_fsly_260918")
    pl, _ = save(seeded, "pl_fsly_260918")
    out = h.handler({"documents": [{"documentId": inv, "status": "extracted"}, {"documentId": pl, "status": "duplicate"},
                                   {"documentId": 999, "status": "failed"}]})
    assert out["totals"] == {"exact": 0, "suggested": 4, "unknown": 0, "usable": 0}
    assert set(out["documents"]) == {str(inv), str(pl)}
    assert h.handler({"documents": []})["documents"] == {}
