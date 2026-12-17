"""Day 30: the monthly evidence pack, built from fixtures for December 2026 and checked against its
own manifest, the way an auditor would after downloading it."""
import csv
import dataclasses
import hashlib
import io
import json

from tests.conftest import ROOT
from tests.support import evidence_example as ee
from truemargin.evidence import chain, pack

EXPECTED = ["README.md", "chain/anchor.json", "chain/chain-check.json", "close/01-goods-in-transit.json",
            "close/02-accruals.json", "close/03-fx-revaluation.json", "close/04-inventory.json",
            "close/05-true-ups-and-margin.json", "close/06-debit-notes.json", "close/07-payments.json",
            "close/checklist.json", "costs/shipment-costs.json", "decisions/by-type.csv", "decisions/overrides.json",
            "decisions/records.jsonl", "manifest.json", "models/eval-gate.json", "models/models.json",
            "payments/payment-runs.json", "policies/versions.json"]


def built(**kw):
    return pack.build(ee.inputs(**kw))


def test_the_december_pack_holds_every_file_and_the_manifest_verifies():
    p = built()
    assert sorted(p.files) == EXPECTED
    assert pack.verify(p.files) == []
    m = p.manifest
    assert m["format"] == "truemargin-evidence-pack/1" and m["month"] == "2026-12"
    assert len(m["files"]) == len(EXPECTED) - 1
    for e in m["files"]:
        assert e["sha256"] == hashlib.sha256(p.files[e["path"]]).hexdigest()
    assert m["chainHead"] == {"recordId": 9, "hash": ee.records()[-1]["hash"], "count": 9}


def test_a_file_changed_added_or_removed_after_the_build_is_caught():
    files = dict(built().files)
    files["close/07-payments.json"] = files["close/07-payments.json"].replace(b"KEYSTONE", b"KEYSTONF")
    files["notes.txt"] = b"added later"
    del files["models/models.json"]
    assert pack.verify(files) == ["close/07-payments.json: changed since the pack was built",
                                  "models/models.json: in the manifest, not in the pack",
                                  "notes.txt: in the pack, not in the manifest"]


def test_a_manifest_edited_to_match_a_changed_file_breaks_its_own_hash():
    files = dict(built().files)
    files["close/07-payments.json"] = b"{}"
    m = json.loads(files["manifest.json"])
    for e in m["files"]:
        if e["path"] == "close/07-payments.json":
            e["sha256"], e["bytes"] = hashlib.sha256(b"{}").hexdigest(), 2
    files["manifest.json"] = json.dumps(m).encode()
    assert pack.verify(files) == ["manifest.json: its pack hash does not match its own content"]
    assert pack.verify({}) == ["no manifest.json"]


def test_the_same_inputs_build_the_same_bytes():
    a, b = built(), built()
    assert a.files == b.files and a.manifest["packHash"] == b.manifest["packHash"]


def test_decisions_by_type_count_only_the_month():
    rows = list(csv.DictReader(io.StringIO(built().files["decisions/by-type.csv"].decode())))
    assert {(r["kind"], r["exception_type"]): int(r["records"]) for r in rows} == {
        ("approval", "freight_vs_accrual"): 1, ("auto_resolution", "match.price"): 1,
        ("edited_approval", "match.quantity_short"): 1, ("proposal", "freight_vs_accrual"): 1,
        ("proposal", "match.quantity_short"): 1, ("proposal", "receiving_damaged"): 1,
        ("rejection", "receiving_damaged"): 1}                                 # November's duty pair is not in it
    lines = built().files["decisions/records.jsonl"].decode().splitlines()
    assert [json.loads(x)["id"] for x in lines] == [3, 4, 5, 6, 7, 8, 9]


def test_overrides_are_the_edit_and_the_rejection_with_who_proposed_them():
    ov = json.loads(built().files["decisions/overrides.json"])
    assert ov["counts"] == {"approvedWithEdits": 1, "rejectedAgentProposals": 1, "agentProposals": 3}
    edit = ov["approvedWithEdits"][0]
    assert (edit["recordId"], edit["decidedBy"], edit["proposedBy"]) == (4, "user:cara@example.com", "agent:triage")
    assert edit["changed"] == ["details.debit_note_ref", "details.settlement"]
    rej = ov["rejectedAgentProposals"][0]
    assert (rej["recordId"], rej["exceptionType"], rej["rejected"]["resolution"]) == (6, "receiving_damaged",
                                                                                      "accepted_variance")


