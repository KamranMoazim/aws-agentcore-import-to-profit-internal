#!/usr/bin/env python3
"""Run the day 11 Cin7 Core client against a real account (the 14-day trial), read only.

    export CIN7_ACCOUNT_ID=...            # Cin7 Core > Integrations > API > your application
    export CIN7_APPLICATION_KEY=...
    python3 scripts/live_cin7.py --days 7                       # what the poll would see
    python3 scripts/live_cin7.py --days 7 --record /tmp/cin7    # and save each exchange

Or `--secret-arn arn:aws:secretsmanager:...` to read the same JSON secret the Lambda reads.

Only GET calls: purchaseList, advanced-purchase for each purchase with stock received, and
ref/productavailability. It writes nothing to Cin7 and nothing to the database. Recordings
have the same shape as tests/fixtures/cin7/*.json; check them for real names and ids before
committing any (PLAN.md, "Public release"). The application key is never printed or recorded.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from integrations.cin7.client import BASE_URL, Cin7Client, Credentials, Response, UrllibTransport  # noqa: E402
from integrations.cin7.receipts import parse_advanced_purchase, stock_level  # noqa: E402

SECRET_HEADERS = {"api-auth-applicationkey", "api-auth-accountid"}


class Recorder:
    """Passes calls to the real transport and keeps request and response, without the auth headers."""

    def __init__(self, inner):
        self.inner = inner
        self.exchanges: list[dict] = []

    def send(self, method, url, headers) -> Response:
        import urllib.parse
        r = self.inner.send(method, url, headers)
        parts = urllib.parse.urlsplit(url[len(BASE_URL):])
        try:
            body = json.loads(r.body or b"{}")
        except ValueError:
            body = r.body.decode("utf-8", "replace")
        self.exchanges.append({
            "request": {"method": method, "path": parts.path,
                        "query": {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}},
            "response": {"status": r.status, "headers": {k: v for k, v in r.headers.items()
                                                         if k.lower() not in SECRET_HEADERS},
                         "body": body}})
        return r


def credentials(args) -> Credentials | None:
    if args.secret_arn:
        import boto3
        value = boto3.client("secretsmanager").get_secret_value(SecretId=args.secret_arn)["SecretString"]
        return Credentials.from_secret_string(value)
    account, key = os.environ.get("CIN7_ACCOUNT_ID"), os.environ.get("CIN7_APPLICATION_KEY")
    return Credentials(account, key) if account and key else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=7, help="purchases changed in the last N days")
    ap.add_argument("--secret-arn", help="read credentials from this Secrets Manager secret")
    ap.add_argument("--record", help="folder to write the exchanges to, as JSON")
    ap.add_argument("--location", help="limit stock on hand to one Cin7 location")
    args = ap.parse_args(argv)

    creds = credentials(args)
    if creds is None or not creds.configured:
        print("set CIN7_ACCOUNT_ID and CIN7_APPLICATION_KEY, or pass --secret-arn", file=sys.stderr)
        return 2
    transport = Recorder(UrllibTransport())
    client = Cin7Client(creds, transport)
    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    print(f"Cin7 account {creds.account_id}: purchases changed since {since:%Y-%m-%d %H:%M} UTC")
    for row in client.purchase_list(updated_since=since):
        print(f"  {row.get('OrderNumber')}: {row.get('Status')}, stock received {row.get('StockReceivedStatus')}")
        if str(row.get("StockReceivedStatus") or "").upper() in {"NOT AVAILABLE", "VOIDED"}:
            continue
        parsed = parse_advanced_purchase(client.advanced_purchase(str(row["ID"])))
        for r in parsed.receipts:
            lines = ", ".join(f"{ln.sku} {ln.received}" + (f" ({ln.damaged} damaged)" if ln.damaged else "")
                              for ln in r.lines)
            print(f"    receipt {r.task_id} on {r.received_on}: {lines}  hash {r.content_hash[:12]}")
        for d in parsed.drafts:
            print(f"    draft {d} (not a receipt yet)")
        for p in parsed.problems:
            print(f"    could not read {p}")
    levels = [stock_level(r) for r in client.product_availability(location=args.location)]
    print(f"Stock on hand: {len(levels)} rows, {sum(s.on_hand for s in levels)} units")
    print(f"{client.calls} calls")
    if args.record:
        out = Path(args.record)
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"live_{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.json"
        path.write_text(json.dumps({"note": "recorded live from a Cin7 Core trial account",
                                    "exchanges": transport.exchanges}, indent=2, default=str) + "\n")
        print(f"recorded {len(transport.exchanges)} exchanges to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
