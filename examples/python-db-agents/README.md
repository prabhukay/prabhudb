# Python for database AI agents: example code

Runnable code for the article series [Python for database AI agents](https://prabhudb.com/series/python-db-agents/).
Every example runs offline against SQLite or an in-memory MongoDB imitation, so you can read, run and test
it before pointing it at a real database. Part 7 also has tests that run against PostgreSQL with pgvector
when you point them at one.

| Part | Article | Code |
|---|---|---|
| 1 | Build a read-only SQL agent in Python | `sql_guard.py`, `agent_loop.py`, `sql_agent.py` |
| 2 | A MongoDB agent in Python with PyMongo | `mongo_agent.py` |
| 3 | Runbook search with MongoDB Vector Search | `runbook_search.py`, `runbooks.py` |
| 4 | A read-only database MCP server | `db_mcp_server.py`, `mcp_claude_client.py` |
| 5 | Human approval for database changes | `approval_queue.py`, `change_agent.py` |
| 6 | Testing database agents with golden questions | `evals.py`, `golden_questions.json`, `tests/cassettes/` |
| 7 | The runbook agent on PostgreSQL with pgvector | `pg_runbook_search.py` |
| 8 | Many agents at once: async, pools, timeouts, budgets | `async_agents.py` |

`demo_data.py` holds the small fleet inventory every part uses (instances, backups, incidents), including
one incident whose text tries to give the agent instructions, on purpose.

## Set up

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest -q          # all tests run offline, no API key and no database server needed
```

Optional extras:

```bash
# Part 7 and the Part 8 pool test against a scratch PostgreSQL that has pgvector available.
# The tests create and drop their own schema.
PGVECTOR_TEST_DSN="host=localhost dbname=scratch user=postgres" pytest -q

# Part 6 golden questions against the real model (costs money; nothing is saved).
RUN_LIVE_EVALS=1 pytest -q tests/test_part6_evals.py
```

## Run the agents

The agents call Claude, so they need credentials: `ant auth login`, or set `ANTHROPIC_API_KEY`.

```bash
python sql_agent.py "Which production instances had a failed backup in the last 7 days?"
python mongo_agent.py "Which production instances had a failed backup in the last 7 days?"
python runbook_search.py ask "billing-prod backups keep failing, what do I do?"
python mcp_claude_client.py "Which production instances had failed backups this week?"

python change_agent.py "billing-prod backups keep failing; queue a rerun"   # proposes only
python approval_queue.py list                                              # a person reviews
python approval_queue.py show 1
python approval_queue.py approve 1 --as alice --hash <plan hash from show>
python approval_queue.py execute 1

python evals.py --mode replay             # golden questions from the saved cassettes, offline
python evals.py --mode live --repeat 3    # the same questions against the real model

PG_DSN="host=localhost dbname=ops user=runbook_writer" python pg_runbook_search.py ingest
PG_DSN="host=localhost dbname=ops user=runbook_reader" python pg_runbook_search.py ask "billing-prod backups keep failing"

python async_agents.py                    # six questions, four agents at a time
```

| Variable | Used by | Default |
|---|---|---|
| `OPS_DB` | `sql_agent.py` | builds `ops_demo.db` here |
| `MONGODB_URI` | `mongo_agent.py`, `runbook_search.py` | in-memory mongomock with the demo data |
| `VOYAGE_API_KEY` | `runbook_search.py` with `MONGODB_URI` | toy offline embedder |
| `FLEET_DB_PATH` | `db_mcp_server.py` | `ops_demo.db` here |
| `APPROVALS_DB` | `approval_queue.py`, `change_agent.py` | `approvals.db` here |
| `PG_DSN` | `pg_runbook_search.py` | none; required |
| `AGENT_CONCURRENCY` | `async_agents.py` | 4 model requests at once |
| `PGVECTOR_TEST_DSN` | Part 7 and Part 8 tests | those tests are skipped |
| `RUN_LIVE_EVALS` | Part 6 live test | skipped |

Keep keys and connection strings in environment variables, never in code.

## The MCP server in Claude Code or Claude Desktop

```bash
python -c "from demo_data import build_sqlite; build_sqlite('ops_demo.db')"
claude mcp add fleet-db --env FLEET_DB_PATH="$PWD/ops_demo.db" -- "$PWD/.venv/bin/python" "$PWD/db_mcp_server.py"
```

For Claude Desktop, add the same command, arguments and environment under `mcpServers` in its config file.

## What is and is not verified

The tests cover the guards, the tools, the agent loops (with a scripted model, sync and async), the MCP
server over stdio, the MCP-to-Claude tool bridge, the approval queue end to end, the golden-question
grader, and the pool, timeout and budget logic of Part 8. With `PGVECTOR_TEST_DSN` set they also run the
Part 7 search and the Part 8 connection pool against a real PostgreSQL; they were run on PostgreSQL 16
with pgvector 0.6 (iterative index scans need pgvector 0.8 and are switched on only where available).

They do not call the Claude API, Voyage AI or a real MongoDB/Atlas cluster. The Part 6 cassettes in
`tests/cassettes/` are scripted examples that show the format; record your own with
`python evals.py --mode record` before relying on replay. `$vectorSearch` and search index creation need
Atlas or a deployment with MongoDB Search; the offline path uses an exact search in Python instead. Try each
part against your own non-production database before relying on it.
