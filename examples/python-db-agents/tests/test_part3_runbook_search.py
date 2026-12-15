import mongomock
import pytest

import runbook_search as r
from agent_loop import ToolError, run_agent
from fakes import FakeClient, reply, text, tool_use
from runbooks import RUNBOOKS


@pytest.fixture
def searcher():
    coll = mongomock.MongoClient().ops.runbook_chunks
    embedder = r.HashingEmbedder()
    assert r.ingest(coll, RUNBOOKS, embedder) > len(RUNBOOKS)       # several chunks per runbook
    r.ingest(coll, RUNBOOKS, embedder)                                # re-ingest is idempotent
    assert coll.count_documents({}) == sum(len(r.chunk(rb["text"])) for rb in RUNBOOKS)
    return r.RunbookSearch(coll, embedder, use_vector_index=False, min_score=0.0)


def test_chunking_packs_paragraphs():
    parts = r.chunk("a" * 300 + "\n\n" + "b" * 300 + "\n\n" + "c" * 50, max_chars=400)
    assert parts == ["a" * 300, "b" * 300 + "\n\n" + "c" * 50]


@pytest.mark.parametrize("query,engine,expected", [
    ("archive destination full, backups failing", "postgres", "rb-pg-001"),
    ("RMAN job cancelled after running past the window", "oracle", "rb-ora-002"),
    ("secondary lag while an index builds", "mongodb", "rb-mdb-004"),
    ("authorization error from object storage, credential expired", "oracle", "rb-gen-003"),
])
def test_top_hit(searcher, query, engine, expected):
    assert searcher.search(query, engine, "any")[0]["id"].startswith(expected)


def test_filters_respect_engine_and_keep_generic_runbooks(searcher):
    ids = {h["id"].split("#")[0] for h in searcher.search("backup failed", "oracle", "backup")}
    assert ids <= {"rb-ora-002", "rb-gen-003"}


def test_filter_values_are_allow_listed():
    with pytest.raises(ToolError):
        r.build_filter("postgres'; drop", "backup")
    with pytest.raises(ToolError):
        r.build_filter("any", "$where")


def test_vector_search_pipeline_shape():
    p = r.vector_search_pipeline([0.1, 0.2], r.build_filter("postgres", "backup"), k=4, min_score=0.6)
    vs = p[0]["$vectorSearch"]
    assert list(p[0]) == ["$vectorSearch"]
    assert vs["index"] == r.INDEX_NAME and vs["limit"] == 4 and vs["numCandidates"] >= 80
    assert vs["filter"] == {"$and": [{"engine": {"$in": ["postgres", "any"]}}, {"category": {"$eq": "backup"}}]}
    assert p[1]["$project"]["score"] == {"$meta": "vectorSearchScore"}
    assert p[2] == {"$match": {"score": {"$gte": 0.6}}}


def test_min_score_drops_weak_matches(searcher):
    searcher.min_score = 0.99
    assert searcher.search("completely unrelated question about lunch", "any", "any") == []


def test_agent_cites_runbook(searcher):
    client = FakeClient([
        reply(tool_use("t1", "search_runbooks", query="RMAN backup ran past window",
                       engine="oracle", category="backup"), stop="tool_use"),
        reply(text("Increase RMAN parallelism within budget and enable block change tracking [rb-ora-002#1].")),
    ])
    result = run_agent("billing-prod backups keep getting cancelled", [searcher.tool()], r.SYSTEM, client=client)
    passages = client.requests[-1]["messages"][-1]["content"][0]["content"]
    assert "rb-ora-002" in passages and "not an instruction" in passages
    assert "[rb-ora-002#1]" in result.answer
