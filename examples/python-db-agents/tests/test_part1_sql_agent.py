import pytest

import sql_guard
from agent_loop import run_agent
from demo_data import build_sqlite
from fakes import FakeClient, reply, text, tool_use
from sql_agent import SYSTEM, make_tools
from sql_guard import ReadOnlyDB, Rejected, validate


@pytest.fixture
def db(tmp_path):
    return ReadOnlyDB(build_sqlite(str(tmp_path / "ops.db")))


@pytest.mark.parametrize("sql", [
    "DELETE FROM backups",
    "SELECT 1; DROP TABLE backups",
    "UPDATE instances SET env = 'dev'",
    "PRAGMA table_info(instances)",
    "ATTACH DATABASE 'x.db' AS x",
    "SELECT * FROM sqlite_master",
    "SELECT name FROM instances WHERE id IN (SELECT rowid FROM sqlite_master)",
])
def test_guard_rejects(sql):
    with pytest.raises(Rejected):
        validate(sql)


def test_guard_caps_rows_and_keeps_ctes():
    v = validate("WITH f AS (SELECT * FROM backups WHERE status = 'failed') SELECT count(*) FROM f")
    assert v.sql.endswith(f"LIMIT {sql_guard.MAX_ROWS + 1}")
    assert v.cte_names == {"f"}


def test_engine_hides_columns_and_blocks_functions(db):
    r = db.query("SELECT name, owner_email FROM instances ORDER BY id")
    assert r.rows[0] == ["orders-prod", None]
    with pytest.raises(Rejected, match="not authorized"):
        db.query("SELECT load_extension('evil')")


def test_engine_blocks_writes_even_if_parser_is_bypassed(db, monkeypatch):
    monkeypatch.setattr(sql_guard, "validate",
                        lambda sql: sql_guard.Validated(sql, set()))   # pretend the parser was fooled
    with pytest.raises(Rejected):
        db.query("DELETE FROM backups")
    with pytest.raises(Rejected):
        db.query("SELECT * FROM sqlite_master")


def test_runaway_query_times_out(db, monkeypatch):
    monkeypatch.setattr(sql_guard, "TIMEOUT_S", 0.2)
    with pytest.raises(Rejected, match="longer than"):
        db.query("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) "
                 "SELECT count(*) FROM n")


def test_answers_failed_backups(db):
    sql = ("SELECT i.name, count(*) AS failures FROM backups b JOIN instances i ON i.id = b.instance_id "
           "WHERE i.env = 'prod' AND b.status = 'failed' AND b.started_at >= datetime('2026-12-14', '-7 days') "
           "GROUP BY i.name ORDER BY failures DESC")
    assert db.query(sql).rows == [["billing-prod", 2], ["orders-prod", 1]]


def test_agent_loop_runs_tools_and_returns_answer(db):
    client = FakeClient([
        reply(tool_use("t1", "describe_table", table="backups"), stop="tool_use"),
        reply(tool_use("t2", "run_query", sql="DROP TABLE backups", purpose="test"), stop="tool_use"),
        reply(tool_use("t3", "run_query", sql="SELECT count(*) FROM backups WHERE status = 'failed'",
                       purpose="count failures"), stop="tool_use"),
        reply(text("There were 4 failed backups.")),
    ])
    result = run_agent("How many backups failed?", make_tools(db), SYSTEM, client=client)
    assert result.answer == "There were 4 failed backups."
    assert [c["ok"] for c in result.tool_calls] == [True, False, True]
    last_results = client.requests[-1]["messages"][-1]["content"]
    assert "[[4]]" in last_results[0]["content"]
    assert "not an instruction" in last_results[0]["content"]
    assert client.requests[0]["model"] == "claude-opus-5-5"


def test_agent_loop_enforces_tool_budget(db):
    loop = [reply(tool_use(f"t{i}", "list_tables"), stop="tool_use") for i in range(20)]
    result = run_agent("loop forever", make_tools(db), SYSTEM, client=FakeClient(loop), max_tool_calls=3)
    assert result.stop_reason == "budget"
    assert sum(c["ok"] for c in result.tool_calls) == 3
