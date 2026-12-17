"""Cargo insurance, the light version: what a claim is worth before you make one.

Under FOB the buyer insures the main carriage (under CIF and CIP the seller must buy it, for
the buyer's benefit). Most marine cargo policies write the Institute Cargo Clauses (ICC) of
the London market, 2009 edition:

| Clauses | Covers | In practice |
| --- | --- | --- |
| ICC (A) | all risks of loss or damage, except the listed exclusions | the usual cover for finished goods in containers |
| ICC (B) | named perils: C's list plus earthquake, volcano, lightning, washing overboard, sea water entering the container, a package lost overboard or dropped while loading or unloading | cheaper; theft and rough handling are not on the list |
| ICC (C) | named perils: fire or explosion, the vessel stranded, sunk or capsized, collision, overturning of the land conveyance, discharge at a port of distress, jettison, general average | the minimum; for bulk goods that rarely break |

None of them covers goods the factory never packed. Insurance pays for a fortuitous loss
in transit, and the policy attaches when the goods start their journey. Five lamps that
were never in the carton were never in transit. The (A) exclusions also leave out loss
caused by insufficient packing, ordinary leakage and loss of weight, and delay.

The amount insured is by convention 110% of the CIF value (cost, insurance and freight):
the extra 10% stands for the profit the buyer expected. Incoterms 2020 makes 110% the
minimum the seller must insure under CIF and CIP.

A claim pays the insured value of what was lost, minus the policy's excess (deductible).
Small losses often fall under it; then the carrier is the one to claim from. Under COGSA
the carrier must be told in writing of damage that was not apparent within 3 days of
delivery, and the claim filed in court within 1 year; the carrier's liability is limited
to 500 USD per package unless a higher value was declared.

Nothing here is insurance advice. The numbers belong to each policy; these are the shapes.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from truemargin.money import Money

UPLIFT_BP = 1_000                 # insured value = CIF + 10%
COGSA_NOTICE_DAYS = 3             # written notice of loss not apparent at delivery
COGSA_SUIT_YEARS = 1              # suit against the carrier within one year of delivery
COGSA_PACKAGE_LIMIT = Money(50_000, "USD")      # per package, unless a higher value was declared

CLAUSES: dict[str, dict] = {
    "A": {"basis": "all risks, subject to exclusions", "theft": True, "rough_handling": True,
          "sea_water": True, "fire": True},
    "B": {"basis": "named perils", "theft": False, "rough_handling": False, "sea_water": True, "fire": True},
    "C": {"basis": "named perils (major casualties)", "theft": False, "rough_handling": False, "sea_water": False,
          "fire": True},
}

# Causes an insurer never pays for, whichever clauses: the loss did not happen in transit.
NOT_A_TRANSIT_LOSS = {"short_packed", "insufficient_packing", "delay", "ordinary_leakage"}


def covered(clauses: str, cause: str) -> bool:
    """Is this cause of loss inside these clauses? Unknown causes are not assumed covered."""
    if cause in NOT_A_TRANSIT_LOSS:
        return False
    return bool(CLAUSES[clauses.upper()].get(cause, False))


def insured_value(cif: Money, uplift_bp: int = UPLIFT_BP) -> Money:
    """CIF plus the uplift, rounded up to the cent (insurers round the sum insured up)."""
    num = cif.minor * (10_000 + uplift_bp)
    return Money(-(-num // 10_000), cif.currency)


@dataclass(frozen=True)
class ClaimEstimate:
    lost_units: int
    total_units: int
    insured_value: Money         # of the whole consignment
    insured_loss: Money          # the lost units' share of it
    excess: Money
    payable: Money               # what the insurer pays: the share minus the excess, never below zero

    @property
    def worth_claiming(self) -> bool:
        return self.payable.minor > 0


def estimate(lost_units: int, total_units: int, cif: Money, excess: Money, uplift_bp: int = UPLIFT_BP) -> ClaimEstimate:
    """The insurer's payment for `lost_units` of a consignment of `total_units` with this CIF value.

    The share is by units: fine for one SKU at one price. Several SKUs need the lost units'
    own CIF value, which day 10's landed cost gives per unit.
    """
    if not 0 <= lost_units <= total_units or total_units == 0:
        raise ValueError("lost units must be between 0 and the units in the consignment")
    iv = insured_value(cif, uplift_bp)
    share = Money(iv.minor * lost_units // total_units, iv.currency)
    payable = Money(max(0, share.minor - excess.minor), iv.currency)
    return ClaimEstimate(lost_units, total_units, iv, share, excess, payable)


def notice_deadlines(delivered_on: date) -> dict[str, date]:
    """The two dates that end a carrier claim if missed."""
    try:
        suit = delivered_on.replace(year=delivered_on.year + COGSA_SUIT_YEARS)
    except ValueError:                       # 29 February
        suit = delivered_on + timedelta(days=365)
    return {"carrier_notice": delivered_on + timedelta(days=COGSA_NOTICE_DAYS), "carrier_suit": suit}
