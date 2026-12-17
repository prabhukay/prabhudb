---
title: 'Database agents at scale in Python: asyncio, connection pools, timeouts and cost budgets'
description: 'Part 8 of Python for database AI agents. Run many agents at once against one database without overloading it or your bill: an async agent loop, a cap on model calls, a small pool of read-only connections, timeouts that really stop work, and a spending budget per agent and per run.'
pubDate: 2026-12-16
tags: ['python', 'ai-agents', 'sql-tuning', 'python-db-agents']
---

Every agent in this series so far has run one at a time: one question, one connection, one loop. That is the right way to build and test an agent. It is not how they get used. Once the SQL agent from [Part 1](/blog/python-sql-agent-tool-calling/) is useful, someone wants it to check every instance in the fleet each morning, or a chat tool puts it in front of the whole on-call rotation, and suddenly fifty copies of it share one database and one API account.

Nothing about the agent's reasoning changes at that point. What changes is everything around it. This part makes the loop async and adds four limits: how many model requests are in flight, how many queries the database sees, how long any one step may take, and how much money a single agent and the whole run may spend.

The code is in [`examples/python-db-agents`](https://github.com/prabhukay/prabhudb/tree/main/examples/python-db-agents) as `async_agents.py` and `tests/test_part8_async_agents.py`.

## Run it

```bash
python async_agents.py                    # six demo questions, four agents at a time
python async_agents.py questions.txt      # one question per line
AGENT_CONCURRENCY=8 python async_agents.py questions.txt
```

It uses the same SQLite demo database, the same tools and the same system prompt as Part 1, so you can compare its answers with the ones you already know. It needs your Claude API credentials. The tests do not: they run offline with a scripted model.

## The four limits

All of them live in one place:

```python
@dataclass
class Limits:
    model_concurrency: int = 4        # model requests in flight across all agents
    tool_timeout_s: float = 3.0       # one tool call, including waiting for a connection
    agent_timeout_s: float = 120.0    # one agent, start to finish
    max_tool_calls: int = 8
    agent_budget_usd: float = 0.50
    run_budget_usd: float = 5.00
    max_tokens: int = 4000            # caps how far one response can overshoot a budget
```

Each one protects something different. The model concurrency protects your rate limits. The connection pool, below, protects the database. The timeouts protect everyone else from one stuck agent. The budgets protect the bill. Defaults are a starting point; pick yours from what your database and your account can take, not from how many questions you have.

## The loop, made async

The async loop is the Part 1 loop with `await` in front of the model call and the tool calls. Two lines are new:

```python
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
```

`gate` is an `asyncio.Semaphore` shared by every agent. With fifty agents and a limit of four, forty-six of them wait their turn here instead of all hitting the API at once and collecting rate-limit errors.

Where the budget check sits matters, and the first version of this code had it wrong. I checked the budget *before* waiting at the gate. The tests below start ten agents with a shared budget and a gate of two, and the first run spent $0.84 against a $0.30 limit: eight agents had passed the check, then queued at the gate while the first two spent the money, then went ahead anyway. Checking after the gate, just before the request is sent, means the most a run can overshoot is one response per request in flight.

The tool calls from one model turn run side by side with `asyncio.gather`. That is safe because the pool, not the loop, decides how many reach the database.

## A pool of read-only connections

Each agent in Part 1 opened its own connection. Fifty agents would mean fifty connections, which a real database will either refuse or regret. The pool holds a fixed number of the same read-only connections from Part 1, each with its own copy of the Part 1 tools:

```python
class ReadOnlyPool:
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

    async def acquire(self) -> Lease:
        try:
            return await asyncio.wait_for(self._free.get(), self.acquire_timeout)
        except asyncio.TimeoutError:
            raise ToolError("the database is busy; try again in a moment, or answer with what you have") from None
```

Two choices here are deliberate:

- **The guards come along unchanged.** Every connection in the pool is a `ReadOnlyDB`, with its authorizer, hidden column and time limit. Scaling up did not mean writing a second, looser path to the data.
- **A busy pool is an answer, not a hang.** When every connection is in use for longer than the timeout, the agent gets a tool error it can read, the same way it gets "query refused". In the tests, the agent gets that error back as a tool result and its loop goes on to an answer. An agent waiting forever for a connection holds a model slot and a budget while doing nothing.

## Timeouts that really stop the work

SQLite calls block, so the pool runs each tool in a worker thread with `asyncio.to_thread`. The obvious timeout is `asyncio.wait_for(asyncio.to_thread(...), 3)`. It has two problems. A timeout cancels the *await*, not the thread: the query keeps running. And if you put the connection back in the pool at that moment, the next agent gets a connection that is still busy with someone else's query.

```python
async def call(self, name: str, args: dict, timeout: float) -> Any:
    lease = await self.acquire()
    ...
    task = asyncio.ensure_future(asyncio.to_thread(lease.tools[name].handler, **args))
    # The connection goes back to the pool only when the thread has really finished.
    task.add_done_callback(lambda _t: self.release(lease))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout)
    except asyncio.TimeoutError:
        lease.db.conn.interrupt()                      # stops the running SQLite statement
        raise ToolError(f"{name} took longer than {timeout:g}s and was stopped; narrow it down") from None
    finally:
        if not task.done():                            # timed out, or the agent was cancelled
            lease.db.conn.interrupt()
```

- `asyncio.shield` keeps the thread's task alive when the wait times out, so the release callback still runs when the thread ends.
- `conn.interrupt()` is SQLite's way to stop a statement from another thread. The PostgreSQL equivalent is the server-side `statement_timeout` shown below, which the database enforces whatever the client does.
- The `finally` covers the other way a call ends early: the whole agent hits its own deadline and is cancelled.

One test runs a query that would never finish on its own (a recursive CTE with no end), with a 0.2 second tool timeout. It checks that the call fails in well under a second, that the connection comes back to the pool, and that the same connection answers the next query correctly.

Above all of this, each agent runs inside `asyncio.wait_for(..., agent_timeout_s)`. A question that leads the model in circles ends as a timeout for that one question.

## Budgets in dollars, not tokens

Token limits are the wrong unit for a budget: input, output and cached tokens cost different amounts, and the people who approve the spend think in money. The API reports the token counts on every response, so the cost of each turn is a small calculation from the published prices:

```python
def usage_cost(usage: Any) -> float:
    """Dollars for one response, from the token counts the API reports."""
    ...
    return (get("input_tokens") * PRICE_PER_MTOK["input"]
            + get("output_tokens") * PRICE_PER_MTOK["output"]
            + get("cache_read_input_tokens") * PRICE_PER_MTOK["cache_read"]
            + get("cache_creation_input_tokens") * PRICE_PER_MTOK["cache_write"]) / 1e6
```

The prices are the ones from [Part 6](/blog/testing-database-agents-golden-questions/), in one dictionary, so a price change is a one-line edit. Each agent gets a `Budget` whose parent is the run's budget:

```python
@dataclass
class Budget:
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
```

A budget can only stop the *next* request, because you learn what a response cost after it arrives. That is why `max_tokens` is in the limits: it caps how expensive any single response can be, and so how far past its limit an agent can go. An agent that runs out of budget ends with status `budget`; the others carry on until the run's budget is gone too.

## Retries: let the SDK do it

The first thing many people add to an async agent is a retry loop with backoff. The Anthropic SDK already has one: it retries rate limits, overloaded responses, server errors and dropped connections, with exponential backoff, two times by default. Writing your own on top multiplies the attempts and hides the real error. Set the count where you create the client and leave it there:

```python
client = client or anthropic.AsyncAnthropic(max_retries=4, timeout=120.0)
```

What reaches your code after that is a real failure, and it should end that agent, not the run.

## One agent's failure stays with that agent

`run_one_agent` turns every way an agent can end into an `Outcome` with a status: `ok`, `budget`, `timeout`, `error`, or the model's own stop reason such as `refusal`. Rate-limit errors after the SDK's retries, other API errors and plain bugs are all caught there:

```python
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
```

`run_many` gathers the outcomes in the order of the questions. A morning check over two hundred instances that hits one network error gives you 199 answers and one clear failure to retry, not a stack trace and nothing.

## Prompt caching for the shared part

Every agent sends the same system prompt and the same tool definitions, and only the question differs. The `cache_control` setting asks the API to cache that shared start of the request, so repeated requests read it from the cache at a fraction of the input price.

Two cautions. Caching has a minimum length, and the short Part 1 prompt and three tools may be below it, in which case nothing is cached and nothing fails. And anything that changes in the prefix, such as a timestamp in the system prompt or tools listed in a different order, quietly turns caching off. Check `cache_read_input_tokens` in the usage of the second and later requests; if it stays at zero, the cache is not being used.

## The same pattern on PostgreSQL

On a real database the pool is a library, not forty lines. With psycopg it is `psycopg_pool.AsyncConnectionPool`, and the database itself enforces the read-only and time limits on every connection it hands out:

```python
async def open_pg_pool(dsn: str, size: int = 4, acquire_timeout: float = 3.0):
    from psycopg_pool import AsyncConnectionPool
    pool = AsyncConnectionPool(
        dsn, min_size=1, max_size=size, timeout=acquire_timeout, open=False,
        kwargs={"options": "-c default_transaction_read_only=on -c statement_timeout=2000",
                "application_name": "db-agents"})
    await pool.open(wait=True)
    return pool
```

`pool.connection()` raises `PoolTimeout` when every connection is busy past the timeout, which you turn into the same "database is busy" tool error. The test for it runs against a real PostgreSQL when `PGVECTOR_TEST_DSN` is set, and checks that a write fails with `ReadOnlySqlTransaction`, that `pg_sleep(5)` is cancelled at two seconds, and that a third connection request on a pool of two times out.

As in Part 7, the settings in `options` are a second layer that gives clear errors; the boundary is a role that has only `SELECT` on what the agents may read. Give that role a connection limit as well (`ALTER ROLE agent_reader CONNECTION LIMIT 10`), so even a bug that creates pools in a loop cannot take every connection the database has. `application_name` lets whoever is on call see the agents' sessions in `pg_stat_activity` and tell them apart from the application's.

## Testing all of this without a model

The tests use a fake async client that plays a script for each question, with a delay and token counts on every turn, and records how many requests were in flight at once. The same idea as the scripted model in Part 6, made async. They check that:

- twelve agents with a model limit of three never have more than three requests in flight, and every one answers, in order;
- sixteen tool calls through a pool of three never put more than three on the database at once;
- a busy pool comes back to the model as a readable error, and the agent still answers;
- a timed-out tool call keeps its connection out of the pool until its thread finishes, and a runaway query is interrupted and the connection reused;
- an agent over its budget never sends its next request;
- a run budget shared by ten agents stops the run within one response per request in flight (the test that found the bug above);
- one agent's connection error and another's timeout leave the rest untouched;
- the per-agent tool call limit from Part 1 still applies.

They run in about five seconds, and run five times in a row they gave the same result each time. Timing-based tests can be flaky; these use delays long enough to separate the cases and assert on counts, not on exact timings.

## Summary

- Make the loop async, and put a semaphore around model requests so many agents share your rate limit instead of fighting over it.
- Share a small pool of the same read-only connections. When it is busy, tell the model so; don't make it wait forever.
- A timeout must stop the work and keep the connection out of the pool until it has stopped. `asyncio.wait_for` alone does neither.
- Budget in dollars from the usage the API reports, per agent and per run, check it right before each request, and cap `max_tokens` so one response cannot blow through it.
- Let the SDK retry. Turn whatever is left into a per-agent outcome, so one failure never costs you the whole run.
- On PostgreSQL, let the database enforce read-only, statement timeouts and a connection limit for the agents' role.

That completes the series. The agents read through guards enforced by the database, search runbooks in [MongoDB](/blog/mongodb-vector-search-runbook-agent/) or [PostgreSQL](/blog/pgvector-runbook-agent-postgresql/), share one [MCP server](/blog/python-mcp-server-database/), send every change through a [person's approval](/blog/database-agent-approval-queue/), are [tested](/blog/testing-database-agents-golden-questions/) before each change, and now run many at a time within limits you set. All of the code, with its tests, is in [`examples/python-db-agents`](https://github.com/prabhukay/prabhudb/tree/main/examples/python-db-agents).
