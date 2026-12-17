#!/usr/bin/env python3
"""Run the running example through real Titan Text Embeddings V2 and print the similarities.

Needs AWS credentials with bedrock:InvokeModel on amazon.titan-embed-text-v2:0 in your region.
It sends only the item descriptions below (no names, no prices), about 300 tokens in all.

    python3 scripts/live_titan.py                  print the table
    python3 scripts/live_titan.py --record         also write tests/fixtures/bedrock/live_similarities.json

Use the table to set MIN_SIMILARITY in truemargin/sku_match.py for real vectors: the test
embedder's numbers are not Titan's.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from db.items_repo import item_text_of, sku_text  # noqa: E402
from integrations import titan  # noqa: E402


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b))


def main(record: bool) -> None:
    example = ROOT / "tests" / "fixtures" / "example"
    master = json.loads((example / "master.json").read_text())
    quote = json.loads((example / "quote_fsly_q261120.json").read_text())
    skus = {k["sku"]: sku_text(k["name"], k.get("description", "")) for k in master["skus"]}
    lines = {i["code"]: item_text_of(i["description"]) for i in master["supplier_items"]}
    lines.update({ln["item_code"]: item_text_of(ln["description"]) for ln in quote["lines"]})
    emb = titan.from_env()
    sv = {k: emb.embed(t) for k, t in skus.items()}
    out = {}
    print("item".ljust(16) + "".join(k.rjust(16) for k in skus))
    for code, text in lines.items():
        v = emb.embed(text)
        out[code] = {k: round(cosine(v, s), 3) for k, s in sv.items()}
        print(code.ljust(16) + "".join(f"{out[code][k]:16.3f}" for k in skus))
    print(f"\n{emb.tokens_used} input tokens")
    if record:
        path = ROOT / "tests" / "fixtures" / "bedrock" / "live_similarities.json"
        path.write_text(json.dumps({"model": emb.model_id, "similarities": out}, indent=2) + "\n")
        print(f"wrote {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main("--record" in sys.argv)
