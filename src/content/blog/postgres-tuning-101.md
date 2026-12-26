---
title: 'PostgreSQL performance tuning 101: where the time goes, and a method that holds up'
description: 'Part 1 of PostgreSQL performance, from first look to schema design. What "slow" means in numbers, how to see whether sessions are running or waiting, pg_stat_statements as the top-SQL tool, a top-down method, and triage queries for a database that is slow right now.'
pubDate: 2026-12-26
tags: ['postgres', 'sql-tuning', 'observability']
---

Most PostgreSQL performance problems are solved by looking at the right thing, not by finding a magic setting in `postgresql.conf`. A slow database has hundreds of counters, and one or two of them explain the problem. This series is about finding those and acting on them.

It runs in eight parts. This one sets out the vocabulary, the method and the first queries to run. Then come execution plans ([Part 2](/blog/postgres-sql-tuning-explain/)), planner statistics ([Part 3](/blog/postgres-planner-statistics/)), indexing ([Part 4](/blog/postgres-when-to-index/)), VACUUM and autovacuum ([Part 5](/blog/postgres-vacuum-autovacuum/)), schema design ([Part 6](/blog/postgres-design-for-performance/)), server settings ([Part 7](/blog/postgres-memory-checkpoints-connections/)) and a closing checklist ([Part 8](/blog/postgres-dos-and-donts/)). The examples target PostgreSQL 19, and the text notes when a feature needs a recent release.

## What "slow" means

A complaint arrives in the user's terms: the nightly export now runs past 5 AM, or the search page takes four seconds. Before you open a single view, turn it into something you can measure:

- **Which work?** One endpoint, one batch job, one application, or everything on the server.
- **How slow, compared with when?** "p95 latency went from 80 ms to 900 ms since Monday" gives you a baseline. "Slow" alone does not.
- **Since when?** A sudden change points at something that changed: a deployment, a data volume step, an upgrade. A slow drift points at growth or bloat.
- **Is it the database at all?** A four-second page can be three seconds in the application and one in PostgreSQL.

Write the answers down. They set the time window, and they tell you when you are done.

## Where the time goes: running or waiting

A backend executing a query is either working on a CPU or waiting for something, and `pg_stat_activity` shows which. Its `state` column says what the backend is doing (`active`, `idle`, `idle in transaction` and a few others). `wait_event_type` and `wait_event` hold the wait event "if backend is currently waiting, otherwise NULL", in the documentation's words. So an `active` backend with a NULL `wait_event` is in practice using CPU, and one with a wait event is "being blocked somewhere in the system". The wait event types you will meet most:

| Wait event type | What it means | Examples |
|---|---|---|
| `IO` | Waiting for an I/O operation to complete | `DataFileRead` (reading a table or index block), `WalSync`, `WalWrite` |
| `Lock` | Waiting for a heavyweight lock, usually held by another transaction | `transactionid`, `relation`, `tuple` |
| `LWLock` | Waiting for a lightweight lock that protects a shared memory structure | `BufferMapping`, `WALWrite` |
| `Client` | Waiting on the application's connection | `ClientRead` |

`ClientRead` on an `idle` session is normal; on an `idle in transaction` session it is not, as the triage section shows. In PostgreSQL 19 the `BUFFERPIN` type was renamed `BUFFER` and the `BufferPin` event renamed `BufferCleanup`, so monitoring queries written for older releases may need updating.

`pg_stat_activity` is a snapshot. To see where time goes over a period, sample it every second or so and count active sessions by wait event. Eight active sessions on average, six of them waiting on `Lock`, is a locking problem. Eight sessions with no wait event on a four-core server is a CPU problem, and the fix is doing less work.

```sql
-- Active client sessions right now, grouped by what they wait on (NULL = on CPU)
SELECT wait_event_type, wait_event, count(*)
FROM   pg_stat_activity
WHERE  state = 'active'
AND    backend_type = 'client backend'
AND    pid <> pg_backend_pid()
GROUP  BY 1, 2
ORDER  BY 3 DESC;
```

A wait is a symptom: heavy `DataFileRead` usually means a query reads far more blocks than it needs, not that the disks are slow. And one snapshot can mislead, because the view's columns are not synchronized and, in the docs' words, "ephemeral discrepancies may exist".

## pg_stat_statements: where the SQL time went

`pg_stat_statements` is the most useful performance tool PostgreSQL ships. It must be loaded through `shared_preload_libraries`, which needs a restart, before `CREATE EXTENSION pg_stat_statements` in the database where you query it, and it needs `compute_query_id` set to `auto` or `on`. It groups statements with the same shape (constants replaced by `$1`, `$2`) and keeps cumulative counters for each. The columns that matter first:

