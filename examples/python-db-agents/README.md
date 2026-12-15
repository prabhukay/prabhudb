# Python for database AI agents: example code

Runnable code for the article series [Python for database AI agents](https://prabhudb.com/series/python-db-agents/).
Every example runs offline against SQLite or an in-memory MongoDB imitation, so you can read, run and test
it before pointing it at a real database.

| Part | Article | Code |
|---|---|---|
| 1 | Build a read-only SQL agent in Python | `sql_guard.py`, `agent_loop.py`, `sql_agent.py` |
| 2 | A MongoDB agent in Python with PyMongo | `mongo_agent.py` |
| 3 | Runbook search with MongoDB Vector Search | `runbook_search.py`, `runbooks.py` |
| 4 | A read-only database MCP server | `db_mcp_server.py`, `mcp_claude_client.py` |

`demo_data.py` holds the small fleet inventory every part uses (instances, backups, incidents), including
one incident whose text tries to give the agent instructions, on purpose.

## Set up

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest -q          # all tests run offline, no API key and no database server needed
```

## Run the agents

The agents call Claude, so they need credentials: `ant auth login`, or set `ANTHROPIC_API_KEY`.

```bash
python sql_agent.py "Which production instances had a failed backup in the last 7 days?"
python mongo_agent.py "Which production instances had a failed backup in the last 7 days?"
python runbook_search.py ask "billing-prod backups keep failing, what do I do?"
python mcp_claude_client.py "Which production instances had failed backups this week?"
```

| Variable | Used by | Default |
|---|---|---|
| `OPS_DB` | `sql_agent.py` | builds `ops_demo.db` here |
| `MONGODB_URI` | `mongo_agent.py`, `runbook_search.py` | in-memory mongomock with the demo data |
| `VOYAGE_API_KEY` | `runbook_search.py` with `MONGODB_URI` | toy offline embedder |
| `FLEET_DB_PATH` | `db_mcp_server.py` | `ops_demo.db` here |

Keep keys and connection strings in environment variables, never in code.

## The MCP server in Claude Code or Claude Desktop

```bash
python -c "from demo_data import build_sqlite; build_sqlite('ops_demo.db')"
claude mcp add fleet-db --env FLEET_DB_PATH="$PWD/ops_demo.db" -- "$PWD/.venv/bin/python" "$PWD/db_mcp_server.py"
```

For Claude Desktop, add the same command, arguments and environment under `mcpServers` in its config file.

## What is and is not verified

The tests cover the guards, the tools, the agent loop (with a scripted model), the MCP server over stdio and
the MCP-to-Claude tool bridge. They do not call the Claude API, Voyage AI or a real MongoDB/Atlas cluster.
`$vectorSearch` and search index creation need Atlas or a deployment with MongoDB Search; the offline path
uses an exact search in Python instead. Try each part against your own non-production database before
relying on it.
