"""Gateway target "triage-read": the triage agent's five read tools.

The AgentCore Gateway invokes this Lambda with the tool's arguments as the event and the tool name
in the client context ("triage-read___get_shipment"). It reads through the Data API and returns
records with refs. It serves no write: propose_resolution is a separate Lambda and target, so a
policy on the Gateway (day 23) can treat reading and proposing differently.
"""
from __future__ import annotations

import json
import logging

from db import exceptions_repo, triage_repo
from db.runtime import data_api_from_env
from truemargin.triage import tools

log = logging.getLogger()
_db = None


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def tool_from(context) -> str:
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    return tools.tool_name(custom.get("bedrockAgentCoreToolName", ""))


def run(name: str, args: dict, db) -> dict:
    if name not in tools.READ_TOOLS:
        raise PermissionError(f"{name} is not a read tool")
    args = tools.validate_args(name, args)
    if name == "get_exception":
        return triage_repo.get_exception(db, args["exception_id"])
    if name == "get_documents":
        return triage_repo.get_documents(db, args["exception_id"])
    if name == "get_purchase_order":
        return triage_repo.get_purchase_order(db, args["po_number"])
    if name == "get_shipment":
        return triage_repo.get_shipment(db, args["shipment_ref"])
    return triage_repo.get_supplier_history(db, args["supplier_code"], args.get("exclude_exception_id"))


def handler(event, context=None):
    try:
        name = tool_from(context)
        out = run(name, event if isinstance(event, dict) else {}, database())
    except (KeyError, ValueError, PermissionError, exceptions_repo.NotFound) as e:
        return {"error": str(e).strip("'\"")}
    log.info(json.dumps({"tool": name, "refs": len(json.dumps(out, default=str))}))
    return json.loads(json.dumps(out, default=str))
