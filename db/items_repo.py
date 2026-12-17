"""Supplier items, their embeddings, the review queue, and a person's confirmation.

The matcher (``match_lines``, ``match_document``) reads mappings and writes only
``master.item_match`` and the supplier item's own row. ``confirm`` is the one function that
writes ``master.sku_mapping``, and it needs the IAM identity of the person who called the API.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal

from db.executor import DatabaseError, Executor
from db.purchasing_repo import Conflict, NotFound
from integrations.titan import Embedder, vector_literal
from truemargin import item_text, sku_match, uom

NEAREST = 10            # neighbours read from each index before ranking
OVERFETCH = 40          # supplier items read before keeping the confirmed ones (see candidates())
_LAMBDA_SESSION = re.compile(r":assumed-role/[^/]+/truemargin-")


class Refused(Exception):
    """The request is understood and not allowed (not a person, a rejected pair, no reason given)."""


def is_person(arn: str | None) -> bool:
    """An IAM user or role session of a person. A TrueMargin Lambda's session is named after the
    function, so a function that somehow reached the API is still not a person."""
    return bool(arn) and bool(re.match(r"^arn:aws:(iam|sts)::\d{12}:", arn)) and not _LAMBDA_SESSION.search(arn)


# ---- text and embeddings ---------------------------------------------------------------------

def sku_text(name: str, description: str) -> str:
    return item_text.normalize(f"{name}. {description}" if description else name)


def item_text_of(description: str) -> str:
    return item_text.normalize(description)


def _sha(text: str, model: str) -> str:
    return hashlib.sha256(f"{model}\n{text}".encode()).hexdigest()


def embed_pending(db: Executor, embedder: Embedder) -> int:
    """Embed every SKU and supplier item whose text (or the model) changed since it was embedded."""
    n = 0
    for r in db.execute("SELECT id, name, description, embedded_text_sha256 FROM master.sku WHERE active"):
        text = sku_text(r["name"], r["description"])
        sha = _sha(text, embedder.model_id)
        if r["embedded_text_sha256"] != sha:
            db.execute("""UPDATE master.sku SET embedding = CAST(:v AS vector), embedding_model = :m,
                          embedded_text_sha256 = :s WHERE id = :id""",
                       {"v": vector_literal(embedder.embed(text)), "m": embedder.model_id, "s": sha, "id": r["id"]})
            n += 1
    for r in db.execute("SELECT id, description, embedded_text_sha256 FROM master.supplier_item"):
        text = item_text_of(r["description"])
        sha = _sha(text, embedder.model_id)
        if r["embedded_text_sha256"] != sha:
            db.execute("""UPDATE master.supplier_item SET embedding = CAST(:v AS vector), embedding_model = :m,
                          embedded_text_sha256 = :s WHERE id = :id""",
                       {"v": vector_literal(embedder.embed(text)), "m": embedder.model_id, "s": sha, "id": r["id"]})
            n += 1
    return n


# ---- reading ----------------------------------------------------------------------------------

def supplier(db: Executor, code: str) -> dict:
    rows = db.execute("SELECT id, code, name FROM master.supplier WHERE code = :c", {"c": code})
    if not rows:
        raise NotFound(f"supplier {code} is not set up")
    return rows[0]


def ensure_item(db: Executor, supplier_id: int, code: str, description: str, unit: str, source: str) -> int:
    """The supplier's code, recorded the first time we see it. Never overwrites a known description."""
    try:
        printed = uom.parse_unit(unit)
        unit_code = "PC" if printed == "EA" else printed
    except uom.UnitError:
        unit_code = "PC"
    rows = db.execute("""
        INSERT INTO master.supplier_item (supplier_id, code, description, uom, units_per_uom, source)
        VALUES (:s, :c, :d, :u, 1, :src)
        ON CONFLICT (supplier_id, code) DO NOTHING RETURNING id""",
        {"s": supplier_id, "c": code, "d": description or code, "u": unit_code, "src": source})
    if rows:
        return rows[0]["id"]
    return db.execute("SELECT id FROM master.supplier_item WHERE supplier_id = :s AND code = :c",
                      {"s": supplier_id, "c": code})[0]["id"]


def sku_profile(db: Executor, sku_id: int) -> item_text.Attributes:
    """What the SKU is known to be: its own name and description, and every item confirmed to it."""
    k = db.execute("SELECT name, description FROM master.sku WHERE id = :id", {"id": sku_id})[0]
    prof = item_text.attributes(f"{k['name']}. {k['description']}")
    for r in db.execute("""
            SELECT i.description FROM master.sku_mapping m JOIN master.supplier_item i ON i.id = m.supplier_item_id
            WHERE m.sku_id = :id AND m.retired_at IS NULL""", {"id": sku_id}):
        prof = prof.merge(item_text.attributes(r["description"]))
    return prof


