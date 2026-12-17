"""ISO 6346 container numbers: four letters, six digits, one check digit.

``ONEU 712345 4`` is owner code ``ONE``, category ``U`` (freight container), serial ``712345``
and check digit ``4``. The check digit catches every single wrong character and almost every
pair of swapped neighbours, which are the two mistakes people make copying a container number
from an arrival notice into an email. A container number that fails it is a typo, and tracking
it would follow somebody else's box, or nothing.

Letters are worth 10 to 38, skipping 11, 22 and 33 (multiples of 11). Position ``i`` (from 0)
is weighted ``2**i``. The sum modulo 11, then modulo 10, is the check digit.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

CATEGORIES = {"U": "freight container", "J": "detachable freight equipment", "Z": "trailer or chassis"}
_SHAPE = re.compile(r"^([A-Z]{3})([UJZ])(\d{6})(\d)$")


def _letter_values() -> dict[str, int]:
    out, v = {}, 10
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        if v % 11 == 0:
            v += 1
        out[ch] = v
        v += 1
    return out


LETTERS = _letter_values()


def normalize(text: str) -> str:
    """``ONEU 712345-4`` -> ``ONEU7123454``. Spaces, dashes and dots are how people write them."""
    return re.sub(r"[\s\-./]", "", text.strip().upper())


def check_digit(first_ten: str) -> int:
    first_ten = normalize(first_ten)
    if len(first_ten) != 10 or not first_ten[:4].isalpha() or not first_ten[4:].isdigit():
        raise ValueError(f"{first_ten!r} is not four letters and six digits")
    total = sum((LETTERS[c] if c.isalpha() else int(c)) * 2 ** i for i, c in enumerate(first_ten))
    return total % 11 % 10


@dataclass(frozen=True)
class ContainerNumber:
    owner: str
    category: str
    serial: str
    check: int

    @property
    def text(self) -> str:
        return f"{self.owner}{self.category}{self.serial}{self.check}"

    def __str__(self) -> str:
        return f"{self.owner}{self.category} {self.serial} {self.check}"


class InvalidContainerNumber(ValueError):
    def __init__(self, message: str, suggestion: str | None = None):
        super().__init__(message)
        self.suggestion = suggestion


def parse(text: str) -> ContainerNumber:
    n = normalize(text)
    m = _SHAPE.match(n)
    if not m:
        raise InvalidContainerNumber(
            f"{text!r} is not a container number: four letters ending in U, J or Z, six digits, one check digit")
    owner, cat, serial, check = m.group(1), m.group(2), m.group(3), int(m.group(4))
    expected = check_digit(n[:10])
    if check != expected:
        raise InvalidContainerNumber(
            f"{text!r} fails the ISO 6346 check digit: {n[:10]} gives {expected}, not {check}. "
            "One character is wrong or two are swapped", suggest(n))
    return ContainerNumber(owner, cat, serial, check)


def is_valid(text: str) -> bool:
    try:
        parse(text)
        return True
    except InvalidContainerNumber:
        return False


def suggest(text: str) -> str | None:
    """If exactly one swap of two neighbouring serial digits gives a valid number, that's the
    likeliest typo. Return it as a hint for a person; never use it on its own."""
    n = normalize(text)
    if not _SHAPE.match(n):
        return None
    found = set()
    digits = list(n[4:11])
    for i in range(len(digits) - 1):
        d = digits[:]
        d[i], d[i + 1] = d[i + 1], d[i]
        cand = n[:4] + "".join(d)
        if cand != n and int(cand[10]) == check_digit(cand[:10]):
            found.add(cand)
    return found.pop() if len(found) == 1 else None
