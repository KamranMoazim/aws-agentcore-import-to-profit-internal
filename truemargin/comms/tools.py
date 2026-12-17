"""The comms agent's two tools, defined once for the Gateway target and its Lambda.

One reads the facts a letter is built on; one stores a draft. There is no tool that sends, and no
argument anywhere that names a recipient: the agent can't choose who gets a letter, and it can't
make one leave. A draft that fails the checks in truemargin.comms.letters is not stored; the agent
gets the problems back and may try again.
"""
from __future__ import annotations

from truemargin.comms import letters
from truemargin.triage.tools import SEPARATOR, Tool, _schema

TARGET = "supplier-comms"
_ID = {"type": "integer", "description": "The exception's id in the inbox"}
_KIND = {"type": "string", "description": f"The letter: one of {', '.join(letters.KINDS)}"}

TOOLS: tuple[Tool, ...] = (
    Tool("get_letter_facts",
         "The facts one letter is built on (PO, invoice, debit note number and amount, units short, dates), "
         "the language the supplier gets it in, what the letter asks for, and a facts_hash to pass back "
         "with the draft. Write only what these facts say.",
         {"exception_id": _ID, "kind": _KIND}, ("exception_id", "kind"), TARGET),
    Tool("save_draft",
         "Store a draft for a person to read, edit and send. It is checked first: every reference and amount "
         "must appear exactly, no number outside the facts, no bank details, payment promises, links or email "
         "addresses, and the Chinese version when the supplier gets one. If problems come back, nothing was "
         "stored; fix them and call again. Storing a draft sends nothing.",
         {"exception_id": _ID, "kind": _KIND,
          "facts_hash": {"type": "string", "description": "The facts_hash get_letter_facts returned"},
          "subject_en": {"type": "string", "description": "English subject, one line"},
          "body_en": {"type": "string", "description": "English body, plain text"},
          "subject_zh": {"type": "string", "description": "Chinese subject, when the language is en+zh"},
          "body_zh": {"type": "string", "description": "Chinese body, when the language is en+zh"}},
         ("exception_id", "kind", "facts_hash", "subject_en", "body_en"), TARGET),
)
BY_NAME = {t.name: t for t in TOOLS}


def tool_name(context_name: str) -> str:
    name = context_name.split(SEPARATOR, 1)[-1]
    if name not in BY_NAME:
        raise KeyError(f"unknown tool {context_name!r}")
    return name


def gateway_tools() -> list[dict]:
    return [{"name": t.name, "description": t.description,
             "inputSchema": {"type": "object", "required": list(t.required),
                             "properties": {k: _schema(v) for k, v in t.properties.items()}}}
            for t in TOOLS]


def validate_args(name: str, args: dict) -> dict:
    t = BY_NAME[name]
    missing = [r for r in t.required if args.get(r) in (None, "")]
    if missing:
        raise ValueError(f"{name} needs {', '.join(missing)}")
    out = {}
    for k, v in args.items():
        if k not in t.properties or v is None:
            continue
        want = int if t.properties[k]["type"] == "integer" else str
        if want is int and isinstance(v, str) and v.isdigit():
            v = int(v)
        if not isinstance(v, want) or isinstance(v, bool):
            raise ValueError(f"{name}: {k} must be {t.properties[k]['type']}")
        out[k] = v
    if "kind" in out:
        letters.get(out["kind"])
    return out
