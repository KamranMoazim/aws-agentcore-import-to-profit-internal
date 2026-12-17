"""Lambda code without Docker: copy the handler plus the shared packages it imports.

Each function gets its own folder under .build/ so its asset hash only changes when its
own code (or the shared packages) change.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from aws_cdk import aws_lambda as lambda_

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / ".build" / "lambda"
SHARED = ("truemargin", "db", "integrations")
_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "tests")


def lambda_code(handler_dir: str, shared: tuple[str, ...] = SHARED) -> lambda_.Code:
    src = ROOT / "lambdas" / handler_dir
    out = BUILD / handler_dir
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(src, out, ignore=_IGNORE)
    for pkg in shared:
        if not (ROOT / pkg).is_dir():
            continue
        shutil.copytree(ROOT / pkg, out / pkg, ignore=_IGNORE)
    return lambda_.Code.from_asset(str(out))
