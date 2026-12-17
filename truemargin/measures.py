"""Weight and volume as integers: grams and cubic centimetres.

The same rule as money: a packing list's `3,480.00 KGS` and `0.206 CBM` are read as text and
become whole grams and whole cubic centimetres. Floats never touch them, so totals add up
exactly and a check that compares two weights compares integers.

    parse_weight("3,480.00 KGS") -> 3_480_000 (grams)
    parse_volume("0.206")         -> 206_000 (cm3; 1 CBM = 1,000,000 cm3)
    parse_dimensions("55x55x68")  -> (550, 550, 680) (millimetres)
"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

GRAMS_PER_KG = 1000
GRAMS_PER_LB = Decimal("453.59237")      # exact, by international agreement (1959)
CM3_PER_CBM = 1_000_000
CM3_PER_CUFT = Decimal("28316.846592")   # exact: (30.48 cm)^3

_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?|[-+]?\.\d+")


def _number(text: str, what: str) -> tuple[Decimal, str]:
    """The number in `text` and the unit letters around it."""
    t = text.strip()
    if re.search(r"\d,\d{1,2}(?!\d)", t) and "." not in t:
        raise ValueError(f"{what} {text!r} may use a decimal comma")
    m = _NUMBER.search(t)
    if not m:
        raise ValueError(f"{what} {text!r} has no number")
    try:
        value = Decimal(m.group(0).replace(",", ""))
    except InvalidOperation as e:
        raise ValueError(f"{what} {text!r} is not a number") from e
    if value < 0:
        raise ValueError(f"{what} {text!r} is negative")
    rest = (t[:m.start()] + t[m.end():]).upper()
    return value, re.sub(r"[^A-Z0-9]", "", rest)


def _whole(value: Decimal) -> int:
    return int(value.quantize(Decimal(1), ROUND_HALF_EVEN))


def parse_weight(text: str | None, default_unit: str = "KG") -> int | None:
    """Grams. Understands KG, KGS, KGM, LB, LBS; no unit means `default_unit`."""
    if text is None or not text.strip():
        return None
    value, unit = _number(text, "weight")
    unit = unit or default_unit.upper()
    if unit in ("KG", "KGS", "KGM", "KILO", "KILOS", "KILOGRAM", "KILOGRAMS"):
        return _whole(value * GRAMS_PER_KG)
    if unit in ("LB", "LBS", "POUND", "POUNDS"):
        return _whole(value * GRAMS_PER_LB)
    raise ValueError(f"weight {text!r} is in a unit we do not read ({unit})")


def parse_volume(text: str | None, default_unit: str = "CBM") -> int | None:
    """Cubic centimetres. CBM, M3 and CU FT; no unit means `default_unit`."""
    if text is None or not text.strip():
        return None
    value, unit = _number(text, "volume")
    unit = unit or default_unit.upper()
    if unit in ("CBM", "M3", "CUM"):
        return _whole(value * CM3_PER_CBM)
    if unit in ("CUFT", "CFT", "FT3"):
        return _whole(value * CM3_PER_CUFT)
    raise ValueError(f"volume {text!r} is in a unit we do not read ({unit})")


def parse_dimensions(text: str | None, default_unit: str = "CM") -> tuple[int, int, int] | None:
    """Carton length x width x height in millimetres: '55x55x68', '55*55*68 CM', '550X550X680MM'."""
    if text is None or not text.strip():
        return None
    t = text.upper().replace("×", "X").replace("*", "X")
    parts = re.findall(r"\d+(?:\.\d+)?", t)
    if len(parts) != 3 or "X" not in t:
        raise ValueError(f"carton size {text!r} is not L x W x H")
    unit = "MM" if "MM" in t else "CM" if "CM" in t else "IN" if re.search(r"IN|\"", t) else default_unit.upper()
    factor = {"MM": Decimal(1), "CM": Decimal(10), "IN": Decimal("25.4")}[unit]
    dims = tuple(_whole(Decimal(p) * factor) for p in parts)
    if any(d <= 0 for d in dims):
        raise ValueError(f"carton size {text!r} has a zero side")
    return dims  # type: ignore[return-value]


def carton_volume_cm3(dims_mm: tuple[int, int, int]) -> int:
    """Outside volume of one carton in cm3, rounded half-even (mm3 / 1000)."""
    l, w, h = dims_mm
    return _whole(Decimal(l * w * h) / 1000)


def kg(grams: int) -> str:
    """3480500 -> '3,480.5 kg' for messages."""
    return f"{Decimal(grams) / GRAMS_PER_KG:,.3f}".rstrip("0").rstrip(".") + " kg"


def cbm(cm3: int) -> str:
    """56935500 -> '56.936 CBM' for messages (three decimals, as packing lists print it)."""
    return f"{(Decimal(cm3) / CM3_PER_CBM).quantize(Decimal('0.001'), ROUND_HALF_EVEN):,} CBM"


def looks_transposed(a: int, b: int, scale: int = 1) -> bool:
    """Two figures that differ by a multiple of 9 in their printed digits.

    Swapping two adjacent digits always changes a number by a multiple of 9 (693.4 vs 639.4
    differ by 54.0). It is a bookkeeper's hint, not proof: one in nine random errors also
    passes, so it only ever adds a sentence to a message. `scale` turns the stored unit into
    the printed one (100 for grams printed to 0.1 kg).
    """
    diff = abs(a - b)
    return diff != 0 and diff % scale == 0 and (diff // scale) % 9 == 0
