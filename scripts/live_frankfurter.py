#!/usr/bin/env python3
"""Run the day 18 Frankfurter client against the real API. No key, read only.

    python3 scripts/live_frankfurter.py --from 2026-10-17 --to 2026-10-24
    python3 scripts/live_frankfurter.py --from 2026-10-17 --to 2026-10-24 --record /tmp/fx

Prints the ECB USD/CNY reference rate for each publication day in the range. With --record it
saves the exchange in the shape of tests/fixtures/frankfurter/*.json, so the schema-built
fixtures can be replaced with real ones. It writes nothing to the database.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from integrations.frankfurter.client import BASE_URL, FrankfurterClient, Response, UrllibTransport  # noqa: E402


class Recorder:
    def __init__(self, inner):
        self.inner = inner
        self.exchanges: list[dict] = []

    def send(self, method, url, headers) -> Response:
        res = self.inner.send(method, url, headers)
        parsed = urllib.parse.urlsplit(url[len(BASE_URL):])
        body = res.body.decode(errors="replace")
        try:
            body = json.loads(body)
        except ValueError:
            pass
        self.exchanges.append({
            "request": {"method": method, "path": parsed.path,
                        "query": {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}},
            "response": {"status": res.status, "headers": {"Content-Type": res.headers.get("content-type", "")},
                         "body": body}})
        return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", dest="end", required=True)
    ap.add_argument("--quote", default="CNY")
    ap.add_argument("--record", type=Path)
    args = ap.parse_args()
    rec = Recorder(UrllibTransport())
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    for r in FrankfurterClient(rec).rates(start, end, quote=args.quote):
        print(f"{r.rate_date}  1 {r.base} = {r.rate} {r.quote}  ({r.provider})")
    if args.record:
        args.record.mkdir(parents=True, exist_ok=True)
        out = args.record / f"rates_{start}_{end}.json"
        out.write_text(json.dumps({"exchanges": rec.exchanges}, indent=1) + "\n")
        print(f"recorded {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
