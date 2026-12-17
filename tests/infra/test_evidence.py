"""Day 30 infrastructure: the evidence bucket nobody can delete from, and the one function that
writes to it, checked on the synthesized template of the TrueMarginEvidence stack."""
from __future__ import annotations

import json
from functools import lru_cache

import aws_cdk as cdk
from aws_cdk.assertions import Template

from tests.conftest import ROOT
from truemargin_stack.data_stack import DataStack
from truemargin_stack.evidence import NO_ONE_MAY, RETENTION_DAYS, SCHEDULE, EvidenceStack

ENV = cdk.Environment(account="111122223333", region="us-east-1")


@lru_cache(maxsize=2)
def template(days: int | None = None) -> dict:
    app = cdk.App(context={"evidence_retention_days": str(days)} if days else None)
    data = DataStack(app, "TrueMarginData", env=ENV)
    return Template.from_stack(EvidenceStack(app, "TrueMarginEvidence", data=data, env=ENV)).to_json()


def of_type(t: str, tpl: dict | None = None) -> dict:
    return {k: v for k, v in (tpl or template())["Resources"].items() if v["Type"] == t}


def one(t: str) -> tuple[str, dict]:
    [(k, v)] = of_type(t).items()
    return k, v


def actions(st: dict) -> list[str]:
    a = st.get("Action", [])
    return [a] if isinstance(a, str) else list(a)


def role_statements() -> list[dict]:
    out = []
    for p in of_type("AWS::IAM::Policy").values():
        out += p["Properties"]["PolicyDocument"]["Statement"]
    return out


def test_the_bucket_is_object_locked_in_compliance_mode_for_seven_years():
    _, b = one("AWS::S3::Bucket")
    p = b["Properties"]
    assert p["ObjectLockEnabled"] is True
    assert p["ObjectLockConfiguration"] == {"ObjectLockEnabled": "Enabled", "Rule": {"DefaultRetention": {
        "Mode": "COMPLIANCE", "Days": RETENTION_DAYS}}}
    assert RETENTION_DAYS == 2557 and p["VersioningConfiguration"] == {"Status": "Enabled"}
    assert b["DeletionPolicy"] == "Retain" and b["UpdateReplacePolicy"] == "Retain"


def test_a_trial_deploy_can_ask_for_one_day():
    [b] = of_type("AWS::S3::Bucket", template(1)).values()
    assert b["Properties"]["ObjectLockConfiguration"]["Rule"]["DefaultRetention"] == {"Mode": "COMPLIANCE", "Days": 1}


def test_the_bucket_is_private_and_encrypted_with_its_own_rotating_key():
    _, b = one("AWS::S3::Bucket")
    p = b["Properties"]
    enc = p["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]
    assert enc["ServerSideEncryptionByDefault"]["SSEAlgorithm"] == "aws:kms" and enc["BucketKeyEnabled"] is True
    key_id, key = one("AWS::KMS::Key")
    assert enc["ServerSideEncryptionByDefault"]["KMSMasterKeyID"] == {"Fn::GetAtt": [key_id, "Arn"]}
    assert key["Properties"]["EnableKeyRotation"] is True and key["DeletionPolicy"] == "Retain"
    assert p["PublicAccessBlockConfiguration"] == {"BlockPublicAcls": True, "BlockPublicPolicy": True,
                                                   "IgnorePublicAcls": True, "RestrictPublicBuckets": True}
    assert p["OwnershipControls"]["Rules"] == [{"ObjectOwnership": "BucketOwnerEnforced"}]


def test_the_bucket_policy_denies_plain_http_old_tls_and_every_delete_to_everyone():
    _, pol = one("AWS::S3::BucketPolicy")
    sts = pol["Properties"]["PolicyDocument"]["Statement"]
    assert all(s["Effect"] == "Deny" for s in sts)
    conds = [s.get("Condition", {}) for s in sts]
    assert {"Bool": {"aws:SecureTransport": "false"}} in conds
    assert {"NumericLessThan": {"s3:TlsVersion": 1.2}} in conds
    [nodel] = [s for s in sts if s.get("Sid") == "NoDeleteForAnyone"]
    assert nodel["Principal"] == {"AWS": "*"} and "Condition" not in nodel
    assert sorted(actions(nodel)) == sorted(NO_ONE_MAY)
    for a in ("s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention", "s3:PutObjectRetention"):
        assert a in actions(nodel)
    assert len(nodel["Resource"]) == 2           # the bucket and every object in it


def test_the_writer_can_put_and_read_packs_and_nothing_that_deletes_or_loosens_the_lock():
    sts = role_statements()
    acts = {a for s in sts for a in actions(s)}
    for bad in ("s3:Delete", "s3:PutObjectRetention", "s3:BypassGovernance", "s3:PutBucket", "s3:PutLifecycle",
                "kms:ScheduleKeyDeletion", "kms:Disable", "kms:PutKeyPolicy", "s3:*", "kms:*"):
        assert not [a for a in acts if a.startswith(bad)], bad
    s3s = [s for s in sts if any(a.startswith("s3:") for a in actions(s))]
    objects = next(s for s in s3s if "s3:PutObject" in actions(s))
    assert sorted(actions(objects)) == ["s3:GetObject", "s3:PutObject"]
    assert "packs/*" in json.dumps(objects["Resource"])
    listing = next(s for s in s3s if "s3:ListBucket" in actions(s))
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["packs/*"]}}
    assert len(s3s) == 2
    kms = [s for s in sts if any(a.startswith("kms:") and "secretsmanager" not in json.dumps(s.get("Condition", {}))
                                 for a in actions(s))]
    assert any(sorted(actions(s)) == ["kms:Decrypt", "kms:GenerateDataKey"] for s in kms)