- `calls`: how many times the statement ran.
- `total_exec_time` and `mean_exec_time`: total and mean execution time in milliseconds.
- `rows`: rows retrieved or affected, in total.
- `shared_blks_hit` and `shared_blks_read`: blocks found in shared buffers, and blocks read from outside them (the operating system cache or storage).

Rank by `total_exec_time`: it answers "which SQL consumed the most database time". A statement that runs once a day for 20 minutes and one that runs 400,000 times a day at 3 ms cost about the same, and both belong on the list.

```sql
SELECT calls,
       round(total_exec_time::numeric)    AS total_ms,
       round(mean_exec_time::numeric, 2)  AS mean_ms,
       round((100 * total_exec_time / sum(total_exec_time) OVER ())::numeric, 1) AS pct,
       rows,
       shared_blks_hit,
       shared_blks_read,
       left(query, 45)                    AS query
FROM   pg_stat_statements
WHERE  dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
ORDER  BY total_exec_time DESC
LIMIT  10;
```

Here is the output after 30 seconds of a small test workload against a 100,000-row `customers` table and a one-million-row `orders` table:

```
 calls | total_ms | mean_ms | pct  | rows  | shared_blks_hit | shared_blks_read |                     query
-------+----------+---------+------+-------+-----------------+------------------+-----------------------------------------------
  3921 |   115396 |   29.43 | 99.0 |  3921 |         3626000 |              925 | SELECT customer_id FROM customers WHERE lower
  3921 |      720 |    0.18 |  0.6 | 39210 |           33545 |            17518 | SELECT order_id, amount FROM orders WHERE cus
  3921 |      394 |    0.10 |  0.3 |  3921 |           30202 |             1962 | UPDATE orders SET amount = amount WHERE order
```

One statement took 99% of the time. It returns one row per call but touches 925 blocks per call (3,626,000 hits divided by 3,921 calls), which is every block of the `customers` table: the filter is `lower(email) = ...`, and no index can serve it. Its hit ratio is nearly perfect. The second statement has the worst hit ratio on the list and costs almost nothing. Ranking by time, not by reads or ratios, points at the real problem.

The counters are cumulative since the last reset, so compare two readings taken some minutes apart, or reset before a test. `pg_stat_statements_reset()` takes a user ID, a database ID and a query ID, where zero means "any"; with no arguments it discards everything. To reset only the current database:

```sql
SELECT pg_stat_statements_reset(0, (SELECT oid FROM pg_database WHERE datname = current_database()), 0);
```

By default it tracks top-level statements only and keeps 5,000 distinct statements (`pg_stat_statements.max`). Planning time is tracked only with `pg_stat_statements.track_planning` on, which the docs warn may carry a noticeable cost. PostgreSQL 19 adds `generic_plan_calls` and `custom_plan_calls`, which help with the prepared-statement problems in [Part 2](/blog/postgres-sql-tuning-explain/).

## The method: top down, by time

The rest of the series follows this loop:

1. **Define the problem** in measurable terms, with a time window and a baseline.
2. **Find where the time went** in that window: CPU or waits, and which wait types. Sampling `pg_stat_activity` answers this now; a monitoring tool that stores samples answers it for last Tuesday.
3. **Find what consumed it.** Usually a handful of statements from `pg_stat_statements`, sometimes one blocking session or one maintenance job.
4. **Find why that statement is expensive.** Read its plan with `EXPLAIN (ANALYZE, BUFFERS)` and compare estimated rows with actual rows ([Part 2](/blog/postgres-sql-tuning-explain/)). A large gap usually traces back to statistics ([Part 3](/blog/postgres-planner-statistics/)), a missing or unsuitable index ([Part 4](/blog/postgres-when-to-index/)), bloat ([Part 5](/blog/postgres-vacuum-autovacuum/)) or a design that forces extra work ([Part 6](/blog/postgres-design-for-performance/)).
5. **Change one thing**, the one that addresses the cause.
6. **Measure again** against the same baseline. If the time for that work fell, keep the change. If not, undo it.

The discipline is in steps 5 and 6. Three changes at once make it impossible to know which one helped.

## Triage: the database is slow right now

When the complaint is "it is slow at this moment", three queries cover most cases. First, what is running and on what is it waiting:

```sql
SELECT pid, usename, state, wait_event_type, wait_event,
       now() - query_start AS running_for,
       left(query, 50)     AS query
FROM   pg_stat_activity
WHERE  backend_type = 'client backend'
AND    state <> 'idle'
AND    pid <> pg_backend_pid()
ORDER  BY query_start;
```

