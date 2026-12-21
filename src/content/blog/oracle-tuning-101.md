---
title: 'Oracle performance tuning 101: DB time, wait events and a method that holds up'
description: 'Part 1 of Oracle Database performance, from first look to materialized views. What "slow" means in numbers, how DB time splits into CPU and waits, the wait classes worth knowing, and a top-down method for finding the one thing worth fixing before you touch a parameter.'
pubDate: 2026-12-21
tags: ['oracle', 'sql-tuning', 'observability']
---

Most Oracle performance problems are solved by finding the right thing to look at, not by knowing an obscure parameter. A database that "feels slow" has hundreds of counters that look alarming and one or two that explain the problem. This series is about telling them apart.

It runs in eight parts. This one sets out the vocabulary and the method. The next three are about investigation: a slow database right now, Active Session History, and the AWR report. The last four are about the fixes that come up most often: optimizer statistics, indexes, histograms and materialized views.

> **What was tested.** I wrote this series from Oracle's public documentation for Oracle AI Database 26ai, linked in each part, and from general practice. Nothing here was run against a database for this article, so treat the queries as a starting point and test them on a non-production system first. Most of it applies equally to 19c; where a feature is newer or limited to certain platforms, the text says so. These are independent notes, not official Oracle material.

## What "slow" means

Users report slowness in their own terms: the month-end report took 40 minutes instead of 10, the order screen hangs for three seconds. Before opening a single view, turn the complaint into something you can measure:

- **Which work?** One screen, one batch job, one service, or everything.
- **How slow, compared with when?** "Slower than last Tuesday at 10 AM" gives you a baseline to compare against. "Slow" alone does not.
- **Since when?** A sudden change points at something that changed: a deployment, a statistics gather, a plan, a data volume step, a patch. A slow drift points at growth.
- **Is it the database at all?** A three-second screen can be two seconds in the application server and network and one second in the database. Tuning the database will not fix the other two.

Write the answers down. They decide which time window you analyze in Parts 3 and 4, and they tell you when to stop.

## DB time: the one number that matters

Oracle's performance tuning guide defines **DB time** as the total time spent in database calls by foreground sessions, which is the sum of CPU time and non-idle wait time of all user sessions. It is cumulative, so an instance with four sessions busy for 30 minutes accumulates about 120 minutes of DB time.

That makes DB time the natural unit of work. The goal of tuning, in the guide's words, is to reduce the time users spend performing an action on the database, which is to reduce DB time. A change that lowers CPU usage but leaves DB time the same has not helped the users.

```sql
-- DB time and DB CPU since instance startup, in seconds
SELECT stat_name, ROUND(value / 1e6) AS seconds
FROM   v$sys_time_model
WHERE  stat_name IN ('DB time', 'DB CPU', 'sql execute elapsed time',
                     'parse time elapsed', 'hard parse elapsed time',
                     'PL/SQL execution elapsed time');
```

Since-startup totals are only useful as a ratio. Two readings a few minutes apart, subtracted, tell you what is happening now. AWR does that subtraction for you between snapshots, which is why Part 4 starts from the time model section.

Two ratios are worth computing in your head every time:

- **DB time ÷ elapsed time** is average active sessions. Sixty minutes of DB time in a ten-minute window is six sessions busy on average. Compare that with the number of CPU cores.
- **DB CPU ÷ DB time** says what kind of problem you have. If CPU is 90% of DB time, sessions are mostly running, so the fix is doing less work (better plans, fewer executions). If CPU is 20%, sessions are mostly waiting, and the wait events say on what.

## Waits and wait classes

When a session is not on CPU, it is waiting, and Oracle records what it is waiting for as a **wait event**. Events are grouped into wait classes. The ones you will meet most:

| Wait class | What it usually means | Typical events |
|---|---|---|
| User I/O | Reading data blocks from storage | `db file sequential read` (single block, often an index), `db file scattered read` and `direct path read` (multiblock, often full scans) |
| Concurrency | Sessions competing for the same in-memory structures | `buffer busy waits`, `library cache: mutex X`, `latch: cache buffers chains` |
| Application | Locks taken by application code | `enq: TX - row lock contention`, `enq: TM - contention` |
| Commit | Waiting for redo to be written at commit | `log file sync` |
| Configuration | A resource that is sized too small | `log file switch (checkpoint incomplete)`, `enq: HW - contention` |
| Cluster | RAC global cache transfers | `gc buffer busy acquire`, `gc cr request` |
| Idle | Waiting for something to do | `SQL*Net message from client` |

Idle events mean the session is waiting for the client to send the next call. They are not database time and should be ignored when you rank waits. Most tools filter them already; your own queries should too.

Two caveats keep wait analysis honest:

1. **A wait is a symptom, not a cause.** Heavy `db file sequential read` can mean slow storage, but far more often it means a SQL statement reads too many blocks through an index. The fix is in the SQL, not the disks.
2. **Average wait time matters as much as the count.** A million single-block reads at 0.3 ms each is a busy but healthy system. Ten thousand at 40 ms each is a storage problem.

