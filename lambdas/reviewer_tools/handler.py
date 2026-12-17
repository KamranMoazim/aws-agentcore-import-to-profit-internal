"""The document reviewer agent's tools, behind the AgentCore Gateway (day 5).

The Gateway calls this Lambda with the tool's arguments as the event and the tool's name in the
client context (`bedrockAgentCoreToolName`, as "<target>___<tool>"). There are three tools and all
of them read. The function's role can call the Data API's ExecuteStatement only (no transactions,
no batches) with the reader secret, which logs in as truemargin_reader: a role that can SELECT and
nothing else. An unknown tool name is refused, not guessed at.
"""
from __future__ import annotations

import json
import re

from db import reviewer_repo
from db.runtime import data_api_from_env

_db = None
DOC_ID = re.compile(r"^\d{1,12}$")
PO = re.compile(r"^PO-\d{4,}$", re.I)


def database():
    global _db
    if _db is None:
        _db = data_api_from_env()
    return _db


def tool_name(context) -> str:
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    name = custom.get("bedrockAgentCoreToolName", "")
    return name.split("___", 1)[-1]


def _doc_id(args: dict) -> int:
    raw = str(args.get("documentId", "")).strip()
    if not DOC_ID.match(raw):
        raise ValueError("documentId must be a whole number")
    return int(raw)


TOOLS = {
    "get_document": lambda db, a: reviewer_repo.get_document(db, _doc_id(a)),
    "get_fields": lambda db, a: reviewer_repo.get_fields(db, _doc_id(a)),
    "get_po": lambda db, a: reviewer_repo.get_po(db, _po(a)),
}


def _po(args: dict) -> str:
    raw = str(args.get("poNumber", "")).strip()
    if not PO.match(raw):
        raise ValueError("poNumber looks like PO-1042")
    return raw.upper()


def handler(event, context=None):
    name = tool_name(context)
    fn = TOOLS.get(name)
    if fn is None:
        return {"error": f"unknown tool {name!r}; this target offers {sorted(TOOLS)} and all of them only read"}
    try:
        return json.loads(json.dumps(fn(database(), event or {}), default=str))
    except (ValueError, reviewer_repo.NotFound) as e:
        return {"error": str(e)}