def test_policy_versions_are_the_cedar_files_by_hash_with_the_stop_switch_history():
    pv = json.loads(built().files["policies/versions.json"])
    names = [c["file"] for c in pv["cedar"]]
    assert {"agent_tools.cedar", "decision_rights.cedar", "payments.cedar", "stop.cedar"} <= set(names)
    stop = next(c for c in pv["cedar"] if c["file"] == "stop.cedar")
    assert stop["sha256"] == hashlib.sha256((ROOT / "policies" / "stop.cedar").read_bytes()).hexdigest()
    assert [(s["deployment"], s["drain"]) for s in pv["stopSwitch"]] == [(1, False), (2, True), (3, False)]
    assert pv["stopSwitch"][1]["reason"].startswith("Game day")


def test_a_hosted_flags_version_is_read_the_way_the_agents_are_served_it():
    hosted = {"version": "1", "flags": {"drain_agents": {"name": "drain_agents"}},
              "values": {"drain_agents": {"enabled": False, "reason": ""}}}
    assert pack.served(hosted) == {"drain_agents": {"enabled": False, "reason": ""}}
    assert pack.served(json.dumps(hosted).encode()) == pack.served(hosted)
    row = pack.stop_history([{"DeploymentNumber": 1, "ConfigurationVersion": "1"}], {1: b"not json"})[0]
    assert row["drain"] is True                                                  # unreadable counts as stopped


def test_model_versions_and_the_eval_gate_are_in_the_pack():
    files = built().files
    assert json.loads(files["models/models.json"]) == json.loads((ROOT / "config" / "models.json").read_text())
    g = json.loads(files["models/eval-gate.json"])
    assert g["passed"] is True and g["pass_rate"] == 0.9545
    none = pack.build(dataclasses.replace(ee.inputs(), eval_report=None))
    assert json.loads(none.files["models/eval-gate.json"])["status"] == "not run"


def test_costs_and_payments_come_from_days_28_and_26():
    files = built().files
    costs = {c["shipmentRef"]: c["usd"] for c in json.loads(files["costs/shipment-costs.json"])}
    assert costs["SHP-1042"] == "0.8850"
    reqs = json.loads(files["payments/payment-runs.json"])["requests"]
    assert [r["status"] for r in reqs if r["payee"] in ("KEYSTONE", "BLUEWATER")] == ["released", "approved"]


def test_the_close_and_the_chain_check_are_in_the_pack_and_the_readme():
    files = built().files
    cl = json.loads(files["close/checklist.json"])
    assert cl["readyToClose"] is False
    assert json.loads(files["close/02-accruals.json"])["status"] == "fix"
    check = json.loads(files["chain/chain-check.json"])
    assert check["intact"] is True and check["notCoveredByHash"]["proposal"] == {"actor_kind": 4}
    readme = files["README.md"].decode()
    assert "Ready to close: no" in readme and "chain intact" in readme and "Not covered by the hash" in readme


def test_the_anchor_carries_last_months_head_forward():
    rs = ee.records()
    november = chain.verify(rs[:2]).head
    p = built(anchor=november)
    a = json.loads(p.files["chain/anchor.json"])
    assert a["previous"] == november.as_dict() and a["head"]["recordId"] == 9
    cut = pack.build(ee.inputs(rs=rs[2:], anchor=november))                  # November's records removed
    assert not cut.chain.intact
    assert {f.kind for f in cut.chain.findings} >= {"record_missing", "anchor_missing"}


def test_months_and_keys():
    assert pack.key_prefix("2026-12") == "packs/2026-12/"
    assert pack.previous_month("2026-12") == "2026-11" and pack.previous_month("2027-01") == "2026-12"
    start, end = pack.month_bounds("2026-12")
    assert (start.isoformat(), end.isoformat()) == ("2026-12-01T00:00:00+00:00", "2027-01-01T00:00:00+00:00")
    assert pack.key_prefix("2026-12", final=True) == "packs/2026-12/final/"
