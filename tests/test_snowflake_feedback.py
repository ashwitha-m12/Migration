"""Colleague feedback: dynamic tables + pipes, the object tree, Undo restore, and a fix for every failure."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import engine  # noqa: E402
from core.fixes import fix_for  # noqa: E402
from tests.test_engine import FakeSnowflake, _sf  # noqa: E402

DT_DDL = ("create or replace dynamic table SALES_DB.GOLD.DAILY(ID) target_lag = '1 hour' warehouse = COMPUTE_WH "
          "as select ID from SALES_DB.BRONZE.ORDERS;")
PIPE_DDL = "create or replace pipe SALES_DB.BRONZE.ORDERS_PIPE auto_ingest=true as copy into SALES_DB.BRONZE.ORDERS from @SALES_DB.BRONZE.AZ_STAGE;"


class FakeSnowflake2(FakeSnowflake):
    """Adds a dynamic table and a pipe, and (as the new account) remembers what was created or dropped."""

    def __init__(self, target=False):
        super().__init__(target)
        self.dbs, self.roles = ({"SNOWFLAKE"}, {"ACCOUNTADMIN"}) if target else ({"SNOWFLAKE", "SALES_DB"}, {"ACCOUNTADMIN", "ANALYST"})

    def answer(self, sql):
        s = " ".join(sql.split()).upper()
        if s.startswith("SHOW DYNAMIC TABLES"):
            return [{"name": "DAILY", "schema_name": "GOLD", "database_name": "SALES_DB", "warehouse": "COMPUTE_WH",
                     "text": DT_DDL}] if not self.target or "SALES_DB" in self.dbs else []
        if s.startswith("SHOW PIPES"):
            return [{"name": "ORDERS_PIPE", "schema_name": "BRONZE", "database_name": "SALES_DB",
                     "notification_channel": "arn:old", "definition": "copy into SALES_DB.BRONZE.ORDERS from @x"}]
        if s.startswith("SELECT GET_DDL('DYNAMIC_TABLE'"):
            return [(DT_DDL,)]
        if s.startswith("SELECT GET_DDL('PIPE'"):
            return [(PIPE_DDL,)]
        if s.startswith("SELECT GET_DDL('DATABASE'"):          # the database script also contains both objects
            return [("create or replace database SALES_DB;\ncreate or replace schema SALES_DB.BRONZE;\n"
                     "create or replace TABLE SALES_DB.BRONZE.ORDERS (ID NUMBER);\n" + DT_DDL + "\n" + PIPE_DDL + "\n"
                     "create or replace view SALES_DB.GOLD.BROKEN as select NOPE from SALES_DB.BRONZE.ORDERS;",)]
        if s.startswith("SELECT CURRENT_WAREHOUSE()"):
            return [("COMPUTE_WH",)]
        if s.startswith("SHOW DATABASES"):
            return [{"name": n, "origin": "", "kind": "STANDARD"} for n in sorted(self.dbs)]
        if s.startswith("SHOW ROLES"):
            return [{"name": n} for n in sorted(self.roles)]
        if s.startswith("CREATE OR REPLACE DATABASE"):
            self.dbs.add(s.split()[4].rstrip(";"))
        if s.startswith("CREATE ROLE IF NOT EXISTS"):
            self.roles.add(s.split()[5].strip('";'))
        if s.startswith("DROP DATABASE"):
            self.dbs.discard(s.split()[4].strip('"'))
        if s.startswith("DROP ROLE"):
            self.roles.discard(s.split()[4].strip('"'))
        if self.target and "SALES_DB.GOLD.BROKEN" in s:
            raise Exception("000904 (42000): SQL compilation error: error line 1 at position 7\ninvalid identifier 'NOPE'")
        if self.target and s.startswith("CREATE OR REPLACE DYNAMIC TABLE") and not any(x.upper().startswith("COPY INTO") for x in self.log):
            raise Exception("dynamic table created before its data")   # proves the order: after the data load
        return super().answer(sql)


def _backup(tmp_path, monkeypatch):
    src = _sf("SRC", FakeSnowflake2(), monkeypatch)
    inv = src.discover()
    pkg = tmp_path / "pkg"
    res = src.backup(pkg)
    return inv, pkg, res


def test_tree_shows_every_schema_and_object(tmp_path, monkeypatch):
    inv, _, _ = _backup(tmp_path, monkeypatch)
    tree = next(r for r in inv if r.kind == "database").details["tree"]
    assert set(tree) == {"BRONZE", "SILVER", "GOLD"}
    assert tree["BRONZE"]["tables"] == ["ORDERS"] and tree["BRONZE"]["pipes"] == ["ORDERS_PIPE"]
    assert tree["GOLD"]["dynamic tables"] == ["DAILY"] and tree["GOLD"]["tasks"] == ["T1"]
    assert tree["SILVER"] == {}


def test_dynamic_tables_and_pipes_are_created_after_the_data(tmp_path, monkeypatch):
    _, pkg, res = _backup(tmp_path, monkeypatch)
    assert any(r.kind == "dynamic tables" and r.status == "OK" for r in res)
    assert any(r.kind == "pipes" and r.status == "OK" for r in res)
    conn = FakeSnowflake2(target=True)
    tgt = _sf("TGT", conn, monkeypatch)
    res = tgt.restore(pkg)
    log = [" ".join(x.split()).upper() for x in conn.log]
    copy_at = next(i for i, x in enumerate(log) if x.startswith("COPY INTO"))
    dt_at = [i for i, x in enumerate(log) if x.startswith("CREATE OR REPLACE DYNAMIC TABLE")]
    pipe_at = [i for i, x in enumerate(log) if x.startswith("CREATE OR REPLACE PIPE")]
    assert dt_at and min(dt_at) > copy_at and pipe_at and min(pipe_at) > copy_at
    assert any(r.kind == "dynamic tables" and r.status == "OK" for r in res)
    assert any(r.kind == "pipe" and r.status == "MANUAL" and "SHOW PIPES" in r.action for r in res)   # auto-ingest note


def test_every_failure_has_the_full_error_the_statement_and_a_fix(tmp_path, monkeypatch):
    _, pkg, _ = _backup(tmp_path, monkeypatch)
    tgt = _sf("TGT", FakeSnowflake2(target=True), monkeypatch)
    res = engine.add_fixes(tgt, tgt.restore(pkg))
    bad = next(r for r in res if r.status == "FAILED" and "BROKEN" in r.name)
    assert bad.name == "view SALES_DB.GOLD.BROKEN"                              # names the object, not just the database
    assert "invalid identifier 'NOPE'" in bad.detail                            # full message, not cut off
    assert "SELECT NOPE FROM" in bad.detail.split(engine.STATEMENT_MARK)[1].upper()   # the statement that failed
    assert "column it uses doesn't exist" in bad.fix
    engine.write_report(pkg, "restore", "snowflake", res)
    md = (pkg / "report_restore.md").read_text()
    assert "How to fix:" in md and "Full error message" in md


def test_undo_restore_removes_only_what_the_restore_added(tmp_path, monkeypatch):
    _, pkg, _ = _backup(tmp_path, monkeypatch)
    conn = FakeSnowflake2(target=True)
    tgt = _sf("TGT", conn, monkeypatch)
    tgt.snapshot(pkg)
    tgt.restore(pkg)
    tgt.snapshot(pkg)                          # pressing Restore twice must keep the state from before the first
    assert "SALES_DB" in conn.dbs and "ANALYST" in conn.roles
    assert engine.can_undo(pkg)
    res = tgt.undo(pkg)
    assert "SALES_DB" not in conn.dbs and "ANALYST" not in conn.roles
    assert {"SNOWFLAKE"} <= conn.dbs and "ACCOUNTADMIN" in conn.roles                 # what was there stays
    assert not any(" COMPUTE_WH" in x.upper() and x.upper().startswith("DROP") for x in conn.log)
    assert any("UNDROP DATABASE" in r.message for r in res)
    assert not engine.can_undo(pkg)                                                     # done, record removed


def test_fix_rules():
    assert "CHANGE_TRACKING" in fix_for("snowflake", "Change tracking is not enabled on table X")
    assert "ACCOUNTADMIN" in fix_for("snowflake", "SQL access control error: Insufficient privileges")
    assert "Full error message" in fix_for("snowflake", "something nobody has seen before")


class FakeWithApp(FakeSnowflake2):
    """A deployed Streamlit app that only SHOW STREAMLITS IN DATABASE reports (IN ACCOUNT returns nothing)."""

    def answer(self, sql):
        s = " ".join(sql.split()).upper()
        if s.startswith("SHOW STREAMLITS IN ACCOUNT"):
            return []
        if s.startswith("SHOW STREAMLITS IN DATABASE"):
            return [{"name": "EC1QIQQIZDBXLKJW", "schema_name": "GOLD", "database_name": "SALES_DB"}]
        if s.startswith("DESC STREAMLIT"):
            return [{"main_file": "streamlit_app.py", "query_warehouse": "COMPUTE_WH"}]
        if s.startswith("LIST 'SNOW://STREAMLIT"):
            return [{"name": "versions/live/streamlit_app.py"}, {"name": "versions/live/environment.yml"}]
        if s.startswith("GET 'SNOW://STREAMLIT"):
            import re
            d = Path(re.search(r"'file://(.+?)/'", sql).group(1))
            d.mkdir(parents=True, exist_ok=True)
            (d / sql.split("'")[1].rsplit("/", 1)[-1]).write_text("import streamlit as st")
            return []
        return super().answer(sql)


def test_deployed_streamlit_app_is_backed_up_and_recreated(tmp_path, monkeypatch):
    src = _sf("SRC", FakeWithApp(), monkeypatch)
    src.discover()
    pkg = tmp_path / "pkg"
    res = src.backup(pkg)
    app = [r for r in res if r.kind == "streamlit"]
    assert app and app[0].status == "OK" and "2 file(s)" in app[0].message, res
    conn = FakeWithApp(target=True)
    tgt = _sf("TGT", conn, monkeypatch)
    res = tgt.restore(pkg)
    assert any(r.kind == "streamlit" and r.status == "OK" for r in res)
    assert any(x.upper().startswith("CREATE OR REPLACE STREAMLIT") and "MAIN_FILE='STREAMLIT_APP.PY'" in x.upper() for x in conn.log)


class FakeLikeBalaji(FakeSnowflake2):
    """Balaji's real case: a view reads a dynamic table; a stage and a stream use short names."""

    def answer(self, sql):
        s = " ".join(sql.split()).upper()
        if s.startswith("SELECT GET_DDL('DATABASE'"):
            return [("create or replace database SALES_DB;\ncreate or replace schema SALES_DB.BRONZE;\n"
                     "create or replace TABLE SALES_DB.BRONZE.ORDERS (ID NUMBER);\n" + DT_DDL + "\n"
                     "create or replace view SALES_DB.GOLD.VW_MARGIN as select ID from GOLD.DAILY;",)]
        if s.startswith("SELECT GET_DDL('STREAM'"):
            return [("create or replace stream SALES_DB.BRONZE.ORDERS_STRM on table ORDERS;",)]
        if s.startswith("SHOW PIPES"):
            return []
        if self.target and "VW_MARGIN" in s and not any("DYNAMIC TABLE" in x.upper() and "CREATE" in x.upper()
                                                       and "BEFORE ITS DATA" not in x.upper() for x in self.log[:-1]
                                                       if x.upper().startswith("CREATE OR REPLACE DYNAMIC")):
            raise Exception("002003 (42S02): Object 'SALES_DB.GOLD.DAILY' does not exist or not authorized.")
        return super().answer(sql)


def test_balajis_case_view_on_dynamic_table_and_short_names(tmp_path, monkeypatch):
    src = _sf("SRC", FakeLikeBalaji(), monkeypatch)
    src.discover()
    pkg = tmp_path / "pkg"
    src.backup(pkg)
    conn = FakeLikeBalaji(target=True)
    res = _sf("TGT", conn, monkeypatch).restore(pkg)
    failed = [r for r in res if r.status == "FAILED"]
    assert not [r for r in failed if "VW_MARGIN" in r.name], failed          # created once the dynamic table exists
    assert not any(r.kind == "database" and r.status == "FAILED" for r in res)   # no double-counted summary line
    log = [" ".join(x.split()) for x in conn.log]
    i = next(n for n, x in enumerate(log) if x.upper().startswith("CREATE OR REPLACE STREAM"))
    assert log[i - 1].upper() == 'USE SCHEMA "SALES_DB"."BRONZE"'           # short "ON TABLE ORDERS" -> right database
    j = next(n for n, x in enumerate(log) if "AZ_STAGE" in x.upper() and x.upper().startswith("CREATE"))
    assert log[j - 1].upper() == 'USE SCHEMA "SALES_DB"."BRONZE"'           # short file format name -> right database
