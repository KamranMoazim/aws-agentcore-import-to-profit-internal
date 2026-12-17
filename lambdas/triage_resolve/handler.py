"""Gateway target "triage-resolve": settle a small variance without a person, inside the decision rights.

The Gateway's Cedar policy has already allowed this call on the numbers the agent sent. This code
does not trust them: `triage_repo.resolve_within_tolerance` re-reads the real ones, applies the same
limits plus the supplier count and the fleet's daily cap, and records the settlement for
system:decision-rights. Anything outside the limits stays with a person; the agent can propose it.
"""
from __future__ import annotations

import os

from db import exceptions_repo, triage_repo
from db.runtime import data_api_from_env
from truemargin.triage import tools

_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def run(name: str, args: dict, db) -> dict:
    if name != "resolve_within_tolerance":
        raise PermissionError(f"{name} is not served here")
    a = tools.validate_args(name, args)
    out = triage_repo.resolve_within_tolerance(
        db, a["exception_id"], a["exception_type"], a["variance_bp"], a["amount_usd_minor"], a["reasoning"],
        a["evidence"], model_id=os.environ.get("MODEL_ID", ""))
    return {"resolved": True, "decisionRecordId": out["id"], "hash": out["hash"], "policyId": out["policyId"],
            "status": "resolved", "message": "Settled as an accepted variance inside the decision rights."}


def handler(event, context=None):
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    try:
        name = tools.tool_name(custom.get("bedrockAgentCoreToolName", ""))
        return run(name, event if isinstance(event, dict) else {}, database())
    except triage_repo.Refused as e:
        return {"resolved": False, "refused": str(e), "next": "propose_resolution, so a person decides"}
    except (KeyError, ValueError, PermissionError, exceptions_repo.NotFound) as e:
        return {"resolved": False, "error": str(e).strip("'\"")}
