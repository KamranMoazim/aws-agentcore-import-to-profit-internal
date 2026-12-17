"""List what must be removed or scrubbed before the public copy (day 30, docs/public-release.md).

    python3 scripts/public_release.py --dry-run            the summary and every hit that needs action
    python3 scripts/public_release.py --dry-run --json     the same, as JSON
    python3 scripts/public_release.py --dry-run --all      include the hits that are fine (keep)

There is no other mode: it reads, it never writes. Exit 1 when something must still be removed or
scrubbed, so it can gate the copy.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from truemargin.evidence import release  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", required=True, help="required: list only, change nothing")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all", action="store_true", help="also list the hits marked keep")
    ap.add_argument("--root", type=Path, default=ROOT)
    a = ap.parse_args(argv)
    hits = release.scan(a.root)
    shown = [h for h in hits if a.all or h.action != "keep"]
    s = release.summary(hits)
    if a.json:
        print(json.dumps({"summary": s, "hits": [h.as_dict() for h in shown]}, indent=2))
    else:
        print("dry run: nothing was changed")
        print("  " + ", ".join(f"{k} {v}" for k, v in s["actions"].items()) + f" (in {s['files']} files)")
        for h in shown:
            print(f"  {h.action:<6} {h.path}{':' + str(h.line) if h.line else ''}  [{h.rule}] {h.detail}")
    return 1 if s["actions"]["remove"] or s["actions"]["scrub"] else 0


if __name__ == "__main__":
    sys.exit(main())