@dataclass(frozen=True)
class ActiveMapping:
    id: int
    sku_id: int
    mapping: sku_match.Mapping


def active_mapping(db: Executor, supplier_item_id: int) -> ActiveMapping | None:
    rows = db.execute("""
        SELECT m.id, m.sku_id, k.sku, m.supplier_uom, m.base_per_uom
        FROM master.sku_mapping m JOIN master.sku k ON k.id = m.sku_id
        WHERE m.supplier_item_id = :i AND m.retired_at IS NULL""", {"i": supplier_item_id})
    if not rows:
        return None
    r = rows[0]
    return ActiveMapping(r["id"], r["sku_id"], sku_match.Mapping(
        r["sku"], uom.Conversion(r["supplier_uom"], int(r["base_per_uom"])), sku_profile(db, r["sku_id"])))


def candidates(db: Executor, supplier_item_id: int, model_id: str, k: int = NEAREST) -> list[sku_match.Candidate]:
    """Nearest SKUs by their own text, and nearest items already confirmed to a SKU.

    Both queries order by the distance operator itself, ascending, with a LIMIT: the only shape
    the HNSW index serves. Vectors from another model are never compared. The supplier item
    search reads OVERFETCH neighbours and keeps the confirmed ones: a WHERE that HNSW cannot
    see is applied after the index has picked its neighbours, so filtering inside the indexed
    query can return fewer rows than asked for.
    """
    q = db.execute("SELECT embedding::text AS v, embedding_model FROM master.supplier_item WHERE id = :i",
                   {"i": supplier_item_id})
    if not q or q[0]["v"] is None:
        raise ValueError(f"supplier item {supplier_item_id} has no embedding yet")
    if q[0]["embedding_model"] != model_id:
        raise ValueError(f"supplier item {supplier_item_id} was embedded with {q[0]['embedding_model']}, "
                         f"not {model_id}")
    vec = q[0]["v"]
    rejected = {r["sku_id"] for r in db.execute(
        "SELECT sku_id FROM master.sku_match_rejection WHERE supplier_item_id = :i", {"i": supplier_item_id})}
    out: list[sku_match.Candidate] = []
    profiles: dict[int, item_text.Attributes] = {}

    def prof(sku_id: int) -> item_text.Attributes:
        if sku_id not in profiles:
            profiles[sku_id] = sku_profile(db, sku_id)
        return profiles[sku_id]

    for r in db.execute("""
            SELECT id, sku, name, description, embedding <=> CAST(:q AS vector) AS distance
            FROM master.sku
            WHERE active AND embedding IS NOT NULL AND embedding_model = :m
            ORDER BY embedding <=> CAST(:q AS vector)
            LIMIT :k""", {"q": vec, "m": model_id, "k": k}):
        if r["id"] in rejected:
            continue
        out.append(sku_match.Candidate(r["sku"], r["name"], _similarity(r["distance"]), "sku",
                                       f"{r['name']}. {r['description']}".strip(" ."), prof(r["id"])))
    for r in db.execute("""
            WITH near AS (
                SELECT id, code, description, embedding <=> CAST(:q AS vector) AS distance
                FROM master.supplier_item
                WHERE embedding IS NOT NULL AND embedding_model = :m AND id <> :self
                ORDER BY embedding <=> CAST(:q AS vector)
                LIMIT :over)
            SELECT near.code, near.description, near.distance, k.id AS sku_id, k.sku, k.name
            FROM near
            JOIN master.sku_mapping m ON m.supplier_item_id = near.id AND m.retired_at IS NULL
            JOIN master.sku k ON k.id = m.sku_id AND k.active
            ORDER BY near.distance, near.code
            LIMIT :k""", {"q": vec, "m": model_id, "self": supplier_item_id, "over": OVERFETCH, "k": k}):
        if r["sku_id"] in rejected:
            continue
        out.append(sku_match.Candidate(r["sku"], r["name"], _similarity(r["distance"]), "supplier_item",
                                       f"{r['code']}: {r['description']}", prof(r["sku_id"])))
    return out


def _similarity(distance) -> Decimal:
    # pgvector returns a double; it only ever ranks, so it is rounded once, as text, to 3 places.
    return (Decimal(1) - Decimal(str(distance))).quantize(Decimal("0.001"))


# ---- matching (writes item_match only) ---------------------------------------------------------

