---
title: 'Investigating a slow Oracle database: the first 30 minutes'
description: 'Part 2 of Oracle Database performance, from first look to materialized views. A triage runbook for a database that is slow right now: confirm the load, find blockers, rank active SQL, and read an execution plan with actual row counts to find where the optimizer guessed wrong.'
pubDate: 2026-12-21
tags: ['oracle', 'sql-tuning', 'observability']
---

The phone rings: "the database is slow". [Part 1](/blog/oracle-tuning-101/) set out the method. This part is the runbook for the first half hour, when the problem is happening now and you need to decide quickly whether it is one session, one statement, a lock, or the whole host.

The order matters. Each step narrows the problem and tells you which step to skip next.

> **What was tested.** I wrote this from Oracle's public documentation for Oracle AI Database 26ai and from general practice. The queries were not run against a database for this article, so test them on a non-production system first. Views marked as needing the Diagnostics or Tuning Pack require that license on Enterprise Edition. These are independent notes, not official Oracle material.

## Step 1: is the host the problem?

Before looking inside the database, look at the machine it runs on. If the host is out of CPU or swapping, every session suffers and nothing inside Oracle will explain it.

```sql
-- Host load as Oracle sees it
SELECT stat_name, value
FROM   v$osstat
WHERE  stat_name IN ('NUM_CPUS', 'NUM_CPU_CORES', 'LOAD',
                     'BUSY_TIME', 'IDLE_TIME', 'IOWAIT_TIME');
```

`LOAD` higher than the core count means processes are queuing for CPU. `BUSY_TIME` and `IDLE_TIME` are cumulative, so take two readings a minute apart to get a percentage. Confirm on the host with `top`, `vmstat 5` or `sar`, and look at whether the busy processes are Oracle's at all. A backup agent or a runaway application server on the same host is a common surprise.

If the host is saturated by Oracle processes, carry on: the question becomes which sessions are burning the CPU.

## Step 2: how many sessions are active, and on what?

The single most useful snapshot is a count of active sessions grouped by what they are doing.

```sql
SELECT NVL(s.wait_class, 'ON CPU')          AS wait_class,
       DECODE(s.state, 'WAITING', s.event, 'ON CPU') AS activity,
       COUNT(*)                              AS sessions
FROM   v$session s
WHERE  s.status = 'ACTIVE'
AND    s.type   = 'USER'
AND    s.wait_class <> 'Idle'
GROUP  BY NVL(s.wait_class, 'ON CPU'),
          DECODE(s.state, 'WAITING', s.event, 'ON CPU')
ORDER  BY sessions DESC;
```

A note on `V$SESSION`: when `STATE` is not `WAITING`, the session is on CPU and the `EVENT` column shows the *last* thing it waited for, not what it is doing. The `DECODE` above handles that. Getting this wrong is the most common misreading of `V$SESSION`.

Compare the total with the number of cores. Forty active sessions on an eight-core host, mostly on CPU, is CPU saturation. Forty sessions mostly in `enq: TX - row lock contention` is a locking problem, and step 3 finds the cause in seconds.

Run the query three or four times, a few seconds apart. One snapshot can mislead; a pattern across several does not. If you have the Diagnostics Pack, [Part 3](/blog/oracle-ash-active-session-history/) shows how ASH gives you that pattern for every second of the last hour without repeated queries.

## Step 3: is anyone blocked?

Lock waits are the easiest problem to diagnose and the most damaging to leave. One session holding a row lock while it waits for a user can stop hundreds of others.

```sql
-- Blocked sessions and who blocks them
SELECT s.sid, s.serial#, s.username, s.sql_id, s.event,
       s.seconds_in_wait,
       s.blocking_session, s.final_blocking_session
FROM   v$session s
WHERE  s.blocking_session IS NOT NULL
ORDER  BY s.seconds_in_wait DESC;
```

`FINAL_BLOCKING_SESSION` points at the head of a blocking chain, which is the session you care about. Look at it:

```sql
SELECT sid, serial#, username, status, state, event, sql_id, prev_sql_id,
       machine, program, module, action, logon_time, last_call_et
FROM   v$session
WHERE  sid = :final_blocker;
```