def test_the_writer_reads_the_database_and_the_switch_history_and_calls_no_model():
    acts = {a for s in role_statements() for a in actions(s)}
    assert "rds-data:ExecuteStatement" in acts and "appconfig:ListDeployments" in acts
    assert not [a for a in acts if a.startswith(("bedrock", "states:", "execute-api", "lambda:", "iam:"))]
    assert not [a for a in acts if a.startswith("appconfig:") and not a.startswith(("appconfig:List", "appconfig:Get"))]


def test_the_function_is_small_monthly_and_knows_its_bucket():
    fid, f = one("AWS::Lambda::Function")
    p = f["Properties"]
    assert p["FunctionName"] == "truemargin-evidence-pack" and p["Architectures"] == ["arm64"]
    assert p["Timeout"] == 300 and "VpcConfig" not in p and p["Runtime"] == "python3.13"
    env = p["Environment"]["Variables"]
    assert env["EVIDENCE_BUCKET"] == {"Ref": one("AWS::S3::Bucket")[0]}
    assert (env["SWITCH_APP"], env["SWITCH_ENV"], env["SWITCH_PROFILE"]) == ("truemargin-agents", "live", "agent-switch")
    _, rule = one("AWS::Events::Rule")
    assert rule["Properties"]["ScheduleExpression"] == SCHEDULE == "cron(0 7 1 * ? *)"
    assert rule["Properties"]["Targets"][0]["Arn"] == {"Fn::GetAtt": [fid, "Arn"]}
    assert rule["Properties"]["Targets"][0]["RetryPolicy"]["MaximumRetryAttempts"] == 2
    [g] = of_type("AWS::Logs::LogGroup").values()
    assert g["Properties"]["RetentionInDays"] == 30


def test_the_bundle_carries_the_pins_the_policies_and_the_eval_set():
    template()
    out = ROOT / ".build" / "lambda" / "evidence_pack"
    if not out.is_dir():
        out = next((ROOT / ".build").rglob("evidence_pack"))
    for rel in ("handler.py", "config/models.json", "policies/decision_rights.cedar", "evals/cases",
                "truemargin/evidence/pack.py", "db/evidence_repo.py"):
        assert (out / rel).exists(), rel


def test_the_app_stack_is_untouched_and_app_py_wires_the_stack_in_one_line():
    src = (ROOT / "app.py").read_text()
    assert src.count("EvidenceStack(") == 1 and 'EvidenceStack(app, "TrueMarginEvidence", data=data' in src
    assert "EvidenceStack" not in (ROOT / "truemargin_stack" / "app_stack.py").read_text()
    assert "truemargin_stack.evidence" not in (ROOT / "truemargin_stack" / "app_stack.py").read_text()
