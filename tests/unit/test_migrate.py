from pathlib import Path

import pytest

from db import migrate
from db.migrate import MigrationError, split_statements


def test_splits_on_semicolons_but_not_inside_function_bodies_quotes_or_comments():
    sql = """
    -- a comment; with a semicolon
    CREATE TABLE a (x text DEFAULT 'it''s; fine');
    /* block; comment */
    CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $$ BEGIN RETURN 1; END; $$;
    CREATE FUNCTION g() RETURNS int LANGUAGE sql AS $body$ SELECT 2; $body$;
    SELECT 1::int
    """
    stmts = split_statements(sql)
    assert len(stmts) == 4
    assert stmts[0] == "CREATE TABLE a (x text DEFAULT 'it''s; fine')"
    assert stmts[1].endswith("$$ BEGIN RETURN 1; END; $$")
    assert stmts[2].endswith("$body$ SELECT 2; $body$")
    assert stmts[3] == "SELECT 1::int"


def test_unclosed_dollar_block_is_an_error():
    with pytest.raises(MigrationError):
        split_statements("CREATE FUNCTION f() AS $$ BEGIN")


def test_real_migrations_split_cleanly():
    for m in migrate.load():
        stmts = split_statements(m.sql)
        assert stmts and all(s.strip() for s in stmts)


def test_files_must_be_numbered_without_gaps(tmp_path: Path):
    (tmp_path / "V001__a.sql").write_text("SELECT 1;")
    (tmp_path / "V003__c.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="no gaps"):
        migrate.load(tmp_path)
    (tmp_path / "v2_bad.sql").write_text("")
    with pytest.raises(MigrationError, match="does not match"):
        migrate.load(tmp_path)


def test_checksum_changes_when_a_file_changes(tmp_path: Path):
    (tmp_path / "V001__a.sql").write_text("SELECT 1;")
    first = migrate.checksum_all(tmp_path)
    (tmp_path / "V001__a.sql").write_text("SELECT 2;")
    assert migrate.checksum_all(tmp_path) != first


def test_incoterm_check_constraint_matches_the_python_rules():
    from truemargin import incoterms
    sql = (migrate.MIGRATIONS_DIR / "V002__purchasing.sql").read_text()
    listed = sql.split("incoterm IN", 1)[1].split(")", 1)[0]
    codes = {c.strip().strip("('") for c in listed.replace("\n", "").split(",")}
    assert codes == set(incoterms.CODES)
