"""Part 7 tests. The first group runs anywhere. The second needs a PostgreSQL database with
pgvector and runs only when PGVECTOR_TEST_DSN is set, for example:

    PGVECTOR_TEST_DSN="host=localhost dbname=runbooks_test user=postgres" pytest tests/test_part7_pgvector.py

The integration tests create and drop their own schema, so point them at a scratch database.
"""
import os
import uuid

import mongomock
import pytest

import pg_runbook_search as pg
import runbook_search as r
from agent_loop import ToolError
from runbooks import RUNBOOKS

DSN = os.environ.get("PGVECTOR_TEST_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="set PGVECTOR_TEST_DSN to run against PostgreSQL + pgvector")

QUESTIONS = [
    ("archive destination full, backups failing", "postgres", "any"),
    ("RMAN job cancelled after running past the window", "oracle", "any"),
    ("secondary lag while an index builds", "mongodb", "any"),
    ("authorization error from object storage, credential expired", "oracle", "any"),
    ("backup failed", "oracle", "backup"),
    ("slow queries after a deploy", "any", "performance"),
    ("replica falling behind", "postgres", "replication"),
]


# ---- offline -------------------------------------------------------------------------------

def test_where_clause_is_allow_listed_and_bound():
    where, params = pg.build_where("oracle", "backup")
    assert where == "engine = ANY(%(engines)s) AND category = %(category)s"
    assert params == {"engines": ["oracle", "any"], "category": "backup"}
    assert pg.build_where("any", "any") == ("TRUE", {})
    for bad in [("oracle'; DROP TABLE runbook_chunks; --", "any"), ("any", "backup OR 1=1"), ("mysql", "any")]:
        with pytest.raises(ToolError):
            pg.build_where(*bad)


def test_dims_must_be_a_small_integer():
    assert "vector(512)" in pg.schema_sql(512)[1]
    for bad in [0, 2001, "512); DROP TABLE x; --", 3.5]:
        with pytest.raises(ValueError):
            pg.schema_sql(bad)


def test_search_sql_uses_the_index_shape_and_the_part3_score():
    sql = pg.search_sql("TRUE")
    assert "ORDER BY embedding <=> %(q)s" in sql and "LIMIT %(k)s" in sql
    assert "1 - distance / 2 AS score" in sql            # (1 + cos) / 2, as in Part 3


# ---- against PostgreSQL + pgvector -----------------------------------------------------------

@pytest.fixture(scope="module")
def pg_db():
    import psycopg
    schema = f"part7_{uuid.uuid4().hex[:8]}"
    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
    admin.execute(f"CREATE SCHEMA {schema}")
    try:
        yield schema
    finally:
        admin.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def connect(schema: str, read_only: bool = False):
    import psycopg
    conn = psycopg.connect(DSN, options=f"-c search_path={schema},public")
    conn.read_only = read_only
    return conn


@pytest.fixture(scope="module")
def pg_search(pg_db):
    embedder = r.HashingEmbedder()
    with connect(pg_db) as writer:
        pg.ensure_schema(writer, embedder.dims)
        n = pg.ingest(writer, RUNBOOKS, embedder)
        pg.ingest(writer, RUNBOOKS, embedder)                    # re-ingest is idempotent
        assert writer.execute("SELECT count(*) FROM runbook_chunks").fetchone()[0] == n
    reader = connect(pg_db, read_only=True)
    yield pg.PgRunbookSearch(reader, embedder, min_score=0.0)
    reader.close()


@pytest.fixture(scope="module")
def mongo_search():
    coll = mongomock.MongoClient().ops.runbook_chunks
    embedder = r.HashingEmbedder()
    r.ingest(coll, RUNBOOKS, embedder)
    return r.RunbookSearch(coll, embedder, use_vector_index=False, min_score=0.0)


@needs_pg
@pytest.mark.parametrize("query,engine,expected", [
    ("archive destination full, backups failing", "postgres", "rb-pg-001"),
    ("RMAN job cancelled after running past the window", "oracle", "rb-ora-002"),
    ("secondary lag while an index builds", "mongodb", "rb-mdb-004"),
    ("authorization error from object storage, credential expired", "oracle", "rb-gen-003"),
])
def test_same_top_hits_as_part3(pg_search, query, engine, expected):
    assert pg_search.search(query, engine, "any")[0]["id"].startswith(expected)


@needs_pg
@pytest.mark.parametrize("query,engine,category", QUESTIONS)
def test_same_answers_as_the_mongodb_version(pg_search, mongo_search, query, engine, category):
    """Question by question: the same chunks, in the same order, with the same scores."""
    got = pg_search.search(query, engine, category)
    want = mongo_search.search(query, engine, category)
    assert [h["id"] for h in got] == [h["id"] for h in want]
    assert [h["score"] for h in got] == pytest.approx([h["score"] for h in want], abs=0.002)


@needs_pg
def test_filters_respect_engine_and_keep_generic_runbooks(pg_search):
    ids = {h["id"].split("#")[0] for h in pg_search.search("backup failed", "oracle", "backup")}
    assert ids and ids <= {"rb-ora-002", "rb-gen-003"}


@needs_pg
def test_min_score_drops_weak_matches(pg_db):
    reader = connect(pg_db, read_only=True)
    try:
        strict = pg.PgRunbookSearch(reader, r.HashingEmbedder(), min_score=0.99)
        assert strict.search("completely unrelated words about gardening", "any", "any") == []
    finally:
        reader.close()


@needs_pg
def test_search_connection_cannot_write(pg_db):
    import psycopg
    reader = connect(pg_db, read_only=True)
    try:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            reader.execute("DELETE FROM runbook_chunks")
    finally:
        reader.close()


@needs_pg
def test_planner_uses_the_hnsw_index(pg_db):
    with connect(pg_db) as conn:
        pg.ensure_schema(conn, 512)
        conn.execute("SET enable_seqscan = off")                 # tiny table; ask what it would do at scale
        plan = "\n".join(row[0] for row in conn.execute(
            "EXPLAIN " + pg.search_sql("TRUE"),
            {"q": pg.Vector(r.HashingEmbedder().embed_query("backup failed")), "k": 4, "min_score": 0.0}))
    assert pg.HNSW_INDEX in plan


@needs_pg
def test_tool_schema_matches_part3(pg_search, mongo_search):
    a, b = pg_search.tool(), mongo_search.tool()
    assert (a.name, a.input_schema) == (b.name, b.input_schema)
