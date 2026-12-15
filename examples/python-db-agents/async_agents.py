"""Part 8: many database agents at once, with async Python.

The agent loop from Part 1, made async, plus the four things that matter once agents share a
database: a cap on concurrent model calls, a small pool of read-only connections, timeouts on
every tool call and every agent, and a spending budget per agent and for the whole run.

    python async_agents.py                       # the demo questions, 4 agents at a time
    python async_agents.py questions.txt         # one question per line
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Callable

import anthropic

from agent_loop import MODEL, Tool, ToolError, wrap_untrusted
from evals import PRICE_PER_MTOK
from sql_agent import SYSTEM, make_tools
from sql_guard import ReadOnlyDB

log = logging.getLogger("db_agents")


# ---------- money ----------

class BudgetExceeded(Exception):
    pass


def usage_cost(usage: Any) -> float:
    """Dollars for one response, from the token counts the API reports."""
    if usage is None:
        return 0.0
    get = (lambda k: usage.get(k) or 0) if isinstance(usage, dict) else (lambda k: getattr(usage, k, 0) or 0)
    return (get("input_tokens") * PRICE_PER_MTOK["input"]
            + get("output_tokens") * PRICE_PER_MTOK["output"]
            + get("cache_read_input_tokens") * PRICE_PER_MTOK["cache_read"]
            + get("cache_creation_input_tokens") * PRICE_PER_MTOK["cache_write"]) / 1e6


@dataclass
class Budget:
    """A spending limit in USD. A per-agent budget can point at a shared parent for the whole run."""
    limit_usd: float
    parent: Budget | None = None
    spent_usd: float = 0.0

    def check(self) -> None:
        """Call before each model request. The request after the limit is never sent."""
        if self.spent_usd >= self.limit_usd:
            raise BudgetExceeded(f"budget of ${self.limit_usd:.2f} used up (${self.spent_usd:.4f} spent)")
        if self.parent:
            self.parent.check()

    def charge(self, usd: float) -> None:
        self.spent_usd += usd
        if self.parent:
            self.parent.charge(usd)


# ---------- the database side ----------

@dataclass
class Lease:
    db: ReadOnlyDB
    tools: dict[str, Tool]


class ReadOnlyPool:
    """A fixed number of read-only connections, each with its own copy of the Part 1 tools.

    However many agents run, the database never sees more than `size` queries at once.
    An agent that cannot get a connection in time gets a clear error, not an endless wait.
    """

    def __init__(self, path: str, size: int = 4, acquire_timeout: float = 5.0,
                 make_tools: Callable[[ReadOnlyDB], list[Tool]] = make_tools):
        self.size, self.acquire_timeout = size, acquire_timeout
        self._free: asyncio.Queue[Lease] = asyncio.Queue()
        leases = []
        for _ in range(size):
            db = ReadOnlyDB(path)
            leases.append(Lease(db, {t.name: t for t in make_tools(db)}))
            self._free.put_nowait(leases[-1])
        self.specs = [t.spec() for t in leases[0].tools.values()]   # the same on every lease

    @property
    def available(self) -> int:
        return self._free.qsize()

    async def acquire(self) -> Lease:
        try:
            return await asyncio.wait_for(self._free.get(), self.acquire_timeout)
        except asyncio.TimeoutError:
            raise ToolError("the database is busy; try again in a moment, or answer with what you have") from None

    def release(self, lease: Lease) -> None:
        self._free.put_nowait(lease)

    async def call(self, name: str, args: dict, timeout: float) -> Any:
        """Run one tool on a pooled connection, in a worker thread, with a timeout."""
        lease = await self.acquire()
        if name not in lease.tools:
            self.release(lease)
            raise ToolError(f"Unknown tool {name!r}.")
        task = asyncio.ensure_future(asyncio.to_thread(lease.tools[name].handler, **args))
        # The connection goes back to the pool only when the thread has really finished.
        # Releasing it on timeout would hand a busy connection to the next agent.
        task.add_done_callback(lambda _t: self.release(lease))
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout)
        except asyncio.TimeoutError:
            lease.db.conn.interrupt()                      # stops the running SQLite statement
            raise ToolError(f"{name} took longer than {timeout:g}s and was stopped; narrow it down") from None
        finally:
            if not task.done():                            # timed out, or the agent was cancelled
                lease.db.conn.interrupt()


# ---------- one agent ----------

@dataclass
class Outcome:
    question: str
    status: str                       # ok | budget | timeout | error, or the stop reason (refusal, max_tokens)
    answer: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    cost_usd: float = 0.0
    seconds: float = 0.0
    error: str = ""


@dataclass
class Limits:
    model_concurrency: int = 4        # model requests in flight across all agents
    tool_timeout_s: float = 3.0       # one tool call, including waiting for a connection
    agent_timeout_s: float = 120.0    # one agent, start to finish
    max_tool_calls: int = 8
    agent_budget_usd: float = 0.50
    run_budget_usd: float = 5.00
    max_tokens: int = 4000            # caps how far one response can overshoot a budget


async def run_agent_async(question: str, pool: ReadOnlyPool, system: str, client: Any,
                          gate: asyncio.Semaphore, budget: Budget, limits: Limits,
                          calls: list[dict]) -> tuple[str, str]:
    """The Part 1 loop, async. Returns (answer, stop_reason). Appends to `calls` as it goes."""
    messages: list[dict] = [{"role": "user", "content": question}]
    while True:
        async with gate:                                   # at most N model requests at once
            # Check inside the gate: an agent may have waited here while others spent the budget.
            budget.check()
            response = await client.beta.messages.create(
                model=MODEL,
                max_tokens=limits.max_tokens,
                system=system,
                tools=pool.specs,
                messages=messages,
                output_config={"effort": "medium"},
                cache_control={"type": "ephemeral"},       # system + tools are the same for every agent
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        budget.charge(usage_cost(getattr(response, "usage", None)))

        if response.stop_reason != "tool_use":
            text = "".join(b.text for b in response.content if b.type == "text").strip()
            if response.stop_reason == "refusal":
                text = text or "The model declined this request."
            elif response.stop_reason == "max_tokens":
                text = (text + "\n\n[answer cut off at max_tokens]").strip()
            return text, response.stop_reason

        messages.append({"role": "assistant", "content": response.content})
        uses = [b for b in response.content if b.type == "tool_use"]

        async def run_one(block) -> dict:
            entry = {"tool": block.name, "input": block.input}
            if len(calls) >= limits.max_tool_calls:
                content, is_error = (f"Tool budget of {limits.max_tool_calls} calls is used up. "
                                     "Answer now with what you have, and say what is missing."), True
            else:
                calls.append(entry)
                try:
                    output = await pool.call(block.name, block.input, limits.tool_timeout_s)
                    content, is_error = wrap_untrusted(output), False
                except ToolError as e:
                    content, is_error = f"Refused: {e}", True
            entry.update(ok=not is_error, result=content[:500])
            log.info("tool=%s ok=%s input=%s", block.name, not is_error, json.dumps(block.input))
            return {"type": "tool_result", "tool_use_id": block.id, "content": content, "is_error": is_error}

        # Tool calls from one turn run side by side; the pool still caps the database.
        results = await asyncio.gather(*(run_one(b) for b in uses))
        messages.append({"role": "user", "content": list(results)})


async def run_one_agent(question: str, pool: ReadOnlyPool, client: Any, gate: asyncio.Semaphore,
                        run_budget: Budget, limits: Limits, system: str = SYSTEM) -> Outcome:
    """One agent, with every failure turned into an Outcome so it cannot take the others down."""
    budget = Budget(limits.agent_budget_usd, parent=run_budget)
    calls: list[dict] = []
    started = time.monotonic()
    out = Outcome(question, "ok", tool_calls=calls)
    try:
        out.answer, stop = await asyncio.wait_for(
            run_agent_async(question, pool, system, client, gate, budget, limits, calls),
            limits.agent_timeout_s)
        if stop not in ("end_turn", "stop_sequence"):
            out.status = stop
    except BudgetExceeded as e:
        out.status, out.error = "budget", str(e)
    except asyncio.TimeoutError:
        out.status, out.error = "timeout", f"no answer within {limits.agent_timeout_s:g}s"
    except anthropic.RateLimitError as e:                 # the SDK already retried with backoff
        out.status, out.error = "error", f"rate limited after retries: {e}"
    except anthropic.APIError as e:
        out.status, out.error = "error", f"{type(e).__name__}: {e}"
    except Exception as e:                                 # a bug in one agent stays in that agent
        log.exception("agent failed: %s", question)
        out.status, out.error = "error", f"{type(e).__name__}: {e}"
    out.cost_usd = budget.spent_usd
    out.seconds = round(time.monotonic() - started, 2)
    return out


# ---------- many agents ----------

async def run_many(questions: list[str], db_path: str, client: Any | None = None,
                   limits: Limits | None = None, pool_size: int = 4,
                   make_tools_fn: Callable[[ReadOnlyDB], list[Tool]] = make_tools,
                   system: str = SYSTEM) -> list[Outcome]:
    limits = limits or Limits()
    # The SDK retries rate limits, overloads and connection errors with backoff. Don't add your own loop.
    client = client or anthropic.AsyncAnthropic(max_retries=4, timeout=120.0)
    gate = asyncio.Semaphore(limits.model_concurrency)
    pool = ReadOnlyPool(db_path, pool_size, acquire_timeout=limits.tool_timeout_s, make_tools=make_tools_fn)
    run_budget = Budget(limits.run_budget_usd)
    return list(await asyncio.gather(
        *(run_one_agent(q, pool, client, gate, run_budget, limits, system) for q in questions)))


async def open_pg_pool(dsn: str, size: int = 4, acquire_timeout: float = 3.0):
    """The same pattern on PostgreSQL: psycopg's async pool, every connection read-only with a time limit.

        pool = await open_pg_pool("host=db dbname=ops user=agent_reader")
        async with pool.connection() as conn:          # raises PoolTimeout when all are busy
            rows = await (await conn.execute("SELECT ...")).fetchall()
    """
    from psycopg_pool import AsyncConnectionPool
    pool = AsyncConnectionPool(
        dsn, min_size=1, max_size=size, timeout=acquire_timeout, open=False,
        kwargs={"options": "-c default_transaction_read_only=on -c statement_timeout=2000",
                "application_name": "db-agents"})
    await pool.open(wait=True)
    return pool


DEMO_QUESTIONS = [
    "Which production instances had a failed backup in the last 7 days?",
    "What is the largest successful backup, and on which instance?",
    "How many instances run each engine?",
    "Which instances have open incidents?",
    "Which instance had the most failed backups this month?",
    "When did orders-prod last have a successful backup?",
]


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    from demo_data import build_sqlite
    questions = (open(sys.argv[1]).read().splitlines() if len(sys.argv) > 1 else DEMO_QUESTIONS)
    questions = [q.strip() for q in questions if q.strip()]
    path = os.environ.get("OPS_DB", "ops_demo.db")
    if not os.path.exists(path):
        build_sqlite(path)
    limits = Limits(model_concurrency=int(os.environ.get("AGENT_CONCURRENCY", "4")))
    outcomes = asyncio.run(run_many(questions, path, limits=limits))
    for o in outcomes:
        print(f"[{o.status:7}] {o.seconds:6.1f}s  ${o.cost_usd:.4f}  {len(o.tool_calls)} calls  {o.question}")
        print(f"          {o.answer or o.error}\n")
    print(f"total ${sum(o.cost_usd for o in outcomes):.4f}")


if __name__ == "__main__":
    main()
