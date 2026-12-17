"""Sea containers as data: how much fits, how much it may weigh, and what the shipper declares.

Figures are typical ISO dry containers. Every carrier publishes its own (a few cm and a few
hundred kg either way), so these are for planning and for catching a packing list that cannot
be right, not for a load plan. The forwarder's load plan and the carrier's limits win.

* **Internal volume** is length x width x height inside the box. Nobody fills it: cartons don't
  tessellate, the doors need clearance, and top rows are left short so cartons are not crushed.
* **Loadable volume** is the planning figure forwarders quote for cartons (about 85%).
* **Max payload** is the most cargo the box itself is rated for (max gross minus tare).
* **Road limit** is the planning figure for cargo a US trucker can pull on a standard chassis
  without an overweight permit (80,000 lb gross vehicle weight, minus tractor, chassis and box).
  It is often lower than the box's payload, and it is the one that bites in practice.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from truemargin.measures import CM3_PER_CBM


@dataclass(frozen=True)
class ContainerType:
    code: str
    name: str
    inside_mm: tuple[int, int, int]      # length, width, height
    internal_cm3: int
    loadable_cm3: int
    tare_g: int
    max_payload_g: int
    road_limit_g: int                    # US planning figure, standard chassis

    @property
    def teu(self) -> int:
        return 1 if self.code.startswith("20") else 2


TYPES: dict[str, ContainerType] = {t.code: t for t in (
    ContainerType("20GP", "20-foot standard", (5_898, 2_352, 2_393), 33_200_000, 28_000_000,
                  2_230_000, 28_250_000, 17_200_000),
    ContainerType("40GP", "40-foot standard", (12_032, 2_352, 2_393), 67_700_000, 58_000_000,
                  3_750_000, 26_730_000, 19_950_000),
    ContainerType("40HC", "40-foot high cube", (12_032, 2_352, 2_698), 76_300_000, 68_000_000,
                  3_900_000, 26_580_000, 19_950_000),
)}


def get(code: str) -> ContainerType:
    key = code.strip().upper().replace(" ", "").replace("'", "").replace("FT", "")
    key = {"20DV": "20GP", "20DC": "20GP", "40DV": "40GP", "40DC": "40GP", "40HQ": "40HC", "40HCDV": "40HC"}.get(key, key)
    if key not in TYPES:
        raise ValueError(f"unknown container type {code!r}")
    return TYPES[key]


@dataclass(frozen=True)
class Fill:
    container: ContainerType
    count: int
    volume_cm3: int
    gross_g: int

    @property
    def volume_pct(self) -> Decimal:
        """Share of the loadable volume, one decimal."""
        return _pct(self.volume_cm3, self.container.loadable_cm3 * self.count)

    @property
    def weight_pct(self) -> Decimal:
        """Share of the US road limit, the weight limit that usually bites first."""
        return _pct(self.gross_g, self.container.road_limit_g * self.count)

    @property
    def vgm_estimate_g(self) -> int:
        """Verified gross mass the shipper will declare: cargo and packing plus the box's tare.

        Since 2016 (SOLAS chapter VI, regulation 2) a packed export container is not loaded
        without a VGM, either weighed whole (method 1) or added up from weighed contents plus
        tare (method 2). The packing list's gross weights are where method 2 starts.
        """
        return self.gross_g + self.container.tare_g * self.count


def _pct(part: int, whole: int) -> Decimal:
    return (Decimal(part) * 100 / Decimal(whole)).quantize(Decimal("0.1"))


def fill(code: str, volume_cm3: int, gross_g: int, count: int = 1) -> Fill:
    if count < 1:
        raise ValueError("at least one container")
    return Fill(get(code), count, volume_cm3, gross_g)


def smallest_that_fits(volume_cm3: int, gross_g: int) -> str | None:
    """The cheapest single box for this cargo by loadable volume and road limit, if one fits."""
    for t in sorted(TYPES.values(), key=lambda t: (t.loadable_cm3, t.code)):
        if volume_cm3 <= t.loadable_cm3 and gross_g <= t.road_limit_g:
            return t.code
    return None


def revenue_tons(volume_cm3: int, gross_g: int, minimum: Decimal = Decimal(1)) -> Decimal:
    """LCL freight is charged per revenue ton, "W/M": the larger of cubic metres and metric
    tonnes, rounded up to three decimals, usually with a minimum of 1. Light, bulky furniture
    pays by volume; tiles and ironware pay by weight.
    """
    cbm = Decimal(volume_cm3) / CM3_PER_CBM
    tonnes = Decimal(gross_g) / 1_000_000
    rt = max(cbm, tonnes).quantize(Decimal("0.001"), ROUND_CEILING)
    return max(rt, minimum)
