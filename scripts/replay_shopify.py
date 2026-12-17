"""Send the December Shopify webhooks (tests/fixtures/shopify/december_events.json) to the
truemargin-sales queue, as the partner event bus rule would.

An aws.partner/... event can't be put on a bus with PutEvents (the source is reserved for the
partner), so to try the sales side without a Shopify store, the envelopes go straight onto the
queue the rule feeds. With a dev store connected, create orders in the store instead.

    python3 scripts/replay_shopify.py --upto 5
    python3 scripts/replay_shopify.py --only 6
"""
from __future__ import annotations

import argparse
import json
import pathlib

import boto3

FIXTURE = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "shopify" / "december_events.json"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--queue", default="truemargin-sales")
    ap.add_argument("--upto", type=int, help="send events 1..N")
    ap.add_argument("--only", type=int, help="send event N only")
    args = ap.parse_args()
    events = json.loads(FIXTURE.read_text())["events"]
    picked = [events[args.only - 1]] if args.only else events[: args.upto or len(events)]
    sqs = boto3.client("sqs")
    url = sqs.get_queue_url(QueueName=args.queue)["QueueUrl"]
    for ev in picked:
        meta = ev["detail"]["metadata"]
        sqs.send_message(QueueUrl=url, MessageBody=json.dumps(ev))
        print(f"sent {meta['X-Shopify-Topic']:15} {ev['detail']['payload'].get('name') or ev['detail']['payload']['id']}")


if __name__ == "__main__":
    main()
