"""The monthly evidence pack: what an auditor, a regulator or a new controller needs to see how the
month's decisions were made, by whom, under which rules and models, and that the record was not
changed afterwards. Pure: the Lambda gathers the inputs, this builds the files.

    README.md                          what is in the pack, in plain words
    close/checklist.json               the month-end checklist (close.py), and one file per item
    chain/chain-check.json             the hash-chain check of the whole decision log
    chain/anchor.json                  the head of the chain this month: next month's check starts here
    decisions/by-type.csv              the month's decision records by kind and exception type
    decisions/records.jsonl            one line per record: who, what kind, on which exception, its hash
    decisions/overrides.json           approvals with edits, and agent proposals a person rejected
    policies/versions.json             SHA-256 of every Cedar policy file, and the stop switch history
    models/models.json                 the pinned model IDs (day 27's one pin file), as deployed
    models/eval-gate.json              the release gate's result on those pins
    costs/shipment-costs.json          what each shipment cost to run through the agents (day 28)
    payments/payment-runs.json         runs, requests and events: who prepared, approved, released
    manifest.json                      every file above with its SHA-256 and size, and the pack hash

Every file is deterministic for the same inputs (sorted keys, fixed newlines), so the same month
built twice gives the same manifest.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from truemargin.agent_switch import switch
from truemargin.evidence import chain

MANIFEST = "manifest.json"
FORMAT = "truemargin-evidence-pack/1"


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _json(o) -> bytes:
    def default(x):
        if isinstance(x, (datetime, date)):
            return x.isoformat()
        if isinstance(x, (bytes, bytearray)):
            return x.decode("utf-8")
        return str(x)
    return (json.dumps(o, indent=2, sort_keys=True, ensure_ascii=False, default=default) + "\n").encode("utf-8")


def month_bounds(month: str) -> tuple[datetime, datetime]:
    y, m = (int(x) for x in month.split("-"))
    start = datetime(y, m, 1, tzinfo=timezone.utc)
    end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end


def _when(v) -> datetime:
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ---- pieces --------------------------------------------------------------------------------------

def in_month(records: list[dict], month: str) -> list[dict]:
    start, end = month_bounds(month)
    return [r for r in records if start <= _when(r["created_at"]) < end]


def by_type_csv(records: list[dict]) -> bytes:
    counts = Counter((r["kind"], r.get("exception_type") or "") for r in records)
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["kind", "exception_type", "records"])
    for (kind, etype), n in sorted(counts.items()):
        w.writerow([kind, etype, n])
    return out.getvalue().encode("utf-8")


def records_jsonl(records: list[dict]) -> bytes:
    rows = [{"id": r["id"], "createdAt": _when(r["created_at"]).isoformat(), "kind": r["kind"], "actor": r["actor"],
             "actorKind": r["actor_kind"], "exceptionId": r["exception_id"],
             "exceptionType": r.get("exception_type"), "evidence": sorted(r.get("evidence") or []),
             "prevHash": r["prev_hash"], "hash": r["hash"]} for r in records]
    return "".join(json.dumps(x, sort_keys=True, ensure_ascii=False) + "\n" for x in rows).encode("utf-8")


def overrides(records: list[dict], everything: list[dict]) -> dict:
    """Where a person did not take the agent's proposal as it was: edited it, or rejected it."""
    by_id = {r["id"]: r for r in everything}
    edited, rejected = [], []
    for r in records:
        b = r["body"]
        proposal = by_id.get(b.get("proposalRecordId"))
        base = {"recordId": r["id"], "exceptionId": r["exception_id"], "exceptionType": r.get("exception_type"),
                "decidedBy": r["actor"], "at": _when(r["created_at"]).isoformat(), "note": b.get("note", ""),
                "proposalRecordId": b.get("proposalRecordId"),
                "proposedBy": proposal["actor"] if proposal else None,
                "model": proposal["body"].get("model") if proposal else None}
        if r["kind"] == "edited_approval":
            edited.append({**base, "proposed": b.get("proposed"), "approved": b.get("approved"),
                           "changed": b.get("changed", [])})
        elif r["kind"] == "rejection" and proposal and proposal["actor_kind"] == "agent":
            rejected.append({**base, "rejected": {"resolution": proposal["body"].get("resolution"),
                                                  "details": proposal["body"].get("details")}})
    return {"approvedWithEdits": edited, "rejectedAgentProposals": rejected,
            "counts": {"approvedWithEdits": len(edited), "rejectedAgentProposals": len(rejected),
                       "agentProposals": sum(1 for r in records if r["kind"] == "proposal")}}


