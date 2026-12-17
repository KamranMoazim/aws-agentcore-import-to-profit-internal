"""Monthly, on the 1st: build last month's evidence pack and write it, once, to the Object Lock
bucket. Thin: the pack is truemargin.evidence.pack.build; this gathers its inputs and stores it.

    {"month": "2026-12"}                   optional; default: the month before today (UTC)
    {"month": "2026-12", "final": true}    after the controller posted the fixes: the final pack

The run on the 1st records the month as it was found. Fixes are posted after it, so the final pack
goes beside it under packs/<month>/final/, also written once; nothing is overwritten.

Write once: if the month's manifest is already in the bucket the run stops and says so. Each
object goes up with a SHA-256 checksum (S3 refuses an Object Lock upload without one) and gets
the bucket's default retention; nobody can delete or overwrite it until that ends.
"""
from __future__ import annotations

import base64
import json
import logging
import os
from datetime import date, datetime, timezone
from pathlib import Path

from truemargin.evidence import chain, close, pack

log = logging.getLogger()
log.setLevel(logging.INFO)

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "config").is_dir() else HERE.parents[1]      # the bundle, or the repo
_db = _s3 = _appconfig = None


def database():
    global _db
    if _db is None:
        from db.runtime import data_api_from_env
        _db = data_api_from_env()
    return _db


def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3")
    return _s3


def appconfig():
    global _appconfig
    if _appconfig is None:
        import boto3
        _appconfig = boto3.client("appconfig")
    return _appconfig


def default_month(now: datetime) -> str:
    return pack.previous_month(f"{now:%Y-%m}")


def month_end(month: str) -> date:
    start, end = pack.month_bounds(month)
    return date.fromordinal(end.date().toordinal() - 1)


def policies() -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((ROOT / "policies").glob("*")) if p.is_file()}


def models() -> dict:
    return json.loads((ROOT / "config" / "models.json").read_text())


def eval_report() -> dict | None:
    """Day 27's gate on the pinned models, scored in-process from the bundled recordings."""
    try:
        from truemargin.evals import cases, gate
        from truemargin.evals import models as pins
        return gate.run(cases.load(cases.CASES_DIR), pins.load(), pins.load_gate()).as_dict()
    except Exception as e:                       # noqa: BLE001 - the pack says why, it does not stop
        return {"status": "not run", "why": f"{type(e).__name__}: {e}"}


def stop_history() -> list[dict]:
    """Day 29's switch: every deployment of the agent-switch profile, and what each version said."""
    app_name, env_name, profile_name = (os.environ.get(k) for k in ("SWITCH_APP", "SWITCH_ENV", "SWITCH_PROFILE"))
    if not app_name:
        return []
    c = appconfig()
    app = next(a["Id"] for a in c.list_applications()["Items"] if a["Name"] == app_name)
    env = next(e["Id"] for e in c.list_environments(ApplicationId=app)["Items"] if e["Name"] == env_name)
    prof = next(p["Id"] for p in c.list_configuration_profiles(ApplicationId=app)["Items"] if p["Name"] == profile_name)
    deployments = [d for d in c.list_deployments(ApplicationId=app, EnvironmentId=env)["Items"]
                   if d.get("ConfigurationName") == profile_name]       # the environment may deploy other profiles
    versions = {}
    for d in deployments:
        n = int(d["ConfigurationVersion"])
        if n not in versions:
            v = c.get_hosted_configuration_version(ApplicationId=app, ConfigurationProfileId=prof, VersionNumber=n)
            versions[n] = v["Content"].read()
    return pack.stop_history(deployments, versions)


def _exists(bucket: str, key: str) -> bool:
    try:
        s3().head_object(Bucket=bucket, Key=key)
        return True
    except Exception as e:                       # noqa: BLE001
        if getattr(e, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def previous_anchor(bucket: str, month: str) -> chain.Anchor | None:
    """Last month's head: from its final pack if there is one, else from the pack of the 1st."""
    before = pack.previous_month(month)
    for final in (True, False):
        key = pack.key_prefix(before, final) + "chain/anchor.json"
        if _exists(bucket, key):
            head = json.loads(s3().get_object(Bucket=bucket, Key=key)["Body"].read())["head"]
            return chain.Anchor.from_dict(head) if head else None
    return None


def put(bucket: str, key: str, body: bytes) -> None:
    ctype = "text/markdown" if key.endswith(".md") else "text/csv" if key.endswith(".csv") else "application/json"
    s3().put_object(Bucket=bucket, Key=key, Body=body, ContentType=ctype, ChecksumAlgorithm="SHA256",
                    ChecksumSHA256=base64.b64encode(bytes.fromhex(pack.sha256(body))).decode("ascii"))


def handler(event, context=None):
    from db import evidence_repo, fx_repo
    bucket = os.environ["EVIDENCE_BUCKET"]
    now = datetime.now(timezone.utc)
    month = (event or {}).get("month") or default_month(now)
    final = bool((event or {}).get("final"))
    prefix = pack.key_prefix(month, final)
    if _exists(bucket, prefix + pack.MANIFEST):
        return {"month": month, "final": final, "status": "exists",
                "why": "this pack is already in the bucket; Object Lock keeps it as written"}
    db = database()
    records = evidence_repo.decision_records(db)
    anchor = previous_anchor(bucket, month)
    checked = chain.verify(records, anchor).as_dict()
    end = month_end(month)
    rate = fx_repo.rate_on(db, "CNY", end)
    inputs = evidence_repo.close_inputs(db, end, cny_per_usd=rate.rate if rate else None,
                                        cny_rate_date=rate.rate_date if rate else None, chain=checked)
    built = pack.build(pack.Inputs(
        month=month, generated_at=now, records=records, close=close.run(inputs).as_dict(), policies=policies(),
        stop_history=stop_history(), models=models(), eval_report=eval_report(),
        costs=evidence_repo.shipment_costs(db), payments=evidence_repo.payment_runs(db, month),
        previous_anchor=anchor))
    for path, body in built.files.items():
        if path != pack.MANIFEST:
            put(bucket, prefix + path, body)
    put(bucket, prefix + pack.MANIFEST, built.files[pack.MANIFEST])        # last: its presence means complete
    m = built.manifest
    log.info(json.dumps({"month": month, "files": len(m["files"]), "packHash": m["packHash"],
                         "chainIntact": built.chain.intact}))
    return {"month": month, "final": final, "status": "written", "files": len(m["files"]) + 1, "packHash": m["packHash"],
            "chainIntact": built.chain.intact, "readyToClose": json.loads(built.files["close/checklist.json"])["readyToClose"]}
