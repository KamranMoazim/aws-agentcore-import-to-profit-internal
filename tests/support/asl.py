"""A small Amazon States Language checker and runner for tests.

Not a Step Functions emulator: it covers the JSONPath subset our workflows use (Task, Choice,
Wait, Pass, Map, Succeed, Fail; InputPath, Parameters, ResultPath, OutputPath; Catch; the
``$$.Task.Token`` context path, with a made-up token per step), so a
test can walk a workflow with stubbed tasks and see which states it passes through. Anything it
does not understand is an error, so a new feature in a workflow fails loudly here first.
"""
from __future__ import annotations

import copy
import json
from typing import Any, Callable

KNOWN = {"Task", "Choice", "Wait", "Pass", "Map", "Succeed", "Fail", "Parallel"}
COMPARATORS = {
    "StringEquals": lambda a, b: isinstance(a, str) and a == b,
    "BooleanEquals": lambda a, b: isinstance(a, bool) and a == b,
    "NumericEquals": lambda a, b: _num(a) and a == b,
    "NumericGreaterThan": lambda a, b: _num(a) and a > b,
    "NumericGreaterThanEquals": lambda a, b: _num(a) and a >= b,
    "NumericLessThan": lambda a, b: _num(a) and a < b,
    "NumericLessThanEquals": lambda a, b: _num(a) and a <= b,
    "IsPresent": None,
}


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class TaskFailed(Exception):
    def __init__(self, error: str, cause: str = ""):
        super().__init__(error)
        self.error, self.cause = error, cause


class ExecutionFailed(Exception):
    pass


def definition_from_template(template: dict, logical_id_prefix: str = "") -> dict:
    """Resolve the Fn::Join'd DefinitionString of the first matching state machine."""
    for lid, res in template["Resources"].items():
        if res["Type"] == "AWS::StepFunctions::StateMachine" and lid.startswith(logical_id_prefix):
            ds = res["Properties"]["DefinitionString"]
            if isinstance(ds, str):
                return json.loads(ds)
            parts = ds["Fn::Join"][1]
            text = "".join(p if isinstance(p, str) else _token(p) for p in parts)
            return json.loads(text)
    raise KeyError("no state machine in template")


def _token(p: dict) -> str:
    if "Fn::GetAtt" in p:
        return "arn:test:" + p["Fn::GetAtt"][0]
    if "Ref" in p:
        return "ref:" + p["Ref"]
    return "token"


# ---- static checks ----------------------------------------------------------------------

def validate(defn: dict, where: str = "") -> list[str]:
    errs: list[str] = []
    states = defn.get("States", {})
    if defn.get("StartAt") not in states:
        errs.append(f"{where}StartAt {defn.get('StartAt')!r} is not a state")
    reachable, todo = set(), [defn.get("StartAt")]
    while todo:
        name = todo.pop()
        if name in reachable or name not in states:
            continue
        reachable.add(name)
        st = states[name]
        nexts = [st.get("Next")] + [c["Next"] for c in st.get("Choices", [])] + [st.get("Default")]
        nexts += [c["Next"] for c in st.get("Catch", [])]
        todo += [n for n in nexts if n]
    for name, st in states.items():
        w = f"{where}{name}: "
        t = st.get("Type")
        if t not in KNOWN:
            errs.append(w + f"unknown type {t!r}")
            continue
        if name not in reachable:
            errs.append(w + "unreachable")
        for key in ("Parameters", "ResultSelector", "ItemSelector"):
            if key in st and not isinstance(st[key], dict):
                errs.append(w + f"{key} must be an object, got {type(st[key]).__name__}")
        for key in ("InputPath", "OutputPath", "ResultPath", "ItemsPath"):
            if key in st and st[key] is not None and not str(st[key]).startswith("$"):
                errs.append(w + f"{key} must be a path")
        targets = [st.get("Next")] + [c.get("Next") for c in st.get("Choices", [])] + [st.get("Default")]
        targets += [c.get("Next") for c in st.get("Catch", [])]
        for n in targets:
            if n and n not in states:
                errs.append(w + f"goes to missing state {n!r}")
        if t in ("Task", "Pass", "Wait", "Map", "Parallel") and not (st.get("Next") or st.get("End")):
            errs.append(w + "needs Next or End")
        if t == "Choice" and "Default" not in st:
            errs.append(w + "Choice without Default")
        if t == "Task" and "Resource" not in st:
            errs.append(w + "Task without Resource")
        if t == "Map":
            proc = st.get("ItemProcessor") or st.get("Iterator")
            if not proc:
                errs.append(w + "Map without ItemProcessor")
            else:
                errs += validate(proc, where=w)
    return errs


