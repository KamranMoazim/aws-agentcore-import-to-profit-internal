"""Day 30: the public-release scan. It lists, it never writes; these tests plant one of each thing
on a throwaway tree, run the script in dry-run mode, and check the tree is byte for byte the same."""
import hashlib
import importlib.util
import json

import pytest

from tests.conftest import ROOT
from truemargin.evidence import release

SCRIPT = ROOT / "scripts" / "public_release.py"
REAL_ACCT = "2109" + "87654321"                         # built here so this file is not itself a hit
KEY = "AKIA" + "Z" * 16
PLANTED = {
    ".task-notes/day30.md": "notes for the next session\n",
    "cdk.context.json": "{}\n",
    "app.py": f'ARN = "arn:aws:iam::{REAL_ACCT}:role/deployer"\nDOC = "arn:aws:iam::111122223333:role/x"\n'
              f'BUCKET = "arn:aws:s3:::evidence"\nKEY = "{KEY}"\n',
    "PLAN.md": "- Working repo: `shop-" + "internal` (private).\n",
    "docs/articles/30.md": "# Title\n\n[Before posting: check the numbers]\n",
    "tests/support/fake.py": 'TOKEN = "sk_test_' + "a1b2c3d4e5f6" + '"\nCFG = {"client_secret": "<CLIENT-SECRET>"}\n',
    "tests/support/people.py": 'A = "ana@example.com"\nB = "lisa' + '@realfactory.cn"\nC = "x@site.example"\n',
    "tests/fixtures/mercury/recorded.json": '{"id": "rec_1"}\n',
    "tests/fixtures/mercury/made.json": '{"_note": "Hand-written from the docs, not captured.", "id": "rec_2"}\n',
    "docs/diagrams/day30.png": "\x89PNG not text",
}


@pytest.fixture()
def tree(tmp_path):
    for p, body in PLANTED.items():
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text(body)
    return tmp_path


def snapshot(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}


def by(hits):
    return sorted((h.path, h.rule, h.action) for h in hits)


def test_each_planted_thing_is_listed_with_what_to_do(tree):
    hits = release.scan(tree)
    assert by(hits) == sorted([
        (".task-notes/day30.md", "path", "remove"),
        ("cdk.context.json", "path", "remove"),
        ("app.py", "arn", "scrub"), ("app.py", "arn", "keep"), ("app.py", "aws_access_key", "scrub"),
        ("PLAN.md", "internal_repo", "scrub"),
        ("docs/articles/30.md", "posting_note", "scrub"),
        ("tests/support/fake.py", "sandbox_key", "scrub"), ("tests/support/fake.py", "secret_value", "keep"),
        ("tests/support/people.py", "email", "review"),
        ("tests/fixtures/mercury/recorded.json", "recorded_response", "review"),
        ("tests/fixtures/mercury/made.json", "recorded_response", "keep"),
    ])


def test_the_report_never_prints_a_whole_secret(tree):
    text = json.dumps([h.as_dict() for h in release.scan(tree)])
    assert KEY not in text and REAL_ACCT not in text and "a1b2c3d4e5f6" not in text
    assert "AWS documentation placeholder 111122223333" in text


def test_the_dry_run_lists_and_changes_nothing(tree, capsys):
    spec = importlib.util.spec_from_file_location("public_release", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    before = snapshot(tree)
    assert mod.main(["--dry-run", "--root", str(tree)]) == 1
    out = capsys.readouterr().out
    assert out.startswith("dry run: nothing was changed") and "remove 2, scrub 5, review 2, keep 3" in out
    assert mod.main(["--dry-run", "--json", "--root", str(tree)]) == 1
    assert json.loads(capsys.readouterr().out)["summary"]["actions"]["remove"] == 2
    assert snapshot(tree) == before
    with pytest.raises(SystemExit):
        mod.main(["--root", str(tree)])                      # there is no mode that writes


def test_a_clean_tree_passes(tmp_path):
    (tmp_path / "README.md").write_text("Nothing private here. arn:aws:iam::123456789012:root\n")
    hits = release.scan(tmp_path)
    assert [h.action for h in hits] == ["keep"]
    assert release.summary(hits)["actions"] == {"remove": 0, "scrub": 0, "review": 0, "keep": 1}


def test_this_repo_has_no_keys_and_its_private_names_are_on_the_list():
    hits = release.scan(ROOT)
    assert not [h for h in hits if h.rule in ("aws_access_key", "path")]
    plan = {h.detail for h in hits if h.path == "PLAN.md" and h.rule == "internal_repo"}
    assert any("import-to-profit-" + "internal" in d for d in plan)
    assert all(h.action == "keep" for h in hits if h.rule == "arn")      # every ARN uses a documentation account