Second, the oldest open transactions. One open for hours holds its locks that long and stops VACUUM from removing dead rows ([Part 5](/blog/postgres-vacuum-autovacuum/)):

```sql
SELECT pid, usename, state,
       now() - xact_start   AS xact_age,
       now() - state_change AS in_state_for,
       left(query, 50)      AS last_query
FROM   pg_stat_activity
WHERE  xact_start IS NOT NULL
AND    pid <> pg_backend_pid()
ORDER  BY xact_start
LIMIT  10;
```

Third, who blocks whom. `pg_blocking_pids(pid)` returns the process IDs that block a given backend from acquiring a lock, or an empty array:

```sql
SELECT blocked.pid                  AS blocked_pid,
       now() - blocked.query_start  AS waiting_for,
       left(blocked.query, 40)      AS blocked_query,
       blocker.pid                  AS blocker_pid,
       blocker.state                AS blocker_state,
       left(blocker.query, 40)      AS blocker_last_query
FROM   pg_stat_activity AS blocked
CROSS  JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS b(pid)
JOIN   pg_stat_activity AS blocker ON blocker.pid = b.pid
ORDER  BY waiting_for DESC;
```

In a test where one session ran an `UPDATE` inside a transaction and then went quiet, a second session updating the same row showed this:

```
 blocked_pid |   waiting_for   |              blocked_query               | blocker_pid |    blocker_state    |            blocker_last_query
-------------+-----------------+------------------------------------------+-------------+---------------------+------------------------------------------
       12434 | 00:00:04.005835 | UPDATE customers SET country = 'IN' WHER |       12428 | idle in transaction | UPDATE customers SET country = 'US' WHER
```

The blocker is not running anything. It is `idle in transaction`, waiting on `ClientRead` for an application that never sent `COMMIT`, and its `query` column shows the last statement it ran, which is often enough to find the code path. A blocker ID of zero means a prepared transaction holds the lock. Because `pg_blocking_pids` needs brief exclusive access to the lock manager's shared state, run it while investigating, not every second from a monitoring loop.

`pg_cancel_backend(pid)` cancels a session's current query and `pg_terminate_backend(pid)` ends the session, rolling back its open transaction. Cancelling does nothing to an idle-in-transaction blocker, because it has no query running. Find out why the application left the transaction open, or it happens again tomorrow; [Part 7](/blog/postgres-memory-checkpoints-connections/) covers the timeouts that limit the damage.

## What to leave alone

Some habits cost time without helping:

- **Cache hit ratio worship.** A 99.9% hit ratio says nothing about whether the work was necessary. The top statement above had a near-perfect ratio and visited 925 blocks to return one row.
- **Tuning by global parameter.** Turning off `enable_seqscan` or `enable_nestloop` server-wide to fix one query changes every plan on the server. The docs call these settings "a crude method of influencing the query plans" and a *temporary* solution. Fix the query, its statistics or its indexes instead.
- **Raising memory settings on a hunch.** A larger `work_mem` helps a query that spills to disk and can exhaust memory on a busy server ([Part 7](/blog/postgres-memory-checkpoints-connections/)).
- **Restarting to "clear" a problem.** A restart drops every connection, empties shared buffers so the next hour runs on a cold cache, and destroys the evidence in `pg_stat_activity`; after a crash or immediate shutdown, cumulative statistics are reset too. A runaway query can be cancelled and a blocker terminated without one.

## Summary

- Turn "slow" into numbers: which work, how slow, since when, compared with what.
- In `pg_stat_activity`, an active session with no wait event is on CPU; one with a wait event is waiting, and the event says on what.
- Rank statements in `pg_stat_statements` by `total_exec_time`, not by reads or hit ratios.
- Work top down: window, where the time went, which SQL, why, one change, measure again.
- For a slow database right now, check active sessions, long transactions and `pg_blocking_pids` before anything else.

Next, Part 2 reads the plan of an expensive statement with `EXPLAIN ANALYZE` and covers the rewrites that fix the most common problems.

Sources: [The cumulative statistics system](https://www.postgresql.org/docs/current/monitoring-stats.html) · [pg_stat_statements](https://www.postgresql.org/docs/current/pgstatstatements.html) · [System information functions](https://www.postgresql.org/docs/current/functions-info.html) · [System administration functions](https://www.postgresql.org/docs/current/functions-admin.html) · [Query planning](https://www.postgresql.org/docs/current/runtime-config-query.html) · [Release 19](https://www.postgresql.org/docs/current/release-19.html)
