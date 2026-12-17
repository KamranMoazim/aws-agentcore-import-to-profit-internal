"""Who bears a shortfall: the factory, or whoever carried the risk in transit.

Under FOB the risk passes to the buyer when the goods are on board at the port of loading.
So two shortfalls that look the same on the receipt (5 lamps fewer than billed) belong to
different people:

| What the documents show | What happened | Whose loss | Claim against |
| --- | --- | --- | --- |
| packed (cartons x units) < invoiced, received = packed | the factory never packed them | the factory, whatever the Incoterm | the supplier: debit note |
| packed = invoiced, received < packed | lost or stolen after packing | whoever had the risk: under E, F and C terms us | our cargo insurer or the carrier |
| units in a damage bin | damaged on the way | the same: under E, F and C terms us | our cargo insurer or the carrier |

Under D terms (DAP, DPU, DDP) the seller carries the risk to our door, so transit losses
and damage are the seller's too.

The packing list is the factory's own statement of what went into the cartons, and cartons
x units per carton is arithmetic the factory cannot argue with. A quantity column that says
100 next to 19 cartons of 5 is the factory billing for 5 units it never packed.

The split here is arithmetic on four counts. It decides nothing: the debit note it feeds is
drafted by the system and decided by a person.
"""
from __future__ import annotations

from dataclasses import dataclass

from truemargin import incoterms


@dataclass(frozen=True)
class Split:
    invoiced: int
    packed: int | None          # cartons x units per carton from the packing list; None: no packing list
    received: int
    damaged: int
    incoterm: str
    short_packed: int           # billed, never packed: the factory's
    lost_in_transit: int        # packed, never counted in
    unproven: int               # missing, and no packing list to say where
    risk_ours_in_transit: bool

    @property
    def missing(self) -> int:
        return max(0, self.invoiced - self.received)

    @property
    def supplier_quantity(self) -> int:
        """Units to claim from the supplier on a debit note."""
        q = self.short_packed
        if not self.risk_ours_in_transit:
            q += self.lost_in_transit + self.damaged
        return q

    @property
    def ours_quantity(self) -> int:
        """Units to claim from our cargo insurer or the carrier."""
        return self.lost_in_transit + self.damaged if self.risk_ours_in_transit else 0

    def explain(self) -> list[str]:
        out = []
        term = self.incoterm
        if self.packed is not None and self.short_packed:
            out.append(f"The packing list packs {self.packed} against {self.invoiced} invoiced: "
                       f"{self.short_packed} were never packed. That is the factory's, under any Incoterm.")
        if self.lost_in_transit:
            who = ("ours under " + term + ": a claim on our cargo insurance or the carrier"
                   if self.risk_ours_in_transit else "the seller's under " + term + ": it carried the risk to our door")
            out.append(f"{self.lost_in_transit} were packed but not counted in: lost between the factory and our dock, "
                       f"{who}.")
        if self.damaged:
            who = "ours (insurer or carrier)" if self.risk_ours_in_transit else "the seller's"
            out.append(f"{self.damaged} arrived damaged: {who} under {term}.")
        if self.unproven:
            out.append(f"{self.unproven} missing with no packing list to show whether they were packed: "
                       f"ask the factory for it before claiming from anyone.")
        return out

    def as_json(self) -> dict:
        return {"invoiced": self.invoiced, "packed": self.packed, "received": self.received, "damaged": self.damaged,
                "incoterm": self.incoterm, "shortPacked": self.short_packed, "lostInTransit": self.lost_in_transit,
                "unproven": self.unproven, "riskOursInTransit": self.risk_ours_in_transit,
                "supplierQuantity": self.supplier_quantity, "oursQuantity": self.ours_quantity,
                "explanation": self.explain()}


def risk_ours_in_transit(incoterm: str) -> bool:
    """True when the risk passed to us before the goods reached our warehouse (E, F, C terms).

    An Incoterm we don't know counts as ours: claiming from the supplier for a loss that was
    ours is the more expensive mistake (a damaged relationship and a claim that fails).
    """
    try:
        return incoterms.get(incoterm).group != "D"
    except ValueError:
        return True


def split(invoiced: int, packed: int | None, received: int, damaged: int = 0, incoterm: str = "FOB") -> Split:
    """Divide what is missing against the invoice, and what arrived damaged, by cause.

    `received` is every unit counted in, damaged ones included; `damaged` is the part of it
    in a damage bin.
    """
    for name, v in (("invoiced", invoiced), ("received", received), ("damaged", damaged)):
        if v < 0:
            raise ValueError(f"{name} is a count, not {v}")
    if packed is not None and packed < 0:
        raise ValueError(f"packed is a count, not {packed}")
    if damaged > received:
        raise ValueError("more damaged than received")
    ours = risk_ours_in_transit(incoterm)
    if packed is None:
        return Split(invoiced, None, received, damaged, incoterm, 0, 0, max(0, invoiced - received), ours)
    short_packed = max(0, invoiced - max(packed, received))
    lost = max(0, min(packed, invoiced) - received)
    return Split(invoiced, packed, received, damaged, incoterm, short_packed, lost, 0, ours)
