"""Master and house bills of lading, and which number a tracker can follow.

A consolidated FCL like SHP-1042 has two bills of lading:

* The **master B/L** (MBL) is the ocean carrier's. The carrier issued it to the forwarder, who
  is the shipper on it, with the forwarder's agent at destination as consignee. Carrier systems,
  terminals and tracking services know this number.
* The **house B/L** (HBL) is the forwarder's (an NVOCC's). It names the factory as shipper and
  the importer as consignee, and it's the one the importer receives. The carrier has never
  heard of it.

So the importer holds a number nobody can track. Terminal49 tracks a master B/L with the
carrier's SCAC, a booking number, or a container number. Sending it the HBL fails with
``not_found`` days later. Checking the shape first is cheaper.

Many carriers start their B/L numbers with their SCAC (ONEY..., MEDU..., COSU..., HLCU...).
Some don't (Maersk uses digits). So a prefix that doesn't match is a warning, not an error.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_SCAC = re.compile(r"^[A-Z]{2,4}$")
_BL = re.compile(r"^[A-Z0-9]{6,20}$")

# Carriers whose B/L numbers start with their SCAC, and a few that don't. Illustrative, not complete.
PREFIXED = {"ONEY", "MEDU", "COSU", "HLCU", "CMDU", "EGLV", "OOLU", "YMLU", "HDMU", "ZIMU"}
UNPREFIXED = {"MAEU": "digits only", "MSCU": "MEDU prefix, not MSCU"}


class Invalid(ValueError):
    pass


@dataclass(frozen=True)
class TrackingRequest:
    request_type: str       # bill_of_lading, booking_number, container
    request_number: str
    scac: str | None
    warnings: tuple[str, ...] = ()


def normalize(number: str) -> str:
    return re.sub(r"[\s\-./]", "", number.strip().upper())


def scac(code: str) -> str:
    c = code.strip().upper()
    if not _SCAC.match(c):
        raise Invalid(f"{code!r} is not a SCAC: 2 to 4 letters, like ONEY")
    return c


def tracking_request(*, mbl: str | None, hbl: str | None, carrier_scac: str | None,
                     forwarder_prefixes: tuple[str, ...] = ()) -> TrackingRequest:
    """What to send Terminal49 for this shipment. The house B/L is never sent."""
    if not mbl:
        if hbl:
            raise Invalid(f"only the house B/L {hbl} is known. Ask the forwarder for the carrier's master B/L "
                          "(or the booking number); trackers follow the carrier's number, not the forwarder's")
        raise Invalid("no master B/L yet")
    number = normalize(mbl)
    if not _BL.match(number):
        raise Invalid(f"{mbl!r} doesn't look like a bill of lading number")
    if hbl and normalize(hbl) == number:
        raise Invalid("the master and house B/L numbers are the same: one of them was copied into the other")
    if any(number.startswith(p) for p in forwarder_prefixes):
        raise Invalid(f"{mbl} starts with the forwarder's prefix: it is probably the house B/L")
    if not carrier_scac:
        raise Invalid("the carrier's SCAC is needed to track a master B/L")
    code = scac(carrier_scac)
    warnings = []
    if code in PREFIXED and not number.startswith(code):
        warnings.append(f"{code} bills usually start with {code}; {number} doesn't. Check it is the master B/L")
    return TrackingRequest("bill_of_lading", number, code, tuple(warnings))
