"""Gateway target "supplier-comms": the comms agent's two tools.

get_letter_facts reads what a letter may say; save_draft checks a draft and stores it for a person.
Neither sends, and neither takes a recipient: the address is copied from the supplier master when a
person presses send, in the comms API, which is the only code with SES rights.
"""
from __future__ import annotations

import json
import logging

from db import comms_repo, exceptions_repo
from db.runtime import data_api_from_env
from truemargin.comms import letters, tools

log = logging.getLogger()
AGENT = "agent:supplier-comms"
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
    args = tools.validate_args(name, args)
    if name == "get_letter_facts":
        return comms_repo.letter_facts(db, args["exception_id"], args["kind"])
    draft = letters.Draft(args["subject_en"], args["body_en"], args.get("subject_zh", ""), args.get("body_zh", ""))
    return comms_repo.save_draft(db, args["exception_id"], args["kind"], args["facts_hash"], draft, AGENT)


def handler(event, context=None):
    try:
        name = tool_from(context)
        out = run(name, event if isinstance(event, dict) else {}, database())
    except (KeyError, ValueError, letters.LetterError, comms_repo.NotFound, exceptions_repo.NotFound) as e:
        return {"error": str(e).strip("'\"")}
    log.info(json.dumps({"tool": name, "saved": out.get("saved")}))
    return json.loads(json.dumps(out, default=str))
