#!/usr/bin/env python3
"""Run the Mercury client against the Mercury sandbox and save what it says (day 26).

Needs a sandbox account (https://sandbox.mercury.com/signup) and a custom API token with the
RequestSendMoney scope, created in the sandbox dashboard under Settings > API Tokens:

    MERCURY_TOKEN=secret-token:... MERCURY_ACCOUNT_ID=<uuid> MERCURY_RECIPIENT_ID=<uuid> \
        python3 scripts/live_mercury.py [--create]

Without --create it only reads (the recipient, the list of send-money requests). With --create
it queues one $1.00 ACH approval request, sends the same request again with the same
idempotency key, and reads it back, then writes every response to
tests/fixtures/mercury/live/ so the recorded fixtures can be compared with the real ones.
Nothing is released: a person approves or rejects the request in the sandbox web app.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from integrations.mercury import SANDBOX, MercuryClient  # noqa: E402

OUT = ROOT / "tests" / "fixtures" / "mercury" / "live"


def save(name: str, payload) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(payload, indent=2, default=str))
    print(f"saved {name}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--create", action="store_true", help="queue one $1.00 ACH approval request")
    args = ap.parse_args()
    client = MercuryClient(os.environ["MERCURY_TOKEN"], base_url=os.environ.get("MERCURY_BASE_URL", SANDBOX))
    account, recipient = os.environ["MERCURY_ACCOUNT_ID"], os.environ["MERCURY_RECIPIENT_ID"]
    save("recipient", client.get_recipient(recipient))
    save("list_requests", client.list_send_money_requests(account_id=account, limit=10))
    if args.create:
        key = f"truemargin:live-test:{uuid.uuid4()}"
        first = client.request_send_money(account, recipient_id=recipient, amount=Decimal("1.00"),
                                          idempotency_key=key, note="TrueMargin sandbox test")
        save("request_send_money", first)
        again = client.request_send_money(account, recipient_id=recipient, amount=Decimal("1.00"),
                                          idempotency_key=key, note="TrueMargin sandbox test")
        save("request_send_money_same_key", again)
        print("same request both times:", first.get("requestId") == again.get("requestId"))
        save("get_request", client.get_send_money_request(first["requestId"]))
        save("find_request", client.find_request(account, key))


if __name__ == "__main__":
    main()
