"""Incoterms 2020 as data: who pays for what, where the risk passes, and when the goods
go on the importer's books.

Incoterms decide cost and risk between seller and buyer. They do NOT decide ownership
(title). Title is whatever the sales contract says; Oakline's PO terms say "title passes
with risk", so for our POs the book date follows the risk point. That is a contract
choice, modelled here as TitleTransfer, not a property of the Incoterm.

Sources: ICC Incoterms 2020 (A/B articles), ICC introduction notes on FCA vs FOB for
containers. US customs value: 19 U.S.C. 1401a(b)(4)(A) (international freight and
insurance are not part of transaction value when identified separately).
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Party(str, Enum):
    SELLER = "seller"
    BUYER = "buyer"


class Cost(str, Enum):
    """Costs along the chain, in the order the goods meet them."""
    EXPORT_CLEARANCE = "export_clearance"
    LOADING_AT_ORIGIN = "loading_at_origin"          # onto the buyer's collecting vehicle at the seller's site
    ORIGIN_DELIVERY = "origin_delivery"              # trucking to the port/terminal and handling up to the delivery point
    ORIGIN_LOADING_ON_BOARD = "origin_loading_on_board"  # loading on the vessel / main carrier
    MAIN_CARRIAGE = "main_carriage"                  # ocean freight
    INSURANCE = "insurance"                          # an obligation to buy cargo insurance (only CIF, CIP)
    DESTINATION_UNLOADING = "destination_unloading"  # unloading at the named place of destination
    IMPORT_CLEARANCE = "import_clearance"            # import entry, duty, fees, taxes
    DESTINATION_DELIVERY = "destination_delivery"    # on-carriage from the port to the named place / warehouse


class Event(str, Enum):
    """Points in a shipment where risk (and by contract, title) can pass."""
    AVAILABLE_AT_SELLER = "available_at_seller"
    HANDED_TO_CARRIER = "handed_to_carrier"
    ALONGSIDE_SHIP = "alongside_ship"
    LOADED_ON_BOARD = "loaded_on_board"
    AT_DESTINATION = "at_destination_ready_for_unloading"
    UNLOADED_AT_DESTINATION = "unloaded_at_destination"
    RECEIVED_AT_WAREHOUSE = "received_at_warehouse"
    BALANCE_PAID = "balance_paid"


class TitleTransfer(str, Enum):
    WITH_RISK = "with_risk"                    # Oakline's standard PO clause
    ON_RECEIPT = "on_receipt"                  # title only when goods reach our warehouse
    ON_FULL_PAYMENT = "on_full_payment"        # seller keeps title until paid (retention of title)


S, B = Party.SELLER, Party.BUYER
C = Cost


@dataclass(frozen=True)
class Term:
    code: str
    name: str
    group: str            # E, F, C, D
    sea_only: bool        # FAS, FOB, CFR, CIF are for sea and inland waterway only
    risk_passes: Event
    payer: dict[Cost, Party | None]
    insurance_cover: str | None = None   # minimum cover the seller must buy

    def pays(self, cost: Cost) -> Party | None:
        return self.payer[cost]


def _payer(**overrides: Party | None) -> dict[Cost, Party | None]:
    base = {c: S for c in Cost}
    base[C.INSURANCE] = None
    base[C.DESTINATION_UNLOADING] = B
    base[C.IMPORT_CLEARANCE] = B
    base[C.DESTINATION_DELIVERY] = B
    for k, v in overrides.items():
        base[Cost(k)] = v
    return base


TERMS: dict[str, Term] = {t.code: t for t in [
    Term("EXW", "Ex Works", "E", False, Event.AVAILABLE_AT_SELLER, _payer(
        export_clearance=B, loading_at_origin=B, origin_delivery=B,
        origin_loading_on_board=B, main_carriage=B)),
    Term("FCA", "Free Carrier", "F", False, Event.HANDED_TO_CARRIER, _payer(
        origin_loading_on_board=B, main_carriage=B)),
    Term("FAS", "Free Alongside Ship", "F", True, Event.ALONGSIDE_SHIP, _payer(
        origin_loading_on_board=B, main_carriage=B)),
    Term("FOB", "Free On Board", "F", True, Event.LOADED_ON_BOARD, _payer(
        main_carriage=B)),
    Term("CFR", "Cost and Freight", "C", True, Event.LOADED_ON_BOARD, _payer()),
    Term("CIF", "Cost, Insurance and Freight", "C", True, Event.LOADED_ON_BOARD, _payer(
        insurance=S), insurance_cover="Institute Cargo Clauses (C), 110% of invoice value"),
    Term("CPT", "Carriage Paid To", "C", False, Event.HANDED_TO_CARRIER, _payer()),
    Term("CIP", "Carriage and Insurance Paid To", "C", False, Event.HANDED_TO_CARRIER, _payer(
        insurance=S), insurance_cover="Institute Cargo Clauses (A), 110% of invoice value"),
    Term("DAP", "Delivered At Place", "D", False, Event.AT_DESTINATION, _payer(
        destination_delivery=S)),
    Term("DPU", "Delivered at Place Unloaded", "D", False, Event.UNLOADED_AT_DESTINATION, _payer(
        destination_delivery=S, destination_unloading=S)),
    Term("DDP", "Delivered Duty Paid", "D", False, Event.AT_DESTINATION, _payer(
        destination_delivery=S, import_clearance=S)),
]}

CODES = tuple(TERMS)


def get(code: str) -> Term:
    try:
        return TERMS[code.upper()]
    except KeyError:
        raise ValueError(f"{code!r} is not an Incoterms 2020 rule") from None


def buyer_costs(code: str) -> list[Cost]:
    """Costs the importer pays on top of the supplier invoice: the start of landed cost."""
    t = get(code)
    return [c for c in Cost if t.pays(c) is B]


def in_price(code: str) -> list[Cost]:
    """Costs the seller pays, so they are inside the invoice price."""
    t = get(code)
    return [c for c in Cost if t.pays(c) is S]


def us_dutiable_value_deductions(code: str) -> list[Cost]:
    """Costs inside the invoice price that US transaction value leaves out, if the invoice
    shows them separately: international freight and insurance, and anything after import.
    (Customs value for US entries is roughly 'FOB value'; day 8 uses this.)"""
    after_export = {C.MAIN_CARRIAGE, C.INSURANCE, C.DESTINATION_UNLOADING,
                    C.IMPORT_CLEARANCE, C.DESTINATION_DELIVERY}
    return [c for c in in_price(code) if c in after_export]


def on_books_at(code: str, title: TitleTransfer = TitleTransfer.WITH_RISK) -> Event:
    """The event at which the goods become Oakline's inventory (goods in transit until received)."""
    if title is TitleTransfer.WITH_RISK:
        return get(code).risk_passes
    if title is TitleTransfer.ON_RECEIPT:
        return Event.RECEIVED_AT_WAREHOUSE
    return Event.BALANCE_PAID


