"""Write the Terminal49 fixtures for SHP-1042's container (tests/fixtures/terminal49/).

These are not captured from a live account. They follow the shapes in Terminal49's API
reference (JSON:API documents, webhook notifications with ``included`` resources), filled with
the running example: carrier ONE (SCAC ONEY), master B/L ONEYSZXF07316500, house B/L
BWFNYC2611087, container ONEU7039187, Yantian to Newark with an unplanned transshipment in
Busan. Ids are stable UUIDs so the files don't change between runs.

The webhooks come in the order they "arrive", which is not the order things happened:
the departure is delivered twice (a retry), and Newark reports the discharge before the
arrival. Run: python3 scripts/make_terminal49_fixtures.py
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "terminal49"
NS = uuid.UUID("6f1c2a3e-1042-4c1d-9b11-000000000042")


def uid(name: str) -> str:
    return str(uuid.uuid5(NS, name))


MBL, HBL, SCAC, BOX = "ONEYSZXF07316500", "BWFNYC2611087", "ONEY", "ONEU7039187"
SHIPMENT_ID, CONTAINER_ID = uid("shipment"), uid("container")
PORTS = {
    "CNYTN": ("Yantian", "CN", "Asia/Shanghai"),
    "KRPUS": ("Busan", "KR", "Asia/Seoul"),
    "USEWR": ("Newark", "US", "America/New_York"),
}
VESSELS = {"MERIDIAN HARMONY": "9800001", "MERIDIAN VALOR": "9800002"}

# (event, timestamp with the port's offset, locode, vessel, voyage)
EVENTS = [
    ("empty_out", "2026-10-26T09:10:00+08:00", "CNYTN", None, None),
    ("full_in", "2026-10-29T16:45:00+08:00", "CNYTN", None, None),
    ("vessel_loaded", "2026-11-03T14:20:00+08:00", "CNYTN", "MERIDIAN HARMONY", "071E"),
    ("vessel_departed", "2026-11-04T06:05:00+08:00", "CNYTN", "MERIDIAN HARMONY", "071E"),
    ("transshipment_arrived", "2026-11-07T22:30:00+09:00", "KRPUS", "MERIDIAN HARMONY", "071E"),
    ("transshipment_discharged", "2026-11-08T04:15:00+09:00", "KRPUS", "MERIDIAN HARMONY", "071E"),
    ("transshipment_loaded", "2026-11-10T19:40:00+09:00", "KRPUS", "MERIDIAN VALOR", "204E"),
    ("transshipment_departed", "2026-11-11T02:00:00+09:00", "KRPUS", "MERIDIAN VALOR", "204E"),
    ("vessel_arrived", "2026-12-03T21:50:00-05:00", "USEWR", "MERIDIAN VALOR", "204E"),
    ("vessel_berthed", "2026-12-04T05:30:00-05:00", "USEWR", "MERIDIAN VALOR", "204E"),
    ("vessel_discharged", "2026-12-04T11:25:00-05:00", "USEWR", "MERIDIAN VALOR", "204E"),
    ("available", "2026-12-05T08:00:00-05:00", "USEWR", None, None),
    ("full_out", "2026-12-10T13:05:00-05:00", "USEWR", None, None),
    ("empty_in", "2026-12-16T10:40:00-05:00", "USEWR", None, None),
]
# When each event "reaches" TrueMargin: (event, received at). Discharged before arrived.
RECEIVED = ["empty_out", "full_in", "vessel_loaded", "vessel_departed", "vessel_departed",
            "transshipment_arrived", "transshipment_discharged", "transshipment_loaded", "transshipment_departed",
            "vessel_discharged", "vessel_arrived", "vessel_berthed", "available", "full_out", "empty_in"]

# The carrier's ETA for Newark as it moved: original, after the roll, after Busan, final.
ETAS = [
    ("2026-10-22T10:00:00Z", "2026-11-28T08:00:00-05:00"),   # at booking: sailing Oct 28
    ("2026-11-02T03:00:00Z", "2026-11-30T08:00:00-05:00"),   # rolled to the next sailing
    ("2026-11-08T12:00:00Z", "2026-12-02T08:00:00-05:00"),   # unplanned transshipment in Busan
    ("2026-11-29T15:00:00Z", "2026-12-03T22:00:00-05:00"),   # final, a few days out
]
LFD = "2026-12-08"


def port(locode: str) -> dict:
    name, country, tz = PORTS[locode]
    return {"id": uid("port-" + locode), "type": "port",
            "attributes": {"name": name, "code": locode, "state_abbr": None, "country_code": country,
                           "time_zone": tz}}


def vessel(name: str) -> dict:
    return {"id": uid("vessel-" + name), "type": "vessel",
            "attributes": {"name": name, "imo": VESSELS[name], "mmsi": None}}


def container(**extra) -> dict:
    a = {"number": BOX, "seal_number": "BWF2610817", "equipment_type": "dry", "equipment_length": 40,
         "equipment_height": "high_cube", "pod_arrived_at": None, "pod_discharged_at": None,
         "pod_full_out_at": None, "pickup_lfd": None}
    a.update(extra)
    return {"id": CONTAINER_ID, "type": "container", "attributes": a,
            "relationships": {"shipment": {"data": {"id": SHIPMENT_ID, "type": "shipment"}}}}


def shipment(eta: str | None = None, original: str | None = None) -> dict:
    return {"id": SHIPMENT_ID, "type": "shipment",
            "attributes": {"bill_of_lading_number": MBL, "shipping_line_scac": SCAC,
                           "shipping_line_name": "Ocean Network Express", "port_of_lading_locode": "CNYTN",
                           "port_of_discharge_locode": "USEWR", "pod_eta_at": eta, "pod_original_eta_at": original,
                           "ref_numbers": ["SHP-1042"]},
            "relationships": {"containers": {"data": [{"id": CONTAINER_ID, "type": "container"}]}}}


def transport_event(i: int) -> dict:
    code, at, locode, vname, voyage = EVENTS[i]
    rel = {"shipment": {"data": {"id": SHIPMENT_ID, "type": "shipment"}},
           "container": {"data": {"id": CONTAINER_ID, "type": "container"}},
           "location": {"data": {"id": uid("port-" + locode), "type": "port"}},
           "vessel": {"data": {"id": uid("vessel-" + vname), "type": "vessel"} if vname else None}}
    return {"id": uid("te-" + code), "type": "transport_event",
            "attributes": {"event": "container.transport." + code, "created_at": at, "timestamp": at,
                           "voyage_number": voyage, "location_locode": locode,
                           "timezone": PORTS[locode][2], "data_source": "shipping_line", "invalidated_at": None},
            "relationships": rel}


def notification(nid: str, event: str, created_at: str, ref: dict, included: list[dict]) -> dict:
    return {"data": {"id": nid, "type": "webhook_notification",
                     "attributes": {"id": nid, "event": event, "delivery_status": "pending", "created_at": created_at},
                     "relationships": {"reference_object": {"data": ref},
                                       "webhook": {"data": {"id": uid("webhook"), "type": "webhook"}}}},
            "included": included}


def tracking_request(number: str, rtype: str, status: str, failed: str | None = None, tracked: bool = False) -> dict:
    d = {"id": uid("tr-" + number), "type": "tracking_request",
         "attributes": {"request_number": number, "request_type": rtype, "scac": SCAC, "ref_numbers": ["SHP-1042"],
                        "status": status, "failed_reason": failed, "created_at": "2026-11-01T09:00:00Z",
                        "updated_at": "2026-11-01T09:20:00Z", "is_retrying": False, "retry_count": 0},
         "relationships": {"tracked_object": {"data": {"id": SHIPMENT_ID, "type": "shipment"} if tracked else None}}}
    return {"data": d}


def write(name: str, doc) -> None:
    path = OUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n")


def main() -> None:
    # Tracking requests: the house B/L fails, the master B/L works.
    write("api/tracking_request_hbl_pending.json", tracking_request(HBL, "bill_of_lading", "pending"))
    write("api/tracking_request_hbl_failed.json", tracking_request(HBL, "bill_of_lading", "failed", "not_found"))
    write("api/tracking_request_mbl_pending.json", tracking_request(MBL, "bill_of_lading", "pending"))
    write("api/tracking_request_mbl_created.json", tracking_request(MBL, "bill_of_lading", "created", tracked=True))
    write("api/shipment.json", {"data": shipment(ETAS[-1][1], ETAS[0][1]), "included": [container()]})

    # Transport events as a poll sees them: in real order, two pages.
    idx = list(range(len(EVENTS)))
    pages = [idx[:8], idx[8:]]
    for n, page in enumerate(pages, start=1):
        included = [port(l) for l in PORTS] + [vessel(v) for v in VESSELS] + [container()]
        nxt = (f"https://api.terminal49.com/v2/containers/{CONTAINER_ID}/transport_events"
               f"?include=location%2Cvessel&page%5Bnumber%5D={n + 1}") if n < len(pages) else None
        write(f"api/transport_events_page{n}.json",
              {"data": [transport_event(i) for i in page], "included": included,
               "links": {"self": "", "next": nxt}, "meta": {"total": len(EVENTS)}})

    # Webhooks in the order they arrive.
    seq = []
    write("webhooks/00_tracking_request_succeeded.json",
          notification(uid("wh-tr"), "tracking_request.succeeded", "2026-11-01T09:20:00Z",
                       {"id": uid("tr-" + MBL), "type": "tracking_request"},
                       [tracking_request(MBL, "bill_of_lading", "created", tracked=True)["data"],
                        shipment(ETAS[1][1], ETAS[0][1]), container()]))
    seq.append("00_tracking_request_succeeded.json")
    by_code = {e[0]: i for i, e in enumerate(EVENTS)}
    seen: dict[str, int] = {}
    for n, code in enumerate(RECEIVED, start=1):
        i = by_code[code]
        seen[code] = seen.get(code, 0) + 1
        te = transport_event(i)
        vname = EVENTS[i][3]
        extra = {}
        if code == "vessel_discharged":
            extra["pod_discharged_at"] = EVENTS[i][1]
        if code == "full_out":
            extra["pod_full_out_at"] = EVENTS[i][1]
        included = [te, container(**extra), shipment(), port(EVENTS[i][2])] + ([vessel(vname)] if vname else [])
        # A retry is the same notification again: same id, same body.
        nid = uid("wh-" + code)
        name = f"{n:02d}_{code}{'_retry' if seen[code] > 1 else ''}.json"
        write("webhooks/" + name, notification(nid, "container.transport." + code, EVENTS[i][1],
                                                {"id": te["id"], "type": "transport_event"}, included))
        seq.append(name)
    for k, (observed, eta) in enumerate(ETAS[1:], start=1):
        name = f"eta_{k}.json"
        write("webhooks/" + name, notification(uid(f"wh-eta-{k}"), "shipment.estimated.arrival", observed,
                                               {"id": SHIPMENT_ID, "type": "shipment"},
                                               [shipment(eta, ETAS[0][1]), port("USEWR")]))
    write("webhooks/lfd_changed.json",
          notification(uid("wh-lfd"), "container.pickup_lfd.changed", "2026-12-05T09:00:00-05:00",
                       {"id": CONTAINER_ID, "type": "container"},
                       [container(pickup_lfd=LFD + "T23:59:00-05:00"), shipment()]))
    write("webhooks/sequence.json", {"received_in_order": seq,
                                     "eta_updates": [f"eta_{k}.json" for k in range(1, len(ETAS))],
                                     "lfd": "lfd_changed.json"})


if __name__ == "__main__":
    main()
