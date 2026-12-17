"""Part 7: the runbook retrieval agent from Part 3, on PostgreSQL with pgvector.

Same chunks, same embeddings, same tool and the same answers, so you can compare the two
stores on your own questions before choosing one.

    PG_DSN="host=localhost dbname=ops user=runbook_writer" python pg_runbook_search.py ingest
    PG_DSN="host=localhost dbname=ops user=runbook_reader" python pg_runbook_search.py ask "billing-prod backups keep failing"

With VOYAGE_API_KEY set it uses Voyage embeddings; without it, the toy offline embedder.
"""
from __future__ import annotations

import os
import sys

import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector

from agent_loop import Tool, ToolError, run_agent
from runbook_search import CATEGORIES, ENGINES, SYSTEM, Embedder, HashingEmbedder, chunk

TABLE = "runbook_chunks"
HNSW_INDEX = "runbook_chunks_embedding_hnsw"

# Roles for a real deployment: the agent's searches run as a reader that cannot write
# and cannot run for long; ingest runs as a separate writer.
ROLES_SQL = """
CREATE ROLE runbook_reader LOGIN;
GRANT USAGE ON SCHEMA public TO runbook_reader;
GRANT SELECT ON runbook_chunks TO runbook_reader;
ALTER ROLE runbook_reader SET default_transaction_read_only = on;
ALTER ROLE runbook_reader SET statement_timeout = '2s';
"""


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


def ensure_schema(conn: psycopg.Connection, dims: int) -> None:
    with conn.transaction():
        for stmt in schema_sql(dims):
            conn.execute(stmt)
    register_vector(conn)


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


def search_sql(where: str) -> str:
    # The inner query is what the HNSW index serves: ORDER BY distance LIMIT k.
    # The outer query re-sorts (iterative scans may return near-sorted rows) and drops weak matches.
    # Score is (1 + cosine similarity) / 2, the same 0..1 scale as MongoDB's vectorSearchScore.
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


def pgvector_version(conn: psycopg.Connection) -> tuple[int, ...]:
    row = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
    return tuple(int(x) for x in row[0].split(".")) if row else (0,)


class PgRunbookSearch:
    def __init__(self, conn: psycopg.Connection, embedder: Embedder, k: int = 4, min_score: float = 0.55,
                 ef_search: int = 100, timeout_ms: int = 2000):
        register_vector(conn)
        self.conn, self.embedder, self.k, self.min_score = conn, embedder, k, min_score
        self.ef_search, self.timeout_ms = int(ef_search), int(timeout_ms)
        # pgvector 0.8 added iterative index scans, which keep scanning when a filter removes hits.
        self.iterative = pgvector_version(conn) >= (0, 8, 0)
        conn.rollback()

    def search(self, query: str, engine: str = "any", category: str = "any") -> list[dict]:
        if not query.strip() or len(query) > 500:
            raise ToolError("query must be 1 to 500 characters")
        where, params = build_where(engine, category)
        qv = Vector(self.embedder.embed_query(query))
        with self.conn.transaction():
            # SET LOCAL lasts until the end of this transaction only. Values are ints we control.
            self.conn.execute(f"SET LOCAL statement_timeout = {self.timeout_ms}")
            self.conn.execute(f"SET LOCAL hnsw.ef_search = {self.ef_search}")
            if self.iterative:
                self.conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            rows = self.conn.execute(search_sql(where),
                                     {**params, "q": qv, "k": self.k, "min_score": self.min_score}).fetchall()
        return [{"id": r[0], "title": r[1], "score": round(float(r[3]), 3), "text": r[2]} for r in rows]

    def tool(self) -> Tool:
        return Tool(
            "search_runbooks",
            "Semantic search over the team's runbooks. Returns up to 4 passages with ids to cite. "
            "Use engine and category to narrow the search; use 'any' when unsure.",
            {"type": "object",
             "properties": {"query": {"type": "string", "description": "Symptoms or a question, in plain words."},
                            "engine": {"type": "string", "enum": ENGINES},
                            "category": {"type": "string", "enum": CATEGORIES}},
             "required": ["query", "engine", "category"], "additionalProperties": False},
            self.search,
        )


def main() -> None:
    from runbook_search import VoyageEmbedder
    from runbooks import RUNBOOKS
    dsn = os.environ.get("PG_DSN")
    if not dsn:
        sys.exit("set PG_DSN to a PostgreSQL database with the pgvector extension available")
    cmd, question = (sys.argv[1] if len(sys.argv) > 1 else "ask"), " ".join(sys.argv[2:])
    embedder: Embedder = VoyageEmbedder() if os.environ.get("VOYAGE_API_KEY") else HashingEmbedder()
    with psycopg.connect(dsn, application_name="runbook-agent") as conn:
        if cmd == "ingest":
            ensure_schema(conn, embedder.dims)
            print(f"ingested {ingest(conn, RUNBOOKS, embedder)} chunks")
            return
        min_score = 0.55 if isinstance(embedder, VoyageEmbedder) else 0.0
        searcher = PgRunbookSearch(conn, embedder, min_score=min_score)
        result = run_agent(question or "billing-prod backups keep failing. What should I do?",
                           [searcher.tool()], SYSTEM)
        print(result.answer)


if __name__ == "__main__":
    main()