def match_lines(db: Executor, embedder: Embedder, supplier_code: str, source_ref: str,
                lines: list[tuple[int, sku_match.Line]], *, source: str = "document",
                document_id: int | None = None) -> dict:
    """Match each line and store the verdicts for this source, replacing earlier ones."""
    sup = supplier(db, supplier_code)
    item_ids = {n: ensure_item(db, sup["id"], ln.item_code, ln.description, ln.unit, source) for n, ln in lines}
    embed_pending(db, embedder)
    rows = []
    for n, ln in lines:
        item_id = item_ids[n]
        active = active_mapping(db, item_id)
        cands = [] if active else candidates(db, item_id, embedder.model_id)
        rows.append((n, ln, item_id, active, sku_match.match(ln, active.mapping if active else None, cands)))
    with db.transaction() as tx:
        tx.execute("DELETE FROM master.item_match WHERE source_ref = :r", {"r": source_ref})
        for n, ln, item_id, active, res in rows:
            _insert(tx, source_ref, document_id, n, ln, item_id, active, res)
    summary = {"exact": 0, "suggested": 0, "unknown": 0}
    for *_, res in rows:
        summary[res.status] += 1
    summary["usable"] = sum(1 for *_, res in rows if res.usable)
    return summary


def _insert(db: Executor, source_ref: str, document_id: int | None, line_no: int, ln: sku_match.Line, item_id: int,
            active: ActiveMapping | None, res: sku_match.Result) -> None:
    db.execute("""
        INSERT INTO master.item_match (source_ref, document_id, line_no, supplier_item_id, description, unit,
            quantity, unit_price_minor, currency, status, sku_id, mapping_id, base_quantity, suggestions,
            pack_hint, checks, usable)
        VALUES (:ref, :doc, :n, :item, :d, :u, :q, :p, :cur, :st, :sku, :map, :base, :sugg, :pack, :checks, :usable)""",
        {"ref": source_ref, "doc": document_id, "n": line_no, "item": item_id, "d": ln.description, "u": ln.unit,
         "q": ln.quantity, "p": ln.unit_price_minor, "cur": ln.currency, "st": res.status,
         "sku": active.sku_id if res.status == "exact" and active else None,
         "map": active.id if res.status == "exact" and active else None,
         "base": res.base_quantity, "sugg": [s.as_json() for s in res.suggestions],
         "pack": {"uom": res.pack.uom, "count": res.pack.count, "evidence": res.pack.evidence} if res.pack else None,
         "checks": [{"code": c.code, "severity": c.severity, "message": c.message} for c in res.checks],
         "usable": res.usable})


def document_lines(db: Executor, document_id: int) -> tuple[str, list[tuple[int, sku_match.Line]]] | None:
    """The supplier and lines of a stored invoice or packing list, or None for anything else."""
    inv = db.execute("""
        SELECT s.code, i.currency FROM docs.commercial_invoice i JOIN master.supplier s ON s.id = i.supplier_id
        WHERE i.document_id = :d""", {"d": document_id})
    if inv:
        cur = inv[0]["currency"].strip()
        rows = db.execute("""SELECT line_no, item_code, description, unit, quantity, unit_price_minor
                             FROM docs.commercial_invoice_line WHERE document_id = :d ORDER BY line_no""",
                          {"d": document_id})
        return inv[0]["code"], [(r["line_no"], sku_match.Line(inv[0]["code"], r["item_code"], r["description"],
                                                               r["unit"], r["quantity"], int(r["unit_price_minor"]),
                                                               cur)) for r in rows]
    pl = db.execute("""SELECT s.code FROM docs.packing_list p JOIN master.supplier s ON s.id = p.supplier_id
                       WHERE p.document_id = :d""", {"d": document_id})
    if pl:
        # what the cartons hold, not the printed quantity column: that is what the warehouse counts
        rows = db.execute("""SELECT line_no, item_code, description, unit, packed_quantity
                             FROM docs.packing_list_line WHERE document_id = :d ORDER BY line_no""",
                          {"d": document_id})
        return pl[0]["code"], [(r["line_no"], sku_match.Line(pl[0]["code"], r["item_code"], r["description"],
                                                             r["unit"], r["packed_quantity"])) for r in rows]
    return None


def match_document(db: Executor, embedder: Embedder, document_id: int) -> dict | None:
    found = document_lines(db, document_id)
    if not found:
        return None
    supplier_code, lines = found
    return match_lines(db, embedder, supplier_code, f"document:{document_id}", lines, document_id=document_id)


JSON_COLUMNS = ("suggestions", "pack_hint", "checks")


