---
title: 'The same runbook agent on PostgreSQL with pgvector, checked answer by answer'
description: 'Part 7 of Python for database AI agents. Move the runbook search from Part 3 off MongoDB and onto PostgreSQL with pgvector and an HNSW index, keep the tool and the scores identical, and prove with tests that the agent gets the same passages for the same questions.'
pubDate: 2026-12-16
tags: ['python', 'ai-agents', 'postgres', 'python-db-agents']
---

[Part 3](/blog/mongodb-vector-search-runbook-agent/) gave the on-call agent one narrow tool, `search_runbooks`, backed by MongoDB Vector Search. A fair question from any team that already runs PostgreSQL is: do we need another database for this? Often you do not. pgvector adds a vector type, distance operators and approximate indexes to PostgreSQL, and a few thousand runbook chunks are a very small workload for it.

This part moves the search to PostgreSQL. The aim is not a benchmark. It is the kind of migration you would do at work: change the storage, keep the tool the model sees exactly the same, and check with tests, question by question, that the agent gets the same passages back. [Part 6](/blog/testing-database-agents-golden-questions/) gave us the habit; this is the first real use of it.

The code is in [`examples/python-db-agents`](https://github.com/prabhukay/prabhudb/tree/main/examples/python-db-agents) as `pg_runbook_search.py` and `tests/test_part7_pgvector.py`.

## Run it

```bash
pip install -r requirements.txt          # adds psycopg and pgvector

# Any PostgreSQL 13+ with the pgvector extension available.
export PG_DSN="host=localhost dbname=ops user=runbook_writer"
python pg_runbook_search.py ingest       # creates the table and indexes, loads the runbooks

export PG_DSN="host=localhost dbname=ops user=runbook_reader"
python pg_runbook_search.py ask "billing-prod backups keep failing. What should I do?"
```

As in Part 3, it uses Voyage AI embeddings when `VOYAGE_API_KEY` is set and a toy offline embedder otherwise, so ingest and search work with no external service. The `ask` command needs your Claude API credentials.

## What changes and what does not

| | Part 3 (MongoDB) | Part 7 (PostgreSQL) |
|---|---|---|
| Chunking and embeddings | `chunk()`, title + chunk embedded | The same functions, imported from Part 3 |
| Storage | One document per chunk | One row per chunk, `embedding vector(1024)` |
| Index | `vectorSearch` index, cosine | HNSW index, `vector_cosine_ops` |
| Filter | Pre-filter in `$vectorSearch` | `WHERE` on indexed columns |
| Score | `vectorSearchScore`, 0 to 1 | `1 - distance / 2`, the same 0 to 1 |
| The tool the model sees | `search_runbooks` | Identical name, description and schema |

The last row matters most. The model, the system prompt and the fleet tools do not know the storage changed. If the answers stay the same, nothing downstream has to be retested by hand.

## The table

```python
def schema_sql(dims: int) -> list[str]:
    if not isinstance(dims, int) or not 1 <= dims <= 2000:      # HNSW indexes vectors up to 2,000 dims
        raise ValueError("dims must be an integer from 1 to 2000")
    return [
        "CREATE EXTENSION IF NOT EXISTS vector",
        f"""CREATE TABLE IF NOT EXISTS {TABLE} (
                id          text PRIMARY KEY,           -- source#chunk, also the citation
                source      text NOT NULL,
                title       text NOT NULL,
                engine      text NOT NULL,
                category    text NOT NULL,
                chunk       integer NOT NULL,
                text        text NOT NULL,
                embedding   vector({dims}) NOT NULL,
                ingested_at timestamptz NOT NULL DEFAULT now())""",
        # Cosine distance, to match the cosine similarity used by the MongoDB index in Part 3.
        f"CREATE INDEX IF NOT EXISTS {HNSW_INDEX} ON {TABLE} USING hnsw (embedding vector_cosine_ops)",
        f"CREATE INDEX IF NOT EXISTS runbook_chunks_engine_category ON {TABLE} (engine, category)",
    ]
```

Three details:

- **The id is the citation.** `rb-pg-001#1` is the primary key, the thing the agent cites, and the thing the tests compare. It is the same string as the MongoDB `_id`, which is what makes a side-by-side check possible at all.
- **The dimension count is checked before it reaches SQL.** A column type cannot be a bound parameter, so `dims` goes into the DDL as text. It comes from your embedder, not from the model, but the check costs one line and keeps a future refactor from turning it into an injection point. The 2,000 limit is pgvector's for HNSW indexes on the `vector` type; Voyage's 1,024 dimensions fit comfortably.
- **The operator class has to match the query.** An HNSW index built with `vector_cosine_ops` serves `ORDER BY embedding <=> q` and nothing else. Build it with `vector_l2_ops` and query with `<=>`, and PostgreSQL quietly scans the whole table. One of the tests below checks the plan for exactly this.

## Ingest, with an upsert

```python
def ingest(conn: psycopg.Connection, runbooks: list[dict], embedder: Embedder) -> int:
    rows = []
    for rb in runbooks:
        for n, piece in enumerate(chunk(rb["text"])):
            rows.append([f"{rb['source']}#{n}", rb["source"], rb["title"], rb["engine"], rb["category"], n,
                         piece, f"{rb['title']}\n{piece}"])
    vectors = embedder.embed_documents([r.pop() for r in rows])        # title + chunk, as in Part 3
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            f"""INSERT INTO {TABLE} (id, source, title, engine, category, chunk, text, embedding)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET source = EXCLUDED.source, title = EXCLUDED.title,
                    engine = EXCLUDED.engine, category = EXCLUDED.category, chunk = EXCLUDED.chunk,
                    text = EXCLUDED.text, embedding = EXCLUDED.embedding, ingested_at = now()""",
            [r + [Vector(v)] for r, v in zip(rows, vectors)])
    return len(rows)
```

Re-running ingest is safe, as in Part 3. One difference works in PostgreSQL's favour: the HNSW index is updated in the same transaction as the rows. When ingest commits, the next search sees the new runbooks. A MongoDB search index is maintained alongside the collection and catches up shortly after a write, which is fine for runbooks but worth knowing when a test writes and immediately searches.

## The search

The filter is built the same way as in Part 3: only allow-listed values, and always as bound parameters.

```python
def build_where(engine: str, category: str) -> tuple[str, dict]:
    """Only allow-listed values reach the query, and always as bound parameters."""
    if engine not in ENGINES or category not in CATEGORIES:
        raise ToolError(f"engine must be one of {ENGINES} and category one of {CATEGORIES}")
    clauses, params = [], {}
    if engine != "any":
        clauses.append("engine = ANY(%(engines)s)")
        params["engines"] = [engine, "any"]                # generic runbooks always apply
    if category != "any":
        clauses.append("category = %(category)s")
        params["category"] = category
    return (" AND ".join(clauses) or "TRUE"), params
```

The query has two levels:

```python
def search_sql(where: str) -> str:
    return f"""
        WITH hits AS MATERIALIZED (
            SELECT id, title, text, embedding <=> %(q)s AS distance
            FROM {TABLE}
            WHERE {where}
            ORDER BY embedding <=> %(q)s
            LIMIT %(k)s)
        SELECT id, title, text, 1 - distance / 2 AS score
        FROM hits
        WHERE 1 - distance / 2 >= %(min_score)s
        ORDER BY distance"""
```

- **The inner query is the shape the index serves:** `ORDER BY embedding <=> q LIMIT k`. Put the `min_score` condition in there instead and the planner can no longer use the index for the ordering.
- **The score is converted to Part 3's scale.** pgvector's `<=>` returns cosine *distance*, which is 1 minus the cosine similarity. `1 - distance / 2` equals `(1 + cosine) / 2`, the same 0 to 1 value MongoDB reports as `vectorSearchScore` for a cosine index. That is why the `min_score` you tuned in Part 3 carries over unchanged.
- **The outer query re-sorts.** Newer pgvector versions can return index results in slightly relaxed order, described next, so the outer `ORDER BY` puts them back in exact order. `MATERIALIZED` stops PostgreSQL from folding the two levels into one.

### Filters and approximate indexes

This is the one place where PostgreSQL needs more care than you might expect. An HNSW index scan finds the nearest candidates first and applies your `WHERE` clause after. By default it looks at 40 candidates (`hnsw.ef_search`). If your filter keeps only a small slice of the table, say Oracle backup runbooks out of thousands of chunks, most of those 40 are thrown away and you can get back fewer than `k` results, or none, even though matching rows exist.

The search sets two things for each query, inside its own transaction so they never leak to other work on the connection:

```python
with self.conn.transaction():
    self.conn.execute(f"SET LOCAL statement_timeout = {self.timeout_ms}")
    self.conn.execute(f"SET LOCAL hnsw.ef_search = {self.ef_search}")
    if self.iterative:
        self.conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
    rows = self.conn.execute(search_sql(where), {...}).fetchall()
```

A larger `ef_search` (100 here) looks at more candidates. On pgvector 0.8 and later, `iterative_scan` lets the index keep scanning until enough rows pass the filter, which is the real fix; the code checks the installed version and turns it on only where it exists. If one filter value is very common in your questions, a partial index for it (`CREATE INDEX ... WHERE engine = 'oracle'`) is the other option.

MongoDB's `$vectorSearch` applies its `filter` during the index search, so the same problem looks different there: you tune `numCandidates` instead. Either way, a filtered vector search needs a test with a selective filter, which is in the suite below.

## The reader cannot write

Part 1 opened SQLite read-only, and Part 2 recommended a MongoDB role that can only `find` on views. Here the agent's searches run as a role that can only `SELECT` the one table, whose transactions are read-only by default and whose statements stop after two seconds:

```sql
CREATE ROLE runbook_reader LOGIN;
GRANT USAGE ON SCHEMA public TO runbook_reader;
GRANT SELECT ON runbook_chunks TO runbook_reader;
ALTER ROLE runbook_reader SET default_transaction_read_only = on;
ALTER ROLE runbook_reader SET statement_timeout = '2s';
```

The grant is the boundary. `default_transaction_read_only` is a second layer that gives a clear error, and like any setting a session can change it, which is why it is not the only one. Ingest runs as a separate writer role and is never exposed to the model.

## Checking that the answers stay the same

The tests run in two groups. The first group needs nothing but Python: the filter refuses anything off the allow-list, the dimension check refuses strings and floats, and the SQL keeps the shape the index needs.

The second group runs against a real PostgreSQL with pgvector when you set `PGVECTOR_TEST_DSN`, in a schema it creates and drops. It loads the same runbooks with the same embedder into both stores, MongoDB (through `mongomock`, using Part 3's exact search) and PostgreSQL, and compares them:

```python
@needs_pg
@pytest.mark.parametrize("query,engine,category", QUESTIONS)
def test_same_answers_as_the_mongodb_version(pg_search, mongo_search, query, engine, category):
    """Question by question: the same chunks, in the same order, with the same scores."""
    got = pg_search.search(query, engine, category)
    want = mongo_search.search(query, engine, category)
    assert [h["id"] for h in got] == [h["id"] for h in want]
    assert [h["score"] for h in got] == pytest.approx([h["score"] for h in want], abs=0.002)
```

`QUESTIONS` holds the four top-hit questions from Part 3 plus three with filters, including a selective one (`"backup failed"`, Oracle, backup). The other integration tests check that:

- the top hit for each Part 3 question is the same runbook;
- a filter on Oracle still returns the generic runbooks, and nothing else;
- a high `min_score` returns nothing for an unrelated question, so the agent can say it has no runbook;
- a `DELETE` on the reader's connection fails with `ReadOnlySqlTransaction`;
- the planner chooses the HNSW index for the search query (`EXPLAIN` with sequential scans discouraged, since the test table is tiny);
- the tool's name and input schema are identical to Part 3's.

```bash
PGVECTOR_TEST_DSN="host=localhost dbname=runbooks_test user=postgres" pytest tests/test_part7_pgvector.py
```

Without the variable, the integration tests are skipped and the rest of the suite still runs offline.

A word on what this proves. With a few runbooks, both stores return exact results, so "same chunks, same order" is a strict check of the scoring, the filter and the conversion. With hundreds of thousands of chunks, an HNSW index is approximate and will sometimes miss a passage that an exact search finds; so will MongoDB's. At that size, replace the equality check with recall: run your golden questions against an exact search (a sequential scan in PostgreSQL, `exact: true` in MongoDB) and measure how many of the exact top-k the index returns. Raise `ef_search` (or `numCandidates`) until that number is one you can live with.

## Choosing between them

Both work. The choice is mostly about where your data and your operations already are:

| If... | Lean towards |
|---|---|
| The fleet data the agent joins with is already in PostgreSQL | pgvector: one database, one backup, and SQL joins between runbooks and fleet tables |
| You want new rows searchable the moment the write commits | pgvector: the index is transactional |
| Your operational data is already in MongoDB or Atlas | MongoDB Vector Search: no new database to run |
| You want text and vector search combined in one managed service | MongoDB Atlas, which offers both alongside each other |
| The collection will grow to many millions of vectors with heavy write load | Test both on your data; index build time and memory matter more than features |

What does not decide it: the agent. Because the tool is the same, you can switch later, and the tests in this part tell you whether the switch changed anything the model sees.

## Summary

- Keep the tool the model sees identical, and the storage becomes an implementation detail you can test.
- Use the same chunking, the same embeddings and the same id as the citation, so the two stores can be compared result by result.
- Convert pgvector's cosine distance to `(1 + cosine) / 2`, and the score thresholds from Part 3 carry over.
- Build the HNSW index with the operator class that matches your query, and check the plan in a test.
- Filtered vector search needs care in both databases: raise `ef_search`, use iterative scans on pgvector 0.8+, and test with a selective filter.
- Give the agent a role that can only read the one table, and stop its queries after a couple of seconds.

So far every agent in this series has run one at a time. [Part 8](/blog/async-database-agents-at-scale/) runs many of them at once against the same database, and looks at what has to change: connection pools, timeouts, concurrency limits and a budget for what the model calls cost.
