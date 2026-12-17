"""Gateway target "triage-propose": the triage agent's only write.

It appends a decision record and moves the exception to proposed, or says why it would not. It
cannot resolve, dismiss, approve or pay: those paths are not in this code, and the lifecycle refuses
them for an agent anyway.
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
    if name != "propose_resolution":
        raise PermissionError(f"{name} is not served here")
    a = tools.validate_args(name, args)
    record = triage_repo.propose_resolution(
        db, a["exception_id"], a["resolution"], a["reasoning"], a["evidence"], a.get("details") or {},
        model_id=os.environ.get("MODEL_ID", ""))
    return {"proposed": True, "decisionRecordId": record["id"], "hash": record["hash"],
            "status": "proposed", "leftForApprover": record["leftForApprover"],
            "message": "A person decides. Nothing was resolved."}


def handler(event, context=None):
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    try:
        name = tools.tool_name(custom.get("bedrockAgentCoreToolName", ""))
        return run(name, event if isinstance(event, dict) else {}, database())
    except triage_repo.Refused as e:
        return {"proposed": False, "refused": str(e)}
    except (KeyError, ValueError, PermissionError, exceptions_repo.NotFound) as e:
        return {"proposed": False, "error": str(e).strip("'\"")}