@dataclass(frozen=True)
class Advice:
    level: str   # "error" or "warning"
    code: str
    message: str


def check(code: str, named_place: str | None, *, containerized: bool, mode: str = "sea") -> list[Advice]:
    """Sanity checks a buyer should run on the Incoterm written on a PO or invoice."""
    out: list[Advice] = []
    try:
        t = get(code)
    except ValueError as e:
        return [Advice("error", "unknown_term", str(e))]
    if not named_place or not named_place.strip():
        out.append(Advice("error", "no_named_place",
                          f"{t.code} needs a named place, e.g. '{t.code} Yantian'; without it the risk point is undefined"))
    if t.sea_only and mode != "sea":
        out.append(Advice("error", "sea_term_wrong_mode", f"{t.code} is only for sea and inland waterway transport"))
    if t.sea_only and containerized and t.code in {"FOB", "CFR", "CIF", "FAS"}:
        alt = {"FOB": "FCA", "FAS": "FCA", "CFR": "CPT", "CIF": "CIP"}[t.code]
        out.append(Advice("warning", "container_on_sea_term",
                          f"Containers are handed over at the terminal days before loading. ICC suggests {alt} "
                          f"for containers so the risk point matches the handover"))
    if t.code == "EXW":
        out.append(Advice("warning", "exw_export_clearance",
                          "Under EXW the buyer must clear export in China, which a US importer usually cannot do"))
    if t.code == "DDP":
        out.append(Advice("warning", "ddp_importer_of_record",
                          "Under DDP the seller is importer of record and pays US duty; check it can act as one"))
    return out