A blocker with `STATUS = 'INACTIVE'` and a large `LAST_CALL_ET` is idle while holding locks: typically an application that started a transaction and is waiting on something outside the database. `PREV_SQL_ID` shows the last statement it ran, which is often the one that took the lock. The fix is in the application. Killing the session is a business decision, because its uncommitted work rolls back.

## Step 4: which SQL is doing the work?

If there is no lock problem, rank the SQL that active sessions are running:

```sql
SELECT s.sql_id, s.sql_child_number, COUNT(*) AS active_sessions,
       SUBSTR(q.sql_text, 1, 80) AS sql_text
FROM   v$session s
LEFT   JOIN v$sql q
       ON q.sql_id = s.sql_id AND q.child_number = s.sql_child_number
WHERE  s.status = 'ACTIVE' AND s.type = 'USER' AND s.sql_id IS NOT NULL
GROUP  BY s.sql_id, s.sql_child_number, SUBSTR(q.sql_text, 1, 80)
ORDER  BY active_sessions DESC
FETCH FIRST 10 ROWS ONLY;
```

Then look at those statements' cumulative cost in the shared pool. The important columns are per execution, not totals:

```sql
SELECT sql_id, child_number, plan_hash_value, executions,
       ROUND(elapsed_time / NULLIF(executions, 0) / 1e3, 1) AS ms_per_exec,
       ROUND(buffer_gets  / NULLIF(executions, 0))         AS gets_per_exec,
       ROUND(rows_processed / NULLIF(executions, 0))       AS rows_per_exec,
       last_active_time
FROM   v$sql
WHERE  sql_id = :sql_id;
```

Three patterns cover most cases:

- **Few executions, huge time per execution.** A bad plan or a genuinely big query. Go to step 5.
- **Huge executions, small time each.** The statement is fine; something calls it too often, often a loop in application code. The fix is in the caller.
- **Several children with different `PLAN_HASH_VALUE`s, one much slower.** The plan changed. Compare the plans, and look at statistics gathered recently ([Part 5](/blog/oracle-optimizer-statistics/)) and at bind-sensitive cursors ([Part 7](/blog/oracle-histograms/)).

Buffer gets per row returned is a good quick measure of efficiency. A query that reads 200,000 blocks to return 10 rows is doing far more work than it needs, and the plan will show where.

## Step 5: read the plan with actual row counts

`EXPLAIN PLAN` shows what the optimizer *might* do. For investigation you want what it *did*, with the number of rows each step really produced. `DBMS_XPLAN.DISPLAY_CURSOR` shows both, provided plan statistics were collected for the execution, either with the `GATHER_PLAN_STATISTICS` hint or with `statistics_level = ALL` in the session.

```sql
-- Reproduce in a test session with runtime statistics on
ALTER SESSION SET statistics_level = ALL;

-- ... run the slow statement here, with representative bind values ...

SELECT *
FROM   TABLE(DBMS_XPLAN.DISPLAY_CURSOR(sql_id => NULL, cursor_child_no => NULL,
                                       format => 'ALLSTATS LAST'));
```

With `sql_id => NULL` it shows the last statement the session ran. `ALLSTATS` is a shortcut for `IOSTATS MEMSTATS`, and `LAST` limits the figures to the last execution. A trimmed example of what you read:

```text
--------------------------------------------------------------------------------------------
| Id | Operation                      | Name         | Starts | E-Rows | A-Rows | Buffers |
--------------------------------------------------------------------------------------------
|  0 | SELECT STATEMENT               |              |      1 |        |     12 |    184K |
|  1 |  NESTED LOOPS                  |              |      1 |      3 |     12 |    184K |
|  2 |   TABLE ACCESS BY INDEX ROWID  | ORDERS       |      1 |      3 |  61042 |   2210  |
|* 3 |    INDEX RANGE SCAN            | ORD_STAT_IX  |      1 |      3 |  61042 |    160  |
|  4 |   TABLE ACCESS BY INDEX ROWID  | ORDER_LINES  |  61042 |      1 |     12 |    182K |
|* 5 |    INDEX UNIQUE SCAN           | OL_PK        |  61042 |      1 |  61042 |    122K |
--------------------------------------------------------------------------------------------
```

