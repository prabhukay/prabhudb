import json
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client, StdioServerParameters

from db_mcp_server import create_server
from demo_data import build_sqlite

HERE = Path(__file__).resolve().parents[1]


@pytest.fixture
def db_path(tmp_path):
    return build_sqlite(str(tmp_path / "ops.db"))


def run(coro):
    return anyio.run(coro)


def test_tools_are_listed_as_read_only(db_path):
    async def go():
        async with Client(create_server(db_path)) as client:
            return (await client.list_tools()).tools
    tools = {t.name: t for t in run(go)}
    assert set(tools) == {"list_tables", "describe_table", "run_select"}
    assert all(t.annotations.read_only_hint for t in tools.values())
    assert set(tools["run_select"].input_schema["required"]) == {"sql", "purpose"}


def test_select_and_refusal(db_path):
    async def go():
        async with Client(create_server(db_path)) as client:
            ok = await client.call_tool("run_select", {
                "sql": "SELECT env, count(*) AS n FROM instances GROUP BY env ORDER BY env",
                "purpose": "count by env"})
            bad = await client.call_tool("run_select", {"sql": "DROP TABLE backups", "purpose": "x"})
            hidden = await client.call_tool("run_select", {"sql": "SELECT owner_email FROM instances",
                                                           "purpose": "x"})
            return ok, bad, hidden
    ok, bad, hidden = run(go)
    assert not ok.is_error and ok.structured_content["rows"] == [["dev", 1], ["prod", 3], ["stage", 1]]
    assert bad.is_error and "only SELECT" in bad.content[0].text
    assert all(row == [None] for row in hidden.structured_content["rows"])


def test_schema_resource(db_path):
    async def go():
        async with Client(create_server(db_path)) as client:
            return await client.read_resource("schema://fleet")
    text = run(go).contents[0].text
    assert "**backups**" in text and "owner_email" not in text


def test_over_stdio_like_a_real_client(db_path):
    """Launch the server as a subprocess, exactly as Claude Code or Claude Desktop would."""
    params = StdioServerParameters(command=sys.executable, args=[str(HERE / "db_mcp_server.py")],
                                   env={"FLEET_DB_PATH": db_path}, cwd=str(HERE))

    async def go():
        async with Client(params) as client:
            r = await client.call_tool("run_select", {
                "sql": "SELECT count(*) FROM backups WHERE status = 'failed'", "purpose": "smoke test"})
            return r.structured_content
    assert run(go)["rows"] == [[4]]


def test_mcp_tools_convert_for_the_claude_tool_runner(db_path):
    """Check the MCP-to-Claude tool bridge without calling the API."""
    from mcp_claude_client import mcp_tools

    async def go():
        async with Client(create_server(db_path)) as client:
            tools = {t.name: t for t in await mcp_tools(client)}
            spec = tools["run_select"].to_dict()
            out = await tools["run_select"].call({"sql": "SELECT count(*) AS n FROM incidents", "purpose": "t"})
            return spec, out
    spec, out = run(go)
    assert spec["name"] == "run_select" and "sql" in spec["input_schema"]["properties"]
    assert json.loads(out[0]["text"])["rows"] == [[5]]