```sql
-- Where non-idle foreground time has gone since startup, by wait class
SELECT wait_class,
       ROUND(time_waited / 100) AS seconds_waited,   -- TIME_WAITED is in centiseconds
       total_waits
FROM   v$system_wait_class
WHERE  wait_class <> 'Idle'
ORDER  BY time_waited DESC;
```

## The method: top down, by DB time

Here is the loop this series follows. It is not original; it is how most experienced DBAs work, and it matches the order of Oracle's own diagnostic tools.

1. **Define the problem** in measurable terms, with a time window and a baseline (above).
2. **Find where DB time went in that window.** Is it CPU or waits, and which wait class? ASH (Part 3) answers this for the last hour or so in detail. AWR (Part 4) answers it for days or weeks.
3. **Find what consumed it.** Usually a handful of SQL statements, sometimes one session, one object or one blocking lock. ASH grouped by `sql_id`, or AWR's "SQL ordered by Elapsed Time", gives you the list.
4. **Find why that SQL is expensive.** Read its execution plan with actual row counts (Part 2) and compare estimated rows with actual rows. A large difference is almost always the root of a bad plan, and it usually traces back to statistics (Part 5), a missing or unsuitable index (Part 6), or skew the optimizer cannot see (Part 7).
5. **Change one thing**, the one that addresses the cause.
6. **Measure again** against the same baseline. If DB time for that work fell, keep the change. If not, undo it.

The discipline is in steps 5 and 6. Changing three parameters at once, or adding an index "just in case", makes it impossible to know what helped and often adds a new problem.

## Where the time usually is

After a few hundred investigations a pattern shows. In most OLTP and mixed systems, the large majority of DB time comes from a small number of SQL statements. So most real tuning is SQL tuning, and the most common root causes are:

- A plan chosen from wrong cardinality estimates: missing, stale or misleading statistics, correlated columns, skewed data, or bind values that differ from the ones peeked at hard parse.
- An access path that does not fit the data: a full scan where a selective index would do, or an index range scan over most of a large table where a full scan would be cheaper.
- Work done too many times: a query executed per row from application code, or a function called per row inside SQL.
- Locking designed into the application: a hot row everyone updates, or a long transaction holding locks while it waits for a user.

Instance-wide settings (memory sizes, redo log sizes, I/O configuration) matter, but they are usually set once and fixed for good. They become the cause when AWR shows Configuration waits, or advisory sections that predict a large gain.

## What to leave alone

Some habits cost time without helping:

- **Hit ratios.** The tuning guide calls them indicators, not definitive identifiers of a bottleneck. A 99% buffer cache hit ratio can sit on top of a query doing ten million logical reads that it does not need.
- **Tuning by parameter.** Setting `optimizer_index_cost_adj`, `optimizer_mode` or hidden parameters system-wide to fix one query changes every plan in the database. Fix the query, its statistics or its access path instead.
- **Rebuilding indexes on a schedule.** Most B-tree indexes do not need it. Part 6 covers the few cases that do.
- **Flushing the shared pool or buffer cache to "clear" a problem.** It removes the evidence and forces every statement to hard parse again.

## Tools and licensing

Oracle's best performance tools read the Automatic Workload Repository: AWR reports, ASH reports and views, ADDM and SQL Monitor reports. On Enterprise Edition these are part of separately licensed management packs (the Diagnostics Pack, and the Tuning Pack for SQL Monitor and the SQL Tuning Advisor). The `control_management_pack_access` parameter shows which packs are enabled. Check your license before querying `V$ACTIVE_SESSION_HISTORY` or any `DBA_HIST_` view. Oracle's Licensing Information User Manual lists the details for each edition and cloud service.

Without the packs you still have the time model and wait event views used above, `V$SESSION`, `V$SQL`, `DBMS_XPLAN`, and Statspack, the free snapshot tool that predates AWR. The method is the same; the evidence is coarser.

## Summary

- Turn "slow" into numbers: which work, how slow, since when, compared with what.
- DB time is the unit of work. DB time ÷ elapsed is average active sessions; DB CPU ÷ DB time tells you whether sessions run or wait.
- Wait events are symptoms. Rank them by time, ignore idle events, and check average wait time.
- Work top down: window, where DB time went, which SQL, why that SQL, one change, measure again.
- Most of the time is in a few SQL statements, and most bad plans start with a wrong row estimate.

Next, Part 2 applies the method to a database that is slow right now: sessions, blockers, top SQL and execution plans with real row counts.

Sources: [Measuring database performance](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/measuring-database-performance.html) · [Instance tuning using performance views](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/instance-tuning-using-performance-views.html) · [Get started with performance tuning](https://docs.oracle.com/en/database/oracle/oracle-database/26/tdppt/get-started-performance-tuning.pdf) · [Licensing information](https://docs.oracle.com/en/database/oracle/oracle-database/26/dblic/Licensing-Information.html)
