"""Part 8 tests: concurrency, pools, timeouts, budgets and failure isolation, all offline.

A fake async client plays each agent's model turns, keyed by the question, with a delay and
token usage per turn. The PostgreSQL pool test runs only when PGVECTOR_TEST_DSN is set.
"""
import asyncio
import os
import threading
import time
from types import SimpleNamespace as NS

import anthropic
import pytest

import async_agents as aa
from agent_loop import Tool
from demo_data import build_sqlite
from fakes import reply, text, tool_use
from sql_agent import make_tools

DSN = os.environ.get("PGVECTOR_TEST_DSN")


def _request(method, url):
    """A request object for building SDK errors, whichever HTTP library the SDK version uses."""
    try:
        import httpx2 as http
    except ImportError:
        import httpx as http
    return http.Request(method, url)


def turn(*blocks, stop="end_turn", delay=0.02, inp=1000, out=200):
    r = reply(*blocks, stop=stop)
    r.usage = NS(input_tokens=inp, output_tokens=out, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    r.delay = delay
    return r


class FakeAsyncClient:
    """Scripted async stand-in for anthropic.AsyncAnthropic, one script per question."""

    def __init__(self, scripts: dict):
        self.scripts = {q: list(s) for q, s in scripts.items()}
        self.in_flight = self.max_in_flight = 0
        self.requests = []
        self.beta = NS(messages=NS(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        step = self.scripts[kwargs["messages"][0]["content"]].pop(0)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if isinstance(step, Exception):
                raise step
            await asyncio.sleep(step.delay)
            return step
        finally:
            self.in_flight -= 1


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "ops.db")
    build_sqlite(path)
    return path


def query_then_answer(i, sql="SELECT count(*) FROM instances", delay=0.02):
    return [turn(tool_use(f"t{i}", "run_query", sql=sql, purpose="count"), stop="tool_use", delay=delay),
            turn(text(f"answer {i}"), delay=delay)]


def run(coro):
    return asyncio.run(coro)


def test_model_concurrency_is_capped_and_every_agent_answers(db_path):
    qs = [f"question {i}" for i in range(12)]
    client = FakeAsyncClient({q: query_then_answer(i, delay=0.05) for i, q in enumerate(qs)})
    outs = run(aa.run_many(qs, db_path, client, aa.Limits(model_concurrency=3)))
    assert [o.status for o in outs] == ["ok"] * 12
    assert [o.answer for o in outs] == [f"answer {i}" for i in range(12)]      # results stay in order
    assert client.max_in_flight == 3
    assert all(o.tool_calls[0]["ok"] for o in outs)


def test_requests_keep_the_part1_settings_and_cache_the_shared_prefix(db_path):
    client = FakeAsyncClient({"q": query_then_answer(0)})
    run(aa.run_many(["q"], db_path, client))
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["cache_control"] == {"type": "ephemeral"}
    assert req["fallbacks"] == "default"
    assert {t["name"] for t in req["tools"]} == {"list_tables", "describe_table", "run_query"}


def slow_tools(seconds, tracker):
    """Part 1 tools plus one that holds its connection for a while and counts concurrent use."""
    def factory(db):
        def slow_lookup(n: int) -> dict:
            with tracker["lock"]:
                tracker["now"] += 1
                tracker["max"] = max(tracker["max"], tracker["now"])
            time.sleep(seconds)
            with tracker["lock"]:
                tracker["now"] -= 1
            return {"n": n}
        return make_tools(db) + [Tool("slow_lookup", "test", {"type": "object", "properties": {
            "n": {"type": "integer"}}, "required": ["n"], "additionalProperties": False}, slow_lookup)]
    return factory


def new_tracker():
    return {"lock": threading.Lock(), "now": 0, "max": 0}


def test_database_sees_at_most_pool_size_queries(db_path):
    tracker = new_tracker()
    qs = [f"q{i}" for i in range(8)]
    scripts = {q: [turn(tool_use("a", "slow_lookup", n=1), tool_use("b", "slow_lookup", n=2), stop="tool_use"),
                   turn(text("done"))] for q in qs}
    outs = run(aa.run_many(qs, db_path, FakeAsyncClient(scripts), aa.Limits(model_concurrency=8),
                           pool_size=3, make_tools_fn=slow_tools(0.05, tracker)))
    assert all(o.status == "ok" for o in outs)
    assert tracker["max"] == 3                       # 16 tool calls, never more than 3 at once


def test_busy_pool_returns_a_clear_error_to_the_model(db_path):
    tracker = new_tracker()
    scripts = {q: [turn(tool_use("a", "slow_lookup", n=1), stop="tool_use"), turn(text("done"))]
               for q in ("first", "second")}
    limits = aa.Limits(model_concurrency=2, tool_timeout_s=0.2)
    outs = run(aa.run_many(["first", "second"], db_path, FakeAsyncClient(scripts), limits,
                           pool_size=1, make_tools_fn=slow_tools(0.6, tracker)))
    results = sorted(o.tool_calls[0]["result"] for o in outs)
    assert any("database is busy" in r for r in results)
    assert all(o.status == "ok" for o in outs)       # the agent still answers, with what it has


def test_tool_timeout_keeps_the_connection_until_the_thread_finishes(db_path):
    async def scenario():
        tracker = new_tracker()
        pool = aa.ReadOnlyPool(db_path, size=2, make_tools=slow_tools(0.4, tracker))
        with pytest.raises(aa.ToolError, match="took longer than"):
            await pool.call("slow_lookup", {"n": 1}, timeout=0.05)
        assert pool.available == 1                   # still busy: not handed to another agent
        await asyncio.sleep(0.5)
        assert pool.available == 2                   # back once the thread is done
    run(scenario())


def test_tool_timeout_interrupts_a_runaway_query(db_path):
    runaway = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"

    async def scenario():
        pool = aa.ReadOnlyPool(db_path, size=1)
        started = time.monotonic()
        with pytest.raises(aa.ToolError, match="took longer than"):
            await pool.call("run_query", {"sql": runaway, "purpose": "test"}, timeout=0.2)
        await asyncio.sleep(0.1)
        assert pool.available == 1                   # SQLite stopped the statement
        assert time.monotonic() - started < 1.0      # well before Part 1's own 2 s limit
        out = await pool.call("run_query", {"sql": "SELECT count(*) FROM instances", "purpose": "t"}, 1.0)
        assert out["rows"] == [[5]]                  # and the connection still works
    run(scenario())


def test_agent_budget_stops_the_next_request(db_path):
    # Each turn costs 100k in + 10k out = $0.60; the agent budget is $0.50.
    expensive = [turn(tool_use(f"t{i}", "list_tables"), stop="tool_use", inp=100_000, out=10_000) for i in range(5)]
    client = FakeAsyncClient({"q": expensive})
    [out] = run(aa.run_many(["q"], db_path, client, aa.Limits(agent_budget_usd=0.50)))
    assert out.status == "budget"
    assert len(client.requests) == 1                 # the second request was never sent
    assert out.cost_usd == pytest.approx(0.60)


def test_run_budget_is_shared_across_agents(db_path):
    qs = [f"q{i}" for i in range(10)]
    # Every turn costs $0.06; each agent wants 3 turns; the whole run may spend $0.30.
    scripts = {q: [turn(tool_use("a", "list_tables"), stop="tool_use", inp=10_000, out=1000),
                   turn(tool_use("b", "list_tables"), stop="tool_use", inp=10_000, out=1000),
                   turn(text("done"), inp=10_000, out=1000)] for q in qs}
    limits = aa.Limits(model_concurrency=2, run_budget_usd=0.30)
    outs = run(aa.run_many(qs, db_path, FakeAsyncClient(scripts), limits))
    total = sum(o.cost_usd for o in outs)
    assert any(o.status == "budget" for o in outs)
    assert total <= 0.30 + 2 * 0.06 + 1e-9           # at most one turn per in-flight request over
    assert {o.status for o in outs} <= {"ok", "budget"}


def test_one_failing_agent_does_not_stop_the_others(db_path):
    boom = anthropic.APIConnectionError(request=_request("POST", "https://api.anthropic.com/v1/messages"))
    scripts = {"good 1": query_then_answer(1), "bad": [boom], "good 2": query_then_answer(2)}
    outs = run(aa.run_many(list(scripts), db_path, FakeAsyncClient(scripts)))
    assert [o.status for o in outs] == ["ok", "error", "ok"]
    assert "APIConnectionError" in outs[1].error


def test_agent_timeout_is_per_agent(db_path):
    scripts = {"slow": [turn(text("late"), delay=1.0)], "fast": [turn(text("on time"))]}
    outs = run(aa.run_many(["slow", "fast"], db_path, FakeAsyncClient(scripts), aa.Limits(agent_timeout_s=0.2)))
    assert [o.status for o in outs] == ["timeout", "ok"]
    assert outs[1].answer == "on time"


def test_tool_call_budget_still_applies(db_path):
    many = [turn(*(tool_use(f"t{i}{j}", "list_tables") for j in range(3)), stop="tool_use") for i in range(4)]
    client = FakeAsyncClient({"q": many + [turn(text("done"))]})
    [out] = run(aa.run_many(["q"], db_path, client, aa.Limits(max_tool_calls=5)))
    assert out.status == "ok" and len(out.tool_calls) == 5


def test_usage_cost_matches_published_prices():
    usage = NS(input_tokens=1_000_000, output_tokens=100_000, cache_read_input_tokens=2_000_000,
               cache_creation_input_tokens=0)
    assert aa.usage_cost(usage) == pytest.approx(4.00 + 2.00 + 0.40)


@pytest.mark.skipif(not DSN, reason="set PGVECTOR_TEST_DSN to run against PostgreSQL")
def test_postgres_pool_is_read_only_time_limited_and_bounded():
    import psycopg
    from psycopg_pool import PoolTimeout

    async def scenario():
        pool = await aa.open_pg_pool(DSN, size=2, acquire_timeout=0.3)
        try:
            async with pool.connection() as conn:
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                    await conn.execute("CREATE TABLE agent_was_here (x int)")
            async with pool.connection() as conn:
                with pytest.raises(psycopg.errors.QueryCanceled):
                    await conn.execute("SELECT pg_sleep(5)")
            async with pool.connection(), pool.connection():
                with pytest.raises(PoolTimeout):
                    async with pool.connection():
                        pass
        finally:
            await pool.close()
    run(scenario())
