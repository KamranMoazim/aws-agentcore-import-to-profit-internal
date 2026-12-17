"""A small IAM evaluator for synthesized templates: which actions a role's identity policies allow.

Not the IAM policy simulator: it reads Allow statements (no Deny, no permission boundaries, no SCPs)
and matches actions with IAM's wildcard rules. Resources that are CloudFormation tokens are kept as
they are, so a test can say "only on this gateway". Enough to prove what a role can NOT do.
"""
from __future__ import annotations

import fnmatch


def statements_of_role(template: dict, role_logical_id: str) -> list[dict]:
    out = []
    for r in template["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_logical_id} in r["Properties"].get("Roles", []):
            out.extend(r["Properties"]["PolicyDocument"]["Statement"])
    return out


def role_of_function(template: dict, fn_name: str) -> str:
    fn = next(r for r in template["Resources"].values()
              if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("FunctionName") == fn_name)
    return fn["Properties"]["Role"]["Fn::GetAtt"][0]


def role_of(template: dict, resource_type: str, arn_property: str = "RoleArn") -> str:
    res = next(r for r in template["Resources"].values() if r["Type"] == resource_type)
    return res["Properties"][arn_property]["Fn::GetAtt"][0]


def _list(v):
    return v if isinstance(v, list) else [v]


def allows(statements: list[dict], action: str) -> list[dict]:
    """The Allow statements that grant `action` (wildcards in the policy honoured, case-insensitive)."""
    return [st for st in statements if st.get("Effect") == "Allow"
            and any(fnmatch.fnmatchcase(action.lower(), a.lower()) for a in _list(st["Action"]))]


def actions(statements: list[dict]) -> set[str]:
    return {a for st in statements if st.get("Effect") == "Allow" for a in _list(st["Action"])}
