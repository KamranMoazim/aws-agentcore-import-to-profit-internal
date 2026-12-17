"""Day 30: the monthly Lambda, with a fake S3, a fake AppConfig and the repo calls replaced by the
fixture example. What matters: every object carries a SHA-256 checksum (Object Lock refuses an upload
without one), the manifest goes last, a month is written once, and last month's anchor is read."""
import base64
import hashlib
import io
import json
from datetime import datetime, timezone

import pytest

from db import evidence_repo, fx_repo
from lambdas.evidence_pack import handler as fn
from tests.support import close_example as ce
from tests.support import evidence_example as ee
from truemargin.evidence import chain, pack


class Missing(Exception):
    def __init__(self, code="404"):
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.puts = []

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise Missing()
        return {}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, **kw):
        if kw["Key"] in self.objects:
            raise AssertionError("Object Lock: no overwrite")
        self.puts.append(kw)
        self.objects[kw["Key"]] = kw["Body"]


class FakeAppConfig:
    def __init__(self):
        self.h = ee.SWITCH

    def list_applications(self):
        return {"Items": [{"Id": "a1", "Name": "truemargin"}]}

    def list_environments(self, ApplicationId):
        return {"Items": [{"Id": "e1", "Name": "prod"}]}

    def list_configuration_profiles(self, ApplicationId):
        return {"Items": [{"Id": "p1", "Name": "agent-switch"}, {"Id": "p2", "Name": "other"}]}

    def list_deployments(self, ApplicationId, EnvironmentId):
        other = {"DeploymentNumber": 9, "ConfigurationName": "other", "ConfigurationVersion": "1"}
        return {"Items": self.h["list_deployments"]["Items"] + [other]}

    def get_hosted_configuration_version(self, ApplicationId, ConfigurationProfileId, VersionNumber):
        assert ConfigurationProfileId == "p1"
        return {"Content": io.BytesIO(json.dumps(self.h["hosted_versions"][str(VersionNumber)]["Content"]).encode())}


class Rate:
    def __init__(self, rate, rate_date):
        self.rate, self.rate_date = rate, rate_date


@pytest.fixture()
def wired(monkeypatch):
    s3 = FakeS3()
    monkeypatch.setenv("EVIDENCE_BUCKET", "evidence-bucket")
    for k, v in (("SWITCH_APP", "truemargin"), ("SWITCH_ENV", "prod"), ("SWITCH_PROFILE", "agent-switch")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(fn, "_s3", s3)
    monkeypatch.setattr(fn, "_appconfig", FakeAppConfig())
    monkeypatch.setattr(fn, "_db", object())
    monkeypatch.setattr(evidence_repo, "decision_records", lambda db: ee.records())
    monkeypatch.setattr(evidence_repo, "close_inputs",
                        lambda db, end, cny_per_usd, cny_rate_date, chain: ce.inputs(ce.DEC, chain=chain))
    monkeypatch.setattr(evidence_repo, "shipment_costs", lambda db: ee.costs())
    monkeypatch.setattr(evidence_repo, "payment_runs", lambda db, month: ee.payments())
    monkeypatch.setattr(fx_repo, "rate_on", lambda db, cur, on: Rate(*ce.rate_on(on)))
    return s3


def test_the_pack_is_written_with_a_checksum_on_every_object_and_the_manifest_last(wired):
    out = fn.handler({"month": "2026-12"})
    assert out["status"] == "written" and out["chainIntact"] is True and out["readyToClose"] is False
    keys = [p["Key"] for p in wired.puts]
    assert keys[-1] == "packs/2026-12/manifest.json" and len(keys) == out["files"] == 20
    for p in wired.puts:
        assert p["ChecksumAlgorithm"] == "SHA256"
        assert p["ChecksumSHA256"] == base64.b64encode(hashlib.sha256(p["Body"]).digest()).decode()
    files = {k.removeprefix("packs/2026-12/"): v for k, v in wired.objects.items()}
    assert pack.verify(files) == []
    assert json.loads(files["manifest.json"])["packHash"] == out["packHash"]


def test_the_lambda_reads_only_the_switch_profile_from_appconfig(wired):
    fn.handler({"month": "2026-12"})
    pv = json.loads(wired.objects["packs/2026-12/policies/versions.json"])
    assert [(s["deployment"], s["drain"]) for s in pv["stopSwitch"]] == [(1, False), (2, True), (3, False)]


def test_a_month_is_written_once(wired):
    fn.handler({"month": "2026-12"})
    n = len(wired.puts)
    again = fn.handler({"month": "2026-12"})
    assert again["status"] == "exists" and len(wired.puts) == n


def test_last_months_anchor_is_read_and_checked(wired):
    rs = ee.records()
    head = chain.verify(rs[:2]).head
    wired.objects["packs/2026-11/chain/anchor.json"] = json.dumps({"month": "2026-11", "head": head.as_dict()}).encode()
    fn.handler({"month": "2026-12"})
    a = json.loads(wired.objects["packs/2026-12/chain/anchor.json"])
    assert a["previous"] == head.as_dict()


def test_a_forged_anchor_shows_up_as_a_broken_chain(wired):
    wired.objects["packs/2026-11/chain/anchor.json"] = json.dumps(
        {"head": {"recordId": 2, "hash": "f" * 64, "count": 2}}).encode()
    out = fn.handler({"month": "2026-12"})
    assert out["chainIntact"] is False


def test_access_denied_is_not_read_as_missing(wired, monkeypatch):
    def denied(Bucket, Key):
        raise Missing("403")
    monkeypatch.setattr(wired, "head_object", denied)
    with pytest.raises(Missing):
        fn.handler({"month": "2026-12"})


def test_the_default_month_is_the_one_before():
    assert fn.default_month(datetime(2027, 1, 1, 7, tzinfo=timezone.utc)) == "2026-12"
    assert fn.month_end("2026-12").isoformat() == "2026-12-31" and fn.month_end("2027-02").isoformat() == "2027-02-28"


def test_without_the_switch_settings_there_is_no_history(monkeypatch):
    monkeypatch.delenv("SWITCH_APP", raising=False)
    assert fn.stop_history() == []


def test_the_final_pack_goes_beside_the_first_and_next_month_reads_it(wired):
    fn.handler({"month": "2026-12"})
    out = fn.handler({"month": "2026-12", "final": True})
    assert out["status"] == "written" and out["final"] is True
    assert "packs/2026-12/final/manifest.json" in wired.objects and "packs/2026-12/manifest.json" in wired.objects
    assert fn.handler({"month": "2026-12", "final": True})["status"] == "exists"
    assert fn.previous_anchor("evidence-bucket", "2027-01").record_id == 9
