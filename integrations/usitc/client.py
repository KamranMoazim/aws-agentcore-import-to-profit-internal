"""USITC HTS REST API: the HTS lines and their column 1 General rates.

    base      https://hts.usitc.gov/reststop/
    auth      none (public)
    GET search?keyword=9403.60.80          up to 100 matching articles
    GET exportList?from=9403&to=9404&format=JSON&styles=false

The reply is a JSON array of articles in schedule order. The fields TrueMargin reads:
``htsno``, ``indent``, ``description``, ``general``, ``special``, ``other``, ``units`` and
``footnotes`` (``[{"columns": [...], "value": "See 9903.88.03.", "type": "endnote"}]``). The
USITC user guide documents the endpoints but not the field names; these were taken from
published responses and the recorded fixtures follow them. A reply without ``htsno`` is refused
rather than read as an empty schedule.

Two things the schedule does that a naive reader gets wrong:

* **Rates live on the 8-digit line.** A 10-digit statistical suffix (9403.60.8081) usually prints
  no rate of its own: it takes the rate of the nearest line above it that has one
  (9403.60.80, "Free"). We carry the rate down.
* **Additional duties are not in the rate column.** Section 301 on goods of China shows up only
  as a footnote ("See 9903.88.03"). We keep those references so a person can see which chapter 99
  numbers may apply, but the rates of the actions come from TrueMargin's own dated table, never
  from parsing footnote text.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field
from decimal import Decimal

from integrations.http import HttpError, Transport, urllib_transport

BASE_URL = "https://hts.usitc.gov/reststop/"
USER_AGENT = "truemargin-hts/1.0"
CH99_REF = re.compile(r"99\d{2}\.\d{2}\.\d{2}")
_DIGITS = re.compile(r"\D")


class HtsApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class Article:
    htsno: str               # as the schedule prints it: 4, 6, 8 or 10 digits with dots
    indent: int
    description: str
    general: str             # this line's own rate, often empty below 8 digits
    special: str
    other: str
    units: tuple[str, ...]
    footnote_refs: tuple[str, ...] = ()

    @property
    def digits(self) -> str:
        return _DIGITS.sub("", self.htsno)


@dataclass(frozen=True)
class Line:
    """A 10-digit line with the rate it actually carries (its own or inherited)."""
    htsno: str
    description: str          # the path of descriptions from the heading down, joined
    general: str
    rate_from: str            # the line whose rate this is
    units: tuple[str, ...]
    chapter99: tuple[str, ...] = field(default_factory=tuple)


def parse(records) -> list[Article]:
    if not isinstance(records, list):
        raise HtsApiError(f"expected a JSON array of articles, got {type(records).__name__}")
    out = []
    for r in records:
        if not isinstance(r, dict) or "htsno" not in r:
            raise HtsApiError("an article without htsno: the reply is not the HTS export format")
        refs: list[str] = []
        for fn in r.get("footnotes") or []:
            refs.extend(CH99_REF.findall(str(fn.get("value", ""))))
        try:
            indent = int(r.get("indent") or 0)
        except (TypeError, ValueError):
            indent = 0
        out.append(Article(
            htsno=str(r.get("htsno") or "").strip(), indent=indent,
            description=re.sub(r"<[^>]+>", "", str(r.get("description") or "")).strip(),
            general=str(r.get("general") or "").strip(), special=str(r.get("special") or "").strip(),
            other=str(r.get("other") or "").strip(),
            units=tuple(str(u) for u in (r.get("units") or [])), footnote_refs=tuple(dict.fromkeys(refs))))
    return out


def lines(articles: list[Article]) -> list[Line]:
    """Every 10-digit line with its rate carried down from the nearest rated line above it.

    Articles come in schedule order. A stack of (indent, article) gives each line its ancestors:
    the description path, and the closest ancestor (or itself) that prints a General rate."""
    stack: list[Article] = []
    out = []
    for a in articles:
        while stack and stack[-1].indent >= a.indent:
            stack.pop()
        stack.append(a)
        if len(a.digits) != 10:
            continue
        rated = next((s for s in reversed(stack) if s.general and s.htsno), None)
        if rated is None:
            continue
        number = f"{a.digits[:4]}.{a.digits[4:6]}.{a.digits[6:]}"
        refs = tuple(dict.fromkeys(r for s in stack for r in s.footnote_refs))
        out.append(Line(number, ": ".join(s.description for s in stack if s.description), rated.general,
                        rated.htsno, a.units, refs))
    return out


class HtsClient:
    def __init__(self, transport: Transport | None = None, *, base_url: str = BASE_URL):
        if not base_url.startswith("https://"):
            raise HtsApiError("the HTS base URL must be https")
        self.transport = transport or urllib_transport(20.0)
        self.base_url = base_url

    def _get(self, path: str, params: dict) -> list[Article]:
        url = self.base_url + path + "?" + urllib.parse.urlencode(params)
        r = self.transport("GET", url, {"Accept": "application/json", "User-Agent": USER_AGENT}, None)
        if r.status != 200:
            raise HttpError(r.status, r.body, url)
        try:
            body = json.loads(r.body, parse_float=Decimal)
        except ValueError as e:
            raise HtsApiError(f"not JSON from {url}: {e}") from e
        return parse(body)

    def search(self, keyword: str) -> list[Article]:
        return self._get("search", {"keyword": keyword})

    def export(self, start: str, end: str) -> list[Article]:
        """Articles from `start` to `end` inclusive, such as 9403 to 9404 (a heading and its lines)."""
        return self._get("exportList", {"from": start, "to": end, "format": "JSON", "styles": "false"})

    def line(self, htsno: str) -> Line:
        """One 10-digit line with its rate. Exports the 4-digit heading so the rate can be inherited."""
        digits = _DIGITS.sub("", htsno)
        if len(digits) != 10:
            raise HtsApiError(f"{htsno!r} is not a 10-digit HTS number")
        heading = digits[:4]
        found = [ln for ln in lines(self.export(heading, f"{heading}.99.9999")) if _DIGITS.sub("", ln.htsno) == digits]
        if not found:
            raise HtsApiError(f"{htsno} is not in the schedule")
        return found[0]
