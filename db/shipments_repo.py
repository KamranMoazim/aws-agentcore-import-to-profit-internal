"""The forwarder's booking: which container, which POs, and the estimates it was booked on."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from db import purchasing_repo
from db.executor import DatabaseError, Executor
from truemargin import containers, crosscheck, measures

SHIPMENT_REF = re.compile(r"^SHP-\d{4,}$")


class Invalid(ValueError):
    pass


@dataclass(frozen=True)
class NewShipment:
    shipment_ref: str
    forwarder: str
    booking_number: str
    container_type: str
    container_count: int
    po_numbers: tuple[str, ...]
    port_of_loading: str = ""
    port_of_discharge: str = ""
    cargo_ready_date: date | None = None
    etd: date | None = None
    booked_packages: int | None = None
    booked_gross_g: int | None = None
    booked_volume_cm3: int | None = None
    notes: str = ""


def from_json(d: dict) -> NewShipment:
    """The booking as the API takes it: weights in kg and volume in CBM, as text."""
    try:
        ref = d["shipment_ref"].strip().upper()
        if not SHIPMENT_REF.match(ref):
            raise Invalid(f"shipment_ref {ref!r} must look like SHP-1042")
        box = containers.get(d["container_type"]).code
        pos = tuple(dict.fromkeys(p.strip().upper() for p in d["po_numbers"]))
        if not pos:
            raise Invalid("a shipment needs at least one PO")
        pkgs = d.get("booked_packages")
        return NewShipment(
            shipment_ref=ref, forwarder=d["forwarder"].strip(), booking_number=d["booking_number"].strip(),
            container_type=box, container_count=int(d.get("container_count", 1)), po_numbers=pos,
            port_of_loading=d.get("port_of_loading", ""), port_of_discharge=d.get("port_of_discharge", ""),
            cargo_ready_date=date.fromisoformat(d["cargo_ready_date"]) if d.get("cargo_ready_date") else None,
            etd=date.fromisoformat(d["etd"]) if d.get("etd") else None,
            booked_packages=int(pkgs) if pkgs is not None else None,
            booked_gross_g=measures.parse_weight(_text(d.get("booked_gross_kg"))),
            booked_volume_cm3=measures.parse_volume(_text(d.get("booked_volume_cbm"))),
            notes=d.get("notes", ""))
    except (KeyError, TypeError, AttributeError) as e:
        raise Invalid(f"bad shipment: {e}") from e
    except ValueError as e:
        raise Invalid(str(e)) from e


def _text(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, float):
        raise Invalid("send weights and volumes as text, not floating point numbers")
    return str(v)


def create(db: Executor, s: NewShipment) -> int:
    try:
        with db.transaction() as tx:
            sid = tx.execute("""
                INSERT INTO logistics.shipment (shipment_ref, forwarder, booking_number, container_type,
                    container_count, port_of_loading, port_of_discharge, cargo_ready_date, etd, booked_packages,
                    booked_gross_g, booked_volume_cm3, notes)
                VALUES (:ref, :fwd, :bk, :box, :n, :pol, :pod, :crd, :etd, :pk, :g, :v, :notes)
                RETURNING id""",
                {"ref": s.shipment_ref, "fwd": s.forwarder, "bk": s.booking_number, "box": s.container_type,
                 "n": s.container_count, "pol": s.port_of_loading, "pod": s.port_of_discharge,
                 "crd": s.cargo_ready_date, "etd": s.etd, "pk": s.booked_packages, "g": s.booked_gross_g,
                 "v": s.booked_volume_cm3, "notes": s.notes})[0]["id"]
            for po in s.po_numbers:
                rows = tx.execute("SELECT id FROM purchasing.purchase_order WHERE po_number = :p", {"p": po})
                if not rows:
                    raise purchasing_repo.NotFound(f"{po} is not a PO we issued")
                tx.execute("INSERT INTO logistics.shipment_po (shipment_id, purchase_order_id) VALUES (:s, :p)",
                           {"s": sid, "p": rows[0]["id"]})
            return sid
    except DatabaseError as e:
        if e.kind == "unique":
            raise purchasing_repo.Conflict(f"{s.shipment_ref} or booking {s.booking_number} already exists") from e
        raise


def booking(db: Executor, shipment_ref: str) -> crosscheck.Booking:
    rows = db.execute("""
        SELECT id, shipment_ref, container_type, container_count, booked_packages, booked_gross_g, booked_volume_cm3
        FROM logistics.shipment WHERE shipment_ref = :r""", {"r": shipment_ref})
    if not rows:
        raise purchasing_repo.NotFound(shipment_ref)
    h = rows[0]
    pos = db.execute("""
        SELECT p.po_number FROM logistics.shipment_po sp JOIN purchasing.purchase_order p ON p.id = sp.purchase_order_id
        WHERE sp.shipment_id = :s ORDER BY p.po_number""", {"s": h["id"]})
    opt = lambda v: None if v is None else int(v)
    return crosscheck.Booking(
        shipment_ref=h["shipment_ref"], container_type=h["container_type"], container_count=h["container_count"],
        po_numbers=tuple(r["po_number"] for r in pos), booked_packages=opt(h["booked_packages"]),
        booked_gross_g=opt(h["booked_gross_g"]), booked_volume_cm3=opt(h["booked_volume_cm3"]))


def refs_for_pos(db: Executor, po_numbers: list[str]) -> list[str]:
    refs: set[str] = set()
    for po in po_numbers:
        rows = db.execute("""
            SELECT s.shipment_ref FROM logistics.shipment s
            JOIN logistics.shipment_po sp ON sp.shipment_id = s.id
            JOIN purchasing.purchase_order p ON p.id = sp.purchase_order_id
            WHERE p.po_number = :p""", {"p": po})
        refs.update(r["shipment_ref"] for r in rows)
    return sorted(refs)


def load_report(db: Executor, shipment_ref: str) -> crosscheck.LoadReport:
    """Every PO's latest packing list in this shipment, added up and held against the box."""
    from db import packing_repo
    b = booking(db, shipment_ref)
    pls = [found[1] for po in b.po_numbers if (found := packing_repo.latest_packing_list(db, po))]
    return crosscheck.load_check(b, pls)
