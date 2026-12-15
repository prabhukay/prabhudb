import json

import mongomock
import pytest

import mongo_agent as m
from agent_loop import run_agent
from demo_data import mongo_documents
from fakes import FakeClient, reply, text, tool_use


@pytest.fixture
def db():
    database = mongomock.MongoClient().ops
    for name, docs in mongo_documents().items():
        database[name].insert_many(docs)
    return database


FAILED_PROD_BACKUPS = json.dumps([
    {"$match": {"status": "failed", "started_at": {"$gte": {"$date": "2026-12-07T00:00:00Z"}}}},
    {"$lookup": {"from": "instances", "localField": "instance_id", "foreignField": "_id", "as": "inst"}},
    {"$unwind": "$inst"},
    {"$match": {"inst.env": "prod"}},
    {"$group": {"_id": "$inst.name", "failures": {"$sum": 1}}},
    {"$sort": {"failures": -1}},
])


def test_answers_failed_backups(db):
    out = m.run_aggregation(db, "backups", FAILED_PROD_BACKUPS)
    assert out["rows"] == [{"_id": "billing-prod", "failures": 2}, {"_id": "orders-prod", "failures": 1}]


@pytest.mark.parametrize("collection,pipeline,why", [
    ("backups", [{"$out": "stolen"}], "stage $out"),
    ("backups", [{"$merge": {"into": "x"}}], "stage $merge"),
    ("backups", [{"$match": {"$where": "sleep(10000)"}}], "operator $where"),
    ("backups", [{"$addFields": {"x": {"$function": {"body": "f", "args": [], "lang": "js"}}}}], "operator $function"),
    ("instances", [{"$project": {"owner.email": 1}}], "not available"),
    ("instances", [{"$project": {"contact": "$owner.email"}}], "not available"),
    ("instances", [{"$project": {"doc": "$$ROOT"}}], "not allowed"),
    ("instances", [{"$project": {"kv": {"$objectToArray": "$$CURRENT"}}}], "operator $objectToArray"),
    ("backups", [{"$lookup": {"from": "system.users", "localField": "a", "foreignField": "b", "as": "u"}}], "not allowed"),
    ("backups", [{"$lookup": {"from": "instances", "pipeline": [], "as": "i"}}], "sub-pipeline"),
    ("users", [{"$match": {}}], "not allowed"),
    ("backups", [{"$collStats": {}}], "stage $collStats"),
])
def test_guard_rejects(db, collection, pipeline, why):
    with pytest.raises(m.Rejected, match=why.replace("$", r"\$")):
        m.run_aggregation(db, collection, json.dumps(pipeline))


def test_hidden_fields_never_come_back(db):
    out = m.run_aggregation(db, "instances", "[]")
    assert out["rows"] and all("owner" not in r for r in out["rows"])
    joined = m.run_aggregation(db, "backups", json.dumps([
        {"$lookup": {"from": "instances", "localField": "instance_id", "foreignField": "_id", "as": "inst"}}]))
    assert all("owner" not in i for r in joined["rows"] for i in r["inst"])


def test_rows_are_capped(db, monkeypatch):
    monkeypatch.setattr(m, "MAX_ROWS", 3)
    out = m.run_aggregation(db, "backups", "[]")
    assert len(out["rows"]) == 3 and out["truncated"]


def test_describe_leaves_out_hidden_fields(db):
    fields = m.describe_collection(db, "instances")["fields"]
    assert "name" in fields and not any(f.startswith("owner") for f in fields)


def test_agent_loop_over_mongo(db):
    client = FakeClient([
        reply(tool_use("t1", "aggregate", collection="instances", purpose="x",
                       pipeline_json='[{"$project": {"pager": "$owner.pager"}}]'), stop="tool_use"),
        reply(tool_use("t2", "aggregate", collection="backups", purpose="failed prod backups",
                       pipeline_json=FAILED_PROD_BACKUPS), stop="tool_use"),
        reply(text("billing-prod had 2 failed backups and orders-prod had 1.")),
    ])
    result = run_agent("failed prod backups this week?", m.make_tools(db), m.SYSTEM, client=client)
    assert [c["ok"] for c in result.tool_calls] == [False, True]
    assert "billing-prod" in result.answer
