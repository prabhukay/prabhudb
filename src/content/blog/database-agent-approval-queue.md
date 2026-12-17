---
title: 'Human approval for database changes: an approval queue for AI agent actions in Python'
description: 'Part 5 of Python for database AI agents. Let an agent propose a database change without ever running it: typed actions, evidence gathered from the data, approvals bound to the exact rows, two people for risky changes, and an executor that runs each change once and checks the data first.'
pubDate: 2026-12-16
tags: ['python', 'ai-agents', 'sql-tuning', 'python-db-agents']
---

The first four parts of this series built agents that can only read. That was deliberate, and for a lot of database work it is enough: finding the failed backups, explaining a slow query, pulling the runbook for an incident. Sooner or later, though, someone asks the obvious next question. *The agent found the problem. Why can't it fix it?*

My answer is that it can propose the fix, and a person decides. This part builds that: an agent that investigates with the read-only tools from [Part 1](/blog/python-sql-agent-tool-calling/), and when it wants to change something, files a change request with the evidence attached. Nothing runs until the right people approve it, and when it runs, it runs once, against data that still looks the way it did when they approved.

The code is in [`examples/python-db-agents`](https://github.com/prabhukay/prabhudb/tree/main/examples/python-db-agents) as `approval_queue.py` and `change_agent.py`, with 16 offline tests.

## Why not just ask "are you sure?"

The usual first attempt is a confirmation prompt: the agent writes some SQL, the script prints it and asks `Run this? [y/N]`. It feels safe. It has four problems that show up quickly in real use.

- **The person approves text, not a change.** A `DELETE ... WHERE started_at < '2026-12-07'` reads the same whether it matches one row or forty thousand. Nobody can judge a predicate without knowing what it matches right now.
- **The approval and the execution are seconds apart only in a demo.** In practice the person who can approve a production change is in a meeting. By the time they say yes, the data has moved on.
- **The model wrote the SQL.** Everything Part 1 did to keep model-written SQL in a box is undone if the approved statement is model-written too.
- **Nobody else knows.** A yes typed into one terminal leaves no record that a reviewer or an auditor can find later.

So the design below changes the unit of approval. People do not approve SQL from the model. They approve a typed action, with parameters, whose effect the code has worked out from the data and pinned down.

## Typed actions, not free SQL

The agent gets a short list of things it may propose. Each one is an `Action`: a name, a parameter schema, a risk level, how many approvals it needs, and two functions that I write, not the model: `plan` and `execute`.

```python
@dataclass
class Plan:
    """What an action would do right now, computed from the data, not from the model."""
    evidence: dict
    preview: str
    pin: dict = field(default_factory=dict)   # the facts execution must find unchanged


@dataclass
class Action:
    name: str
    description: str
    params_schema: dict                       # JSON schema properties for the parameters
    risk: str                                 # 'low' or 'high'
    approvals_needed: int
    plan: Callable[[sqlite3.Connection, dict, datetime], Plan]
    execute: Callable[[sqlite3.Connection, dict, Plan], str]
```

The example has two actions, chosen to show both ends of the risk scale:

- `queue_backup_rerun(instance)`: low risk, one approval. It queues a new backup job for an instance that had a failed backup in the last seven days.
- `prune_backup_records(instance, keep_days)`: high risk, two approvals. It deletes old backup catalog records, but never anything newer than seven days and never the newest successful backup.

The plan function is where the safety lives. It reads the current data, refuses proposals that do not make sense, and returns the evidence a reviewer needs:

```python
def plan_prune_backups(conn: sqlite3.Connection, p: dict, now: datetime) -> Plan:
    if p["keep_days"] < MIN_KEEP_DAYS:
        raise Refused(f"keep_days must be at least {MIN_KEEP_DAYS}")
    inst_id, env = _instance(conn, p["instance"])
    cutoff = (now - timedelta(days=p["keep_days"])).strftime("%Y-%m-%d %H:%M:%S")
    row = conn.execute("SELECT id FROM backups WHERE instance_id = ? AND status = 'success' "
                       "ORDER BY started_at DESC LIMIT 1", (inst_id,)).fetchone()
    newest_ok = row[0] if row else None
    rows = conn.execute(
        "SELECT id, started_at, status FROM backups WHERE instance_id = ? AND started_at < ? "
        "AND id IS NOT ? ORDER BY started_at", (inst_id, cutoff, newest_ok)).fetchall()
    if not rows:
        raise Refused(f"no backup records of {p['instance']} are older than {p['keep_days']} days")
    ids = [r[0] for r in rows]
    return Plan(
        evidence={"instance": p["instance"], "env": env, "cutoff": cutoff, "rows_to_delete": len(rows),
                  "records": [{"id": r[0], "started_at": r[1], "status": r[2]} for r in rows],
                  "newest_successful_backup_kept": newest_ok},
        preview=(f"Delete {len(rows)} backup catalog record(s) of {p['instance']} ({env}) older than "
                 f"{cutoff}. The newest successful backup is kept.\n"
                 f"DELETE FROM backups WHERE id IN ({', '.join(map(str, ids))})"),
        pin={"ids": ids},                      # approve rows, not a predicate
    )
```

Two details matter more than the rest.

First, the policy rules (`keep_days` of at least seven, keep the newest good backup) are in code. They are not in the system prompt, where the model could be argued out of them, and they are not left to the reviewer to notice at the end of a long day.

Second, the `pin`. The plan resolves the predicate into the exact row ids it matches today, and the approval is for those ids. The preview shows the `DELETE ... WHERE id IN (...)` that will run, so the reviewer sees the blast radius as a list, not as a date comparison they have to evaluate in their head.

A real system will have more actions: kill a session, add an index, resize a pool, fail over a replica. Each one gets a plan that measures its effect before anyone is asked. If you cannot write that plan for an action, that is a good sign the agent should not be proposing it.

## The queue

Proposals live in their own database, in two tables: `change_requests` and `decisions`. The agent's read-only connection from Part 1 cannot see them, because they are not on its allow list and live in a different file. The agent reaches the queue only through its tools.

```python
def propose(self, action: str, params: dict, reason: str, requested_by: str) -> dict:
    if action not in ACTIONS:
        raise Refused(f"unknown action {action!r}")
    a = ACTIONS[action]
    if set(params) != set(a.params_schema):
        raise Refused(f"{action} takes exactly {sorted(a.params_schema)}")
    now = self.clock()
    with self._reader() as conn:
        plan = a.plan(conn, params, now)
    h = self._plan_hash(action, params, plan)
    ...
```

A proposal is planned against a read-only connection, stored with status `pending`, given an expiry (24 hours here), and announced through a `notify` callback. In the example `notify` writes a log line. In your environment it posts to the on-call channel or opens a ticket. A duplicate proposal (same action, same parameters, same pinned rows) returns the existing request instead of creating a second one, because agents retry.

The `plan_hash` is a short hash of the action, its parameters and the pin. It is the thread that ties everything together, as the next two sections show.

## The agent's side: propose, never execute

The queue builds one tool per action, `propose_queue_backup_rerun` and `propose_prune_backup_records`, plus `get_change_status`. There is no approve tool and no execute tool, and the test suite checks that the tool list has neither.

```python
def propose(reason: str, _a=a, **params) -> dict:
    try:
        req = self.propose(_a.name, params, reason, requested_by)
    except Refused as e:
        raise ToolError(str(e)) from None
    return {"request_id": req["id"], "status": req["status"],
            "approvals_needed": req["approvals_needed"], "preview": req["preview"],
            "note": "Nothing has changed yet. A person must approve this request; "
                    "tell the user its id."}
```

That `note` earns its place. Without it, models tend to report a proposal as a completed fix ("I've re-run the backup"). Saying plainly in the tool result that nothing has changed, and repeating it in the system prompt, gets you "I filed change request 7 to queue a backup; it needs one approval" instead.

Each proposal also requires a `reason`, and the system prompt asks for the evidence in it: rows, dates, counts. The reviewer then sees why the agent wanted the change next to what the code worked out it would do. When the two do not match, that is worth a second look.

```bash
python change_agent.py "billing-prod backups keep failing. Re-run the backup if that is the fix."
```

The agent runs a couple of read-only queries, sees two failed backups in the last week, calls `propose_queue_backup_rerun` and finishes with the request id. If it tries to fix things directly with an `UPDATE` through `run_query`, Part 1's guard refuses it, which the tests also check.

## The people's side: approve what you read

Approvals happen outside the agent, through a small command-line tool here. In a team this is a button in a chat message or a page in your internal tooling, backed by the same three calls.

```bash
python approval_queue.py list
   1  pending   low  queue_backup_rerun     0/1  Queue one backup job for billing-prod (prod).
python approval_queue.py show 1            # the evidence, the preview and the plan hash
python approval_queue.py approve 1 --as alice --hash 3f2a9c0d1e4b5a67
python approval_queue.py execute 1
```

The rules for a decision are short, and each one closes a gap I have seen in real change processes:

```python
if req["status"] != "pending":
    raise Refused(f"request {rid} is {req['status']}, not pending")
if approver.lower().startswith("agent") or approver == req["requested_by"]:
    raise Refused("the requester (or another agent) cannot decide on a request")
if plan_hash != req["plan_hash"]:
    raise Refused("the plan hash does not match: show the request again and approve what you read")
```

- **The requester cannot approve their own request**, and no agent can approve anything. This sounds obvious until you build a second agent and give it a "review" tool.
- **An approval names the plan it read.** The approver passes the hash shown by `show`. If anything in the plan changed in between, the hash does not match and the approval is refused. It is the difference between "I approve request 1" and "I approve the deletion of rows 7 and 9".
- **High-risk actions need two different people.** The `decisions` table has `(request_id, approver)` as its primary key, so one person cannot approve twice.
- **Requests expire.** A pending or approved request that is older than its expiry becomes `expired`. An approval from yesterday afternoon should not authorise a change tonight.
- **A rejection is final** for that request, with a note saying why. The agent can see the status, and the note is there for the person who asked.

The identity in `--as` is just a string in this example. In production it comes from your single sign-on, not from a command-line flag, and the approval page should show the evidence, not only the preview.

## Execute once, and check the data first

The executor is the only code with a writable connection, and it never runs model-written SQL. It does three things in order.

```python
def execute(self, rid: int) -> dict:
    self.expire_stale()
    # Claim the request atomically, so two executors can never both run it.
    claimed = self.q.execute("UPDATE change_requests SET status = 'executing' "
                             "WHERE id = ? AND status = 'approved'", (rid,)).rowcount
    if claimed != 1:
        raise Refused(f"request {rid} is not approved (status {self.get(rid)['status']})")
    req = self.get(rid)
    a = ACTIONS[req["action"]]
    status, result = "failed", ""
    writer = sqlite3.connect(self.fleet_path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")                # lock, then re-check, then write
        try:
            plan = a.plan(writer, req["params"], self.clock())
            if self._plan_hash(req["action"], req["params"], plan) != req["plan_hash"]:
                raise Refused("the data changed since approval; propose the change again")
            result = a.execute(writer, req["params"], plan)
            writer.execute("COMMIT")
            status = "executed"
        except Exception as e:
            writer.execute("ROLLBACK")
            result = f"{type(e).__name__}: {e}"
    finally:
        writer.close()
    ...
```

1. **Claim the request with a compare-and-set.** `UPDATE ... SET status = 'executing' WHERE status = 'approved'` succeeds for exactly one caller. Two workers, a retry after a timeout or a double click all end with one execution.
2. **Lock, then plan again.** Inside the write transaction the executor runs the same `plan` function and compares the new hash with the approved one. If a newer backup record appeared, or a row was already deleted, the pin differs and the change is refused with "the data changed since approval". The person who approved it was right about the data they saw. They were never asked about the data as it is now.
3. **Write, and check the effect.** `run_prune_backups` deletes by the pinned ids and fails if the row count is not exactly what was planned, which rolls the transaction back.

Every outcome, executed or failed, is written back to the request with its result and announced through `notify`, so the person who asked finds out either way.

## Taking it to a real database

The example uses SQLite to stay runnable anywhere. On PostgreSQL, Oracle or SQL Server the shape is the same, and a few things get better:

- **Separate credentials for each side.** The agent's tools use the read-only role from Part 1. The executor uses a role that can do exactly the actions you defined, ideally through stored procedures it can execute but not write SQL around. The approval service holds no database credentials at all.
- **`SELECT ... FOR UPDATE`** in the executor's re-plan locks the pinned rows, which is tighter than SQLite's whole-database lock.
- **Keep the queue in a real table with an audit trail,** or in the change management system you already have. If your organisation already requires a change ticket for production, let the agent create the ticket and let the existing approval flow do the rest. Do not build a second process next to it.
- **Time-box execution windows.** Some actions should only execute inside a maintenance window. That is one more check in `execute`, and it belongs there, not in the prompt.

## Testing it

The tests run without a model or a server. They cover the rules in the order they matter: a proposal changes nothing; bad proposals are refused; an approved change runs exactly once; requesters and agents cannot approve; an approval with the wrong hash is refused; high-risk changes need two different people; the newest successful backup is never pruned; a change whose data moved after approval fails without touching anything; rejected and expired requests cannot run. The last test drives the whole agent with a scripted model: it reads, tries an `UPDATE` that the guard refuses, proposes a rerun, and the queue ends up with one pending request and the fleet with no changes.

## Summary

- Let agents propose changes as typed actions with parameters. Never ask people to approve model-written SQL.
- Plan every proposal from the current data in your own code: refuse what breaks policy, gather the evidence and pin the exact rows.
- Bind each approval to the plan its approver read, require different people for risky actions, and expire stale requests.
- Execute in a separate process with its own credentials: claim the request atomically, lock, plan again, refuse if anything changed, and check the effect.

An agent with a queue like this is useful and still boring in the right way. [Part 6](/blog/testing-database-agents-golden-questions/) is about keeping it that way as you change the prompt, the tools and the model: testing database agents with a scripted model, golden questions and pytest.