# ---- runner -------------------------------------------------------------------------------

def get_path(data: Any, path: str | None) -> Any:
    if path is None or path == "$":
        return data
    if not path.startswith("$."):
        raise ValueError(f"unsupported path {path!r}")
    cur = data
    for part in path[2:].split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise ExecutionFailed(f"States.Runtime: path {path} not found")
        cur = cur[part]
    return cur


def set_path(data: Any, path: str | None, value: Any) -> Any:
    if path is None:
        return data
    if path == "$":
        return value
    out = copy.deepcopy(data) if isinstance(data, dict) else {}
    cur = out
    parts = path[2:].split(".")
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value
    return out


def _params(template: Any, data: Any, context: dict | None = None) -> Any:
    """``"$$.Task.Token"`` and other ``$$.`` paths read the context object (task tokens)."""
    if isinstance(template, dict):
        out = {}
        for k, v in template.items():
            if k.endswith(".$"):
                out[k[:-2]] = get_path(context or {}, v[1:]) if v.startswith("$$.") else get_path(data, v)
            else:
                out[k] = _params(v, data, context)
        return out
    if isinstance(template, list):
        return [_params(v, data, context) for v in template]
    return template


def _rule(rule: dict, data: Any) -> bool:
    if "And" in rule:
        return all(_rule(r, data) for r in rule["And"])
    if "Or" in rule:
        return any(_rule(r, data) for r in rule["Or"])
    if "Not" in rule:
        return not _rule(rule["Not"], data)
    var = rule["Variable"]
    for op, fn in COMPARATORS.items():
        if op in rule:
            if op == "IsPresent":
                try:
                    get_path(data, var)
                    present = True
                except ExecutionFailed:
                    present = False
                return present == rule[op]
            try:
                value = get_path(data, var)
            except ExecutionFailed:
                return False
            return fn(value, rule[op])
    raise ValueError(f"unsupported choice rule {rule}")


def run(defn: dict, data: Any, tasks: dict[str, Callable[[Any], Any]], *, trace: list[str] | None = None,
        max_steps: int = 500) -> Any:
    trace = [] if trace is None else trace
    states = defn["States"]
    name = defn["StartAt"]
    for _ in range(max_steps):
        st = states[name]
        trace.append(name)
        t = st["Type"]
        if t == "Succeed":
            return get_path(data, st.get("OutputPath", "$"))
        if t == "Fail":
            raise ExecutionFailed(f"{st.get('Error', 'Failed')}: {st.get('Cause', '')}")
        if t == "Choice":
            name = next((c["Next"] for c in st["Choices"] if _rule(c, data)), st.get("Default"))
            if name is None:
                raise ExecutionFailed("States.NoChoiceMatched")
            continue
        effective = get_path(data, st.get("InputPath", "$"))
        if "Parameters" in st:
            context = {"Task": {"Token": f"token:{name}:{len(trace)}"}}
            effective = _params(st["Parameters"], effective, context)
        try:
            if t == "Task":
                if name not in tasks:
                    raise KeyError(f"no stub for task {name}")
                result = tasks[name](copy.deepcopy(effective))
            elif t == "Pass":
                result = st.get("Result", effective)
            elif t == "Wait":
                result = effective
            elif t == "Map":
                proc = st.get("ItemProcessor") or st["Iterator"]
                items = get_path(effective, st.get("ItemsPath", "$"))
                result = [run(proc, item, tasks, trace=trace, max_steps=max_steps) for item in items]
            else:
                raise ValueError(f"cannot run {t}")
        except TaskFailed as e:
            catcher = next((c for c in st.get("Catch", [])
                            if e.error in c["ErrorEquals"] or "States.ALL" in c["ErrorEquals"]), None)
            if catcher is None:
                raise ExecutionFailed(f"{e.error}: {e.cause}") from e
            data = set_path(data, catcher.get("ResultPath", "$"), {"Error": e.error, "Cause": e.cause})
            name = catcher["Next"]
            continue
        if "ResultSelector" in st:
            result = _params(st["ResultSelector"], result)
        data = set_path(data, st["ResultPath"], result) if "ResultPath" in st else (data if t == "Wait" else result)
        data = get_path(data, st.get("OutputPath", "$"))
        if st.get("End"):
            return data
        name = st["Next"]
    raise ExecutionFailed("too many steps: is there a loop without a limit?")