def served(content: bytes | str | dict | None):
    """A hosted feature-flags version holds {"version", "flags", "values"}; the agents are served
    only "values" (what switch.drained reads). Unwrap it; leave anything else as it is."""
    if content is None:
        return None
    try:
        doc = content if isinstance(content, dict) else json.loads(content)
    except (ValueError, TypeError):
        return content
    return doc["values"] if isinstance(doc, dict) and isinstance(doc.get("values"), dict) else doc


def stop_history(deployments: list[dict], versions: dict[int, bytes | str | dict]) -> list[dict]:
    """Day 29's switch over time, from AppConfig: each deployment of the agent-switch profile and
    what the hosted version it deployed said (drain on or off, and why)."""
    out = []
    for d in sorted(deployments, key=lambda x: int(x["DeploymentNumber"])):
        content = served(versions.get(int(d["ConfigurationVersion"])))
        out.append({"deployment": int(d["DeploymentNumber"]), "version": int(d["ConfigurationVersion"]),
                    "state": d.get("State"), "startedAt": d.get("StartedAt"), "completedAt": d.get("CompletedAt"),
                    "drain": switch.drained(content) if content is not None else None,
                    "reason": switch.reason(content) if content is not None else None})
    return out


def policy_versions(policies: dict[str, bytes]) -> list[dict]:
    return [{"file": name, "sha256": sha256(body), "bytes": len(body)} for name, body in sorted(policies.items())]


# ---- the pack ------------------------------------------------------------------------------------

@dataclass
class Inputs:
    month: str                                   # "2026-12"
    generated_at: datetime
    records: list[dict]                          # every decision record, id order, with exception_type
    close: dict                                  # close.CloseReport.as_dict()
    policies: dict[str, bytes] = field(default_factory=dict)
    stop_history: list[dict] = field(default_factory=list)
    models: dict = field(default_factory=dict)
    eval_report: dict | None = None
    costs: list[dict] = field(default_factory=list)
    payments: dict = field(default_factory=dict)
    previous_anchor: chain.Anchor | None = None


@dataclass
class Pack:
    month: str
    files: dict[str, bytes]
    chain: chain.Report

    @property
    def manifest(self) -> dict:
        return json.loads(self.files[MANIFEST])


def readme(i: Inputs, rep: chain.Report, month_records: list[dict], ov: dict) -> bytes:
    c = i.close
    lines = [f"# Evidence pack {i.month}", "",
             f"Generated {i.generated_at.isoformat()} by truemargin-evidence-pack. Every file is listed in "
             "manifest.json with its SHA-256.", "",
             "## Month-end close", "",
             f"Ready to close: {'yes' if c.get('readyToClose') else 'no, see the items marked fix'}.", ""]
    for it in c.get("items", []):
        lines.append(f"- **{it['title']}** ({it['status']}): {it['summary']}")
        lines += [f"  - {f}" for f in it.get("findings", [])]
    lines += ["", "## Decisions", "",
              f"{len(month_records)} decision records this month; {ov['counts']['agentProposals']} agent proposals, "
              f"{ov['counts']['approvedWithEdits']} approved with edits, "
              f"{ov['counts']['rejectedAgentProposals']} agent proposals rejected.", "",
              "## The decision log", "",
              f"{rep.records} records in the whole log, chain {'intact' if rep.intact else 'BROKEN'}."
              + (f" Head: record {rep.head.record_id}, {rep.head.hash}." if rep.head else ""),
              *(f"- {f.kind} at record {f.record_id}: {f.message}" for f in rep.findings), "",
              "Not covered by the hash (columns outside the hashed body), by record kind: "
              + ("; ".join(f"{k}: {', '.join(v)}" for k, v in rep.uncovered.items()) or "none") + ".", ""]
    return ("\n".join(lines) + "\n").encode("utf-8")


