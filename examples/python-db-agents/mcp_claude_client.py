"""Part 4: connect Claude to the fleet-db MCP server from Python.

    ANTHROPIC_API_KEY=... python mcp_claude_client.py "Which prod instances had failed backups this week?"

The SDK's tool runner drives the loop; the MCP server enforces read-only access.
"""
from __future__ import annotations

import os
import sys

import anyio
from anthropic import AsyncAnthropic
from anthropic.lib.tools.mcp import async_mcp_tool
from mcp import Client, StdioServerParameters

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = StdioServerParameters(
    command=sys.executable,
    args=[os.path.join(HERE, "db_mcp_server.py")],
    env={"FLEET_DB_PATH": os.environ.get("FLEET_DB_PATH", os.path.join(HERE, "ops_demo.db"))},
    cwd=HERE,
)


async def mcp_tools(client: Client):
    """Turn every tool the server lists into a tool the Claude tool runner can call."""
    listed = (await client.list_tools()).tools
    return [async_mcp_tool(t, client.session) for t in listed]


async def main(question: str) -> None:
    async with Client(SERVER) as mcp_client:
        runner = AsyncAnthropic().beta.messages.tool_runner(
            model="claude-opus-5-5",
            max_tokens=16000,
            max_iterations=10,                      # a hard stop on tool-call rounds
            output_config={"effort": "medium"},
            system=(mcp_client.instructions or "") + " Today is 2026-12-14.",
            tools=await mcp_tools(mcp_client),
            messages=[{"role": "user", "content": question}],
        )
        final = await runner.until_done()
        print("".join(b.text for b in final.content if b.type == "text"))


if __name__ == "__main__":
    anyio.run(main, " ".join(sys.argv[1:]) or "Which production instances had failed backups this week?")