Read it like this:

- **E-Rows** is the optimizer's estimate. **A-Rows** is the actual count. **Starts** is how many times the step ran.
- Line 3 expected 3 rows and got 61,042. That one wrong estimate made a nested loop look cheap, so line 4 ran 61,042 times and did 182,000 buffer gets. The fix is not on line 4; it is whatever made the estimate on line 3 wrong.
- Compare E-Rows with A-Rows divided by Starts when a step runs more than once, because E-Rows is per start.

Find the **first** step, reading from the inside out, where estimate and reality diverge by an order of magnitude. That is almost always the root of the problem. Common reasons, each covered later in the series:

| Why the estimate was wrong | Where it is covered |
|---|---|
| Statistics missing, stale or gathered at the wrong moment | [Part 5](/blog/oracle-optimizer-statistics/) |
| Skewed values with no histogram, or a histogram that misleads | [Part 7](/blog/oracle-histograms/) |
| Correlated predicates, such as `state` and `country` together | [Part 5](/blog/oracle-optimizer-statistics/), column groups |
| Bind value peeked at hard parse differs from today's value | [Part 7](/blog/oracle-histograms/), adaptive cursor sharing |
| No suitable index, or the wrong column order | [Part 6](/blog/oracle-indexing-strategy/) |

The `Note` section under the plan is worth reading too. It tells you when dynamic statistics, a SQL plan baseline, a SQL profile or a SQL patch was used. A statement that "suddenly" got a new plan sometimes had a baseline dropped or a profile added.

## Step 6: watch a long-running statement live

For a statement that runs for minutes, Real-Time SQL Monitoring shows progress per plan line while it runs. It needs the Tuning Pack on Enterprise Edition. Statements that run long or in parallel are monitored automatically; the `MONITOR` hint forces it for others.

```sql
SELECT DBMS_SQL_MONITOR.REPORT_SQL_MONITOR(
         sql_id       => :sql_id,
         type         => 'TEXT',
         report_level => 'ALL') AS report
FROM   dual;
```

The report shows elapsed time and activity per plan line, so you can see exactly which step the time is going into, without waiting for the statement to finish. `type => 'ACTIVE'` gives an interactive HTML version.

## What not to do in the first 30 minutes

- **Do not restart the instance** to "clear" the problem unless the business needs it. It destroys the ASH buffer, the cursor cache and the evidence.
- **Do not gather statistics in a panic** on a large table during business hours. A new plan for one statement can change plans for others. If statistics are the cause, Part 5 covers how to gather safely and how to restore the old ones.
- **Do not add an index to production** to fix one query without checking what else uses the table. Part 6 covers invisible indexes as a safe way to test.
- **Write down what you saw**: times, SQL IDs, plan hash values, blocking sessions. When the incident is over, ASH and AWR let you confirm it, but only for as long as they keep the data.

## Summary

- Rule out the host first, then count active sessions by wait class, remembering that `EVENT` is the last wait when a session is on CPU.
- Find blocking chains with `FINAL_BLOCKING_SESSION`; idle blockers are an application problem.
- Rank active SQL, then judge it per execution: time, buffer gets, rows.
- Read plans with `DISPLAY_CURSOR(format => 'ALLSTATS LAST')` and find the first step where E-Rows and A-Rows diverge.
- Use SQL Monitor for long-running statements, where licensed.

Next, Part 3 takes a closer look at ASH, which turns these snapshots into a second-by-second history you can query after the fact.

Sources: [Instance tuning using performance views](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/instance-tuning-using-performance-views.html) · [DBMS_XPLAN](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_XPLAN.html) · [Explaining and displaying execution plans](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgsql/generating-and-displaying-execution-plans.html) · [V$SQL](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-SQL.html) · [Licensing information](https://docs.oracle.com/en/database/oracle/oracle-database/26/dblic/Licensing-Information.html)