def _decoded(rows: list[dict]) -> list[dict]:
    """jsonb comes back parsed from psycopg and as text from the Data API; hand out one shape."""
    for r in rows:
        for col in JSON_COLUMNS:
            if isinstance(r.get(col), str):
                r[col] = json.loads(r[col])
    return rows


def review_queue(db: Executor) -> list[dict]:
    """Every supplier item with an open (suggested or unknown) line, newest verdict first."""
    return _decoded(db.execute("""
        SELECT DISTINCT ON (im.supplier_item_id)
               s.code AS supplier_code, i.code AS item_code, i.description, im.status, im.suggestions,
               im.pack_hint, im.checks, im.source_ref, im.unit, im.quantity
        FROM master.item_match im
        JOIN master.supplier_item i ON i.id = im.supplier_item_id
        JOIN master.supplier s ON s.id = i.supplier_id
        WHERE im.status <> 'exact'
        ORDER BY im.supplier_item_id, im.matched_at DESC, im.id DESC"""))


def matches(db: Executor, source_ref: str) -> list[dict]:
    return _decoded(db.execute("""
        SELECT im.line_no, i.code AS item_code, im.status, k.sku, im.quantity, im.unit, im.base_quantity,
               round(im.unit_price_minor * im.quantity::numeric / NULLIF(im.base_quantity, 0), 4) AS cost_per_base_minor,
               im.usable, im.suggestions, im.pack_hint, im.checks
        FROM master.item_match im
        JOIN master.supplier_item i ON i.id = im.supplier_item_id
        LEFT JOIN master.sku k ON k.id = im.sku_id
        WHERE im.source_ref = :r ORDER BY im.line_no""", {"r": source_ref}))


# ---- a person's decision (the only writer of master.sku_mapping) --------------------------------

@dataclass(frozen=True)
class Confirmation:
    supplier_code: str
    item_code: str
    sku: str
    supplier_uom: str
    base_per_uom: int
    confirmed_by: str
    override_reason: str | None = None


def _item(db: Executor, supplier_code: str, item_code: str) -> dict:
    rows = db.execute("""
        SELECT i.id, i.description FROM master.supplier_item i JOIN master.supplier s ON s.id = i.supplier_id
        WHERE s.code = :s AND i.code = :c""", {"s": supplier_code, "c": item_code})
    if not rows:
        raise NotFound(f"{supplier_code} item {item_code} has not been seen")
    return rows[0]


def _sku(db: Executor, sku: str) -> dict:
    rows = db.execute("SELECT id, sku, active FROM master.sku WHERE sku = :s", {"s": sku})
    if not rows or not rows[0]["active"]:
        raise NotFound(f"SKU {sku} is not in the item master")
    return rows[0]


def confirm(db: Executor, c: Confirmation) -> dict:
    """A person says: this supplier code is this SKU, and one supplier unit holds N of it."""
    if not is_person(c.confirmed_by):
        raise Refused("a mapping is confirmed by a person, with their own IAM identity")
    conv = uom.Conversion(uom.parse_unit(c.supplier_uom), c.base_per_uom)
    item = _item(db, c.supplier_code, c.item_code)
    sku = _sku(db, c.sku)
    if db.execute("SELECT 1 FROM master.sku_match_rejection WHERE supplier_item_id = :i AND sku_id = :k",
                  {"i": item["id"], "k": sku["id"]}):
        raise Refused(f"{c.item_code} -> {c.sku} was rejected before; remove the rejection first")
    if active_mapping(db, item["id"]):
        raise Conflict(f"{c.supplier_code} {c.item_code} is already mapped; retire that mapping first")
    conflicts = item_text.conflicts(item_text.attributes(item["description"]), sku_profile(db, sku["id"]))
    evidence = _evidence(db, item["id"], c.sku, conflicts)
    if conflicts and len((c.override_reason or "").strip()) < 10:
        raise Refused(f"{c.item_code} differs from {c.sku} ({'; '.join(conflicts)}); "
                      f"say why they are the same product")
    try:
        with db.transaction() as tx:
            mapping_id = tx.execute("""
                INSERT INTO master.sku_mapping (supplier_item_id, sku_id, supplier_uom, base_per_uom, confirmed_by,
                                                evidence, override_reason)
                VALUES (:i, :k, :u, :per, :by, :ev, :why) RETURNING id""",
                {"i": item["id"], "k": sku["id"], "u": conv.supplier_uom, "per": conv.per, "by": c.confirmed_by,
                 "ev": evidence, "why": c.override_reason})[0]["id"]
            tx.execute("UPDATE master.supplier_item SET uom = :u, units_per_uom = :per WHERE id = :i",
                       {"u": "PC" if conv.supplier_uom == "EA" else conv.supplier_uom, "per": conv.per,
                        "i": item["id"]})
            rematched = _rematch(tx, item["id"])
    except DatabaseError as e:
        if e.kind == "unique":
            raise Conflict(f"{c.supplier_code} {c.item_code} was mapped by someone else just now") from e
        raise
    return {"mappingId": mapping_id, "rematched": rematched, "evidence": evidence}