def build(i: Inputs) -> Pack:
    rep = chain.verify(i.records, i.previous_anchor)
    month_records = in_month(i.records, i.month)
    ov = overrides(month_records, i.records)
    files: dict[str, bytes] = {}
    files["close/checklist.json"] = _json(i.close)
    for it in i.close.get("items", []):
        if it["file"].startswith("close/"):
            files[it["file"]] = _json(it)
    files["chain/chain-check.json"] = _json(rep.as_dict())
    files["chain/anchor.json"] = _json({"month": i.month, "head": rep.head.as_dict() if rep.head else None,
                                        "previous": i.previous_anchor.as_dict() if i.previous_anchor else None})
    files["decisions/by-type.csv"] = by_type_csv(month_records)
    files["decisions/records.jsonl"] = records_jsonl(month_records)
    files["decisions/overrides.json"] = _json(ov)
    files["policies/versions.json"] = _json({"cedar": policy_versions(i.policies), "stopSwitch": i.stop_history})
    files["models/models.json"] = _json(i.models)
    files["models/eval-gate.json"] = _json(i.eval_report if i.eval_report is not None else
                                           {"status": "not run", "why": "no gate report was given to the pack"})
    files["costs/shipment-costs.json"] = _json(i.costs)
    files["payments/payment-runs.json"] = _json(i.payments)
    files["README.md"] = readme(i, rep, month_records, ov)
    files[MANIFEST] = manifest(i.month, i.generated_at, files, rep.head)
    return Pack(i.month, dict(sorted(files.items())), rep)


def manifest(month: str, generated_at: datetime, files: dict[str, bytes], head: chain.Anchor | None) -> bytes:
    entries = [{"path": p, "sha256": sha256(b), "bytes": len(b)} for p, b in sorted(files.items()) if p != MANIFEST]
    body = {"format": FORMAT, "month": month, "generatedAt": generated_at.isoformat(), "files": entries,
            "chainHead": head.as_dict() if head else None}
    body["packHash"] = sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return _json(body)


def verify(files: dict[str, bytes]) -> list[str]:
    """What an auditor runs on the pack they downloaded: every file is the one the manifest names."""
    if MANIFEST not in files:
        return ["no manifest.json"]
    m = json.loads(files[MANIFEST])
    problems = []
    listed = {e["path"] for e in m["files"]}
    for e in m["files"]:
        b = files.get(e["path"])
        if b is None:
            problems.append(f"{e['path']}: in the manifest, not in the pack")
        elif sha256(b) != e["sha256"] or len(b) != e["bytes"]:
            problems.append(f"{e['path']}: changed since the pack was built")
    for p in sorted(set(files) - listed - {MANIFEST}):
        problems.append(f"{p}: in the pack, not in the manifest")
    body = {k: v for k, v in m.items() if k != "packHash"}
    if sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")) != m.get("packHash"):
        problems.append("manifest.json: its pack hash does not match its own content")
    return problems


def key_prefix(month: str, final: bool = False) -> str:
    """Where the pack lives in the bucket, written once. The pack of the 1st records the month as
    found; once the controller has posted the fixes, a second run writes the final pack beside it."""
    return f"packs/{month}/final/" if final else f"packs/{month}/"


def previous_month(month: str) -> str:
    y, m = (int(x) for x in month.split("-"))
    return f"{y - (m == 1)}-{(m - 2) % 12 + 1:02d}"


__all__ = ["Inputs", "Pack", "build", "verify", "manifest", "stop_history", "policy_versions", "key_prefix",
           "previous_month"]
