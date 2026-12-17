"""Day 23: the decision rights policy file, split for AgentCore, and the schema it is checked against.

AgentCore Policy takes one Cedar statement per policy. `statements` splits
`policies/decision_rights.cedar` on its `@id` annotations, so the file stays one readable
document and the stack creates one policy per statement.

AgentCore generates the Cedar schema from the Gateway's tools. `agentcore_schema` builds the same
shape from `tools.TOOLS` so the policies can be validated and evaluated offline with cedarpy:
namespace AgentCore, principal OAuthUser, resource Gateway, one action per tool named
"<target>___<tool>", each a member of its target's group and of CallTool, and the tool's input
as `context.input` (integer to Long, string to String, array to Set, object to Record).
"""
from __future__ import annotations

import re
from pathlib import Path

from truemargin.triage import tools

POLICY_FILE = Path(__file__).resolve().parents[2] / "policies" / "decision_rights.cedar"
GATEWAY = "{{gateway}}"
_ID = re.compile(r'^@id\("(?P<id>[a-z_]+)"\)\s*$', re.M)


def statements(text: str | None = None) -> list[tuple[str, str]]:
    """[(policy id, the statement without comments or annotations)], in file order."""
    text = POLICY_FILE.read_text() if text is None else text
    marks = list(_ID.finditer(text))
    if not marks:
        raise ValueError("no @id annotations: each statement needs one")
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        body = "\n".join(line for line in text[m.end():end].splitlines()
                         if line.strip() and not line.strip().startswith("//")).strip()
        if body.count(";") != 1 or not body.endswith(";"):
            raise ValueError(f"{m['id']}: expected exactly one statement")
        out.append((m["id"], body))
    ids = [i for i, _ in out]
    if len(ids) != len(set(ids)):
        raise ValueError("policy ids must be unique")
    return out


def render(statement: str, gateway_arn: str) -> str:
    return statement.replace(GATEWAY, gateway_arn)


def action(tool: tools.Tool) -> str:
    return f"{tool.target}{tools.SEPARATOR}{tool.name}"


def _cedar_type(prop: dict) -> dict:
    t = prop["type"]
    if t == "integer":
        return {"type": "Long"}
    if t == "string":
        return {"type": "String"}
    if t == "boolean":
        return {"type": "Boolean"}
    if t == "array":
        return {"type": "Set", "element": _cedar_type(prop["items"])}
    if t == "object":
        return {"type": "Record", "attributes": {}}
    raise ValueError(f"no Cedar type for {t}")


def agentcore_schema(tool_list: tuple[tools.Tool, ...] = tools.TOOLS) -> dict:
    targets = sorted({t.target for t in tool_list})
    actions: dict = {"Mcp": {}, "CallTool": {"memberOf": [{"id": "Mcp"}]}}
    for target in targets:
        actions[target] = {"memberOf": [{"id": "CallTool"}]}
    for t in tool_list:
        attrs = {k: {**_cedar_type(v), "required": k in t.required} for k, v in t.properties.items()}
        actions[action(t)] = {
            "memberOf": [{"id": t.target}, {"id": "CallTool"}],
            "appliesTo": {"principalTypes": ["OAuthUser"], "resourceTypes": ["Gateway"],
                          "context": {"type": "Record", "attributes": {
                              "input": {"type": "Record", "attributes": attrs}}}},
        }
    return {"AgentCore": {
        "entityTypes": {"OAuthUser": {"shape": {"type": "Record", "attributes": {"id": {"type": "String"}}}},
                        "Gateway": {}},
        "actions": actions,
    }}