def _evidence(db: Executor, item_id: int, sku: str, conflicts: list[str]) -> dict:
    """What the person was shown: the suggestion they accepted, or 'manual' if it was never suggested."""
    for r in db.execute("""SELECT source_ref, suggestions FROM master.item_match
                           WHERE supplier_item_id = :i AND status = 'suggested'
                           ORDER BY matched_at DESC, id DESC""", {"i": item_id}):
        sugg = r["suggestions"] if isinstance(r["suggestions"], list) else json.loads(r["suggestions"])
        for s in sugg:
            if s["sku"] == sku:
                return {"basis": "suggestion", "sourceRef": r["source_ref"], "rank": s["rank"],
                        "similarity": s["similarity"], "via": s["via"], "conflicts": conflicts}
    return {"basis": "manual", "conflicts": conflicts}


def _rematch(db: Executor, item_id: int) -> int:
    """Open lines of this item become exact now that a person has confirmed it. No embedding needed."""
    active = active_mapping(db, item_id)
    n = 0
    for r in db.execute("""
            SELECT im.id, im.description, im.unit, im.quantity, im.unit_price_minor, im.currency, i.code, s.code AS sup
            FROM master.item_match im
            JOIN master.supplier_item i ON i.id = im.supplier_item_id
            JOIN master.supplier s ON s.id = i.supplier_id
            WHERE im.supplier_item_id = :i AND im.status <> 'exact'""", {"i": item_id}):
        ln = sku_match.Line(r["sup"], r["code"], r["description"], r["unit"], r["quantity"],
                            None if r["unit_price_minor"] is None else int(r["unit_price_minor"]),
                            r["currency"].strip() if r["currency"] else None)
        res = sku_match.match(ln, active.mapping, [])
        db.execute("""
            UPDATE master.item_match SET status = 'exact', sku_id = :sku, mapping_id = :map, base_quantity = :base,
                   suggestions = '[]', checks = :checks, usable = :usable, matched_at = now()
            WHERE id = :id""",
            {"sku": active.sku_id, "map": active.id, "base": res.base_quantity, "usable": res.usable,
             "checks": [{"code": c.code, "severity": c.severity, "message": c.message} for c in res.checks],
             "id": r["id"]})
        n += 1
    return n


def reject(db: Executor, supplier_code: str, item_code: str, sku: str, rejected_by: str, reason: str = "") -> None:
    if not is_person(rejected_by):
        raise Refused("a suggestion is rejected by a person, with their own IAM identity")
    item = _item(db, supplier_code, item_code)
    k = _sku(db, sku)
    db.execute("""INSERT INTO master.sku_match_rejection (supplier_item_id, sku_id, rejected_by, reason)
                  VALUES (:i, :k, :by, :why) ON CONFLICT (supplier_item_id, sku_id) DO NOTHING""",
               {"i": item["id"], "k": k["id"], "by": rejected_by, "why": reason})


def retire(db: Executor, supplier_code: str, item_code: str, retired_by: str) -> int:
    """Take a mapping out of use. Lines that used it go back to the queue as 'unknown' until the
    next match run looks for suggestions again."""
    if not is_person(retired_by):
        raise Refused("a mapping is retired by a person, with their own IAM identity")
    item = _item(db, supplier_code, item_code)
    with db.transaction() as tx:
        rows = tx.execute("""UPDATE master.sku_mapping SET retired_at = now(), retired_by = :by
                             WHERE supplier_item_id = :i AND retired_at IS NULL RETURNING id""",
                          {"by": retired_by, "i": item["id"]})
        if not rows:
            raise NotFound(f"{supplier_code} {item_code} has no active mapping")
        tx.execute("""UPDATE master.item_match SET status = 'unknown', sku_id = NULL, mapping_id = NULL,
                      base_quantity = NULL, usable = false, matched_at = now(),
                      checks = '[{"code": "mapping_retired", "severity": "error",
                                  "message": "the mapping this line used was retired; match it again"}]'
                      WHERE mapping_id = :m""", {"m": rows[0]["id"]})
    return rows[0]["id"]
