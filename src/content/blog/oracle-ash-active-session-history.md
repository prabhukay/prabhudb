---
title: 'A peek at ASH: who, what and when with Active Session History'
description: 'Part 3 of Oracle Database performance, from first look to materialized views. How Active Session History samples sessions, why a count of samples approximates DB time, and the ASH queries that answer what happened at 10:42 by SQL, plan line, wait event, object, blocker and module.'
pubDate: 2026-12-21
tags: ['oracle', 'sql-tuning', 'observability']
---

[Part 2](/blog/oracle-performance-investigation/) worked from `V$SESSION`, which shows only this instant. By the time someone reports that the order screen was slow at 10:42, that instant is gone. **Active Session History** (ASH) keeps it. Every second, Oracle records what each active session was doing, and you can query that record with plain SQL.

ASH is the tool I reach for first when the problem is recent. This part covers how it samples, how to turn samples into time, and a set of queries that answer most "what happened?" questions.

> **What was tested.** I wrote this from Oracle's public documentation for Oracle AI Database 26ai. The queries were not run against a database for this article, so test them first. ASH and its views are part of the Oracle Diagnostics Pack on Enterprise Edition: check that you are licensed before querying them. These are independent notes, not official Oracle material.

## How ASH samples

Oracle's tuning guide describes the mechanism: ASH samples all active sessions every second and stores the samples in a circular buffer in the SGA. An active session is one that is connected and either on CPU or waiting for an event outside the Idle wait class. Idle sessions are not sampled, so the volume of data follows the work done, not the number of connections.

Two places hold the samples:

| View | What it holds | How far back |
|---|---|---|
| `V$ACTIVE_SESSION_HISTORY` | Every one-second sample, in memory | Until the buffer wraps, often an hour or a few hours on a busy system |
| `DBA_HIST_ACTIVE_SESS_HISTORY` | A subset of the samples, written to AWR with each snapshot | As long as AWR retention, 8 days by default |

`V$ACTIVE_SESSION_HISTORY` has an `IS_AWR_SAMPLE` column that marks the rows that have been or will be written to AWR. The persisted subset is traditionally one sample in ten, so each row in `DBA_HIST_ACTIVE_SESS_HISTORY` stands for about ten seconds. I could not find that ratio stated on the 26ai reference pages, so check the gap between `SAMPLE_TIME` values in your own data before you rely on it.

## Samples are time

Here is the idea that makes ASH useful. If a session appears in 30 one-second samples, it was active for about 30 seconds. So for `V$ACTIVE_SESSION_HISTORY`:

- `COUNT(*)` is roughly **seconds of DB time**.
- `COUNT(*)` divided by the seconds in the window is **average active sessions**.

For the AWR copy, multiply by ten (or by your measured interval). It is a statistical estimate: excellent for anything that consumed a lot of time, unreliable for something that happened in one or two samples. That fits tuning, because the things worth fixing are the ones that consumed a lot of time.

The columns you will use most:

| Column | Meaning |
|---|---|
| `SAMPLE_TIME` | When the sample was taken |
| `SESSION_ID`, `SESSION_SERIAL#` | The session (`SID`, `SERIAL#` in `V$SESSION`) |
| `SESSION_TYPE` | `FOREGROUND` or `BACKGROUND` |
| `SESSION_STATE` | `ON CPU` or `WAITING` |
| `EVENT`, `WAIT_CLASS` | The wait, when `WAITING`. `EVENT` is null when on CPU |
| `SQL_ID`, `SQL_PLAN_HASH_VALUE` | The statement and the plan it was running |
| `SQL_PLAN_LINE_ID`, `SQL_PLAN_OPERATION` | The plan step it was in at that second |
| `SQL_EXEC_ID`, `SQL_EXEC_START` | Which execution, to separate one long run from many short ones |
| `TOP_LEVEL_SQL_ID` | The calling statement, such as the PL/SQL block |
| `BLOCKING_SESSION`, `BLOCKING_SESSION_STATUS` | Who blocked it, for enqueue and buffer busy waits |
| `CURRENT_OBJ#` | The object involved, for I/O, application, concurrency and cluster waits |
| `MODULE`, `ACTION`, `PROGRAM`, `MACHINE` | Where the work came from |
| `IN_PARSE`, `IN_HARD_PARSE` | Whether it was parsing |
| `PGA_ALLOCATED`, `TEMP_SPACE_ALLOCATED` | Memory and temp in use at that moment |

Note that `CURRENT_OBJ#` is only meaningful for application, cluster, concurrency and user I/O waits. For other samples it can hold a stale value, so filter by wait class before you group by it.

## Query 1: the shape of the window

Start with activity per minute, split into CPU and wait classes. This is the text version of the "average active sessions" graph in Enterprise Manager.

```sql
SELECT TRUNC(sample_time, 'MI')                                AS minute,
       COUNT(*)                                                AS samples,
       ROUND(COUNT(*) / 60, 1)                                 AS avg_active_sessions,
       SUM(CASE WHEN session_state = 'ON CPU' THEN 1 ELSE 0 END) AS on_cpu,
       SUM(CASE WHEN wait_class = 'User I/O'    THEN 1 ELSE 0 END) AS user_io,
       SUM(CASE WHEN wait_class = 'Application' THEN 1 ELSE 0 END) AS application,
       SUM(CASE WHEN wait_class = 'Concurrency' THEN 1 ELSE 0 END) AS concurrency,
       SUM(CASE WHEN wait_class = 'Commit'      THEN 1 ELSE 0 END) AS commit_
FROM   v$active_session_history
WHERE  sample_time >= TIMESTAMP '2026-12-21 10:30:00'
AND    sample_time <  TIMESTAMP '2026-12-21 11:00:00'
AND    session_type = 'FOREGROUND'
GROUP  BY TRUNC(sample_time, 'MI')
ORDER  BY minute;
```

You are looking for the minute where `avg_active_sessions` jumps, and for the column that jumps with it. A spike in `application` is locking; a spike in `on_cpu` with a stable workload is usually a plan change.

## Query 2: top SQL in the window

```sql
SELECT sql_id,
       sql_plan_hash_value,
       COUNT(*)                                                AS db_time_s,
       ROUND(100 * RATIO_TO_REPORT(COUNT(*)) OVER (), 1)       AS pct,
       COUNT(DISTINCT sql_exec_id)                             AS executions_seen,
       SUM(CASE WHEN session_state = 'ON CPU' THEN 1 ELSE 0 END) AS cpu_s
FROM   v$active_session_history
WHERE  sample_time BETWEEN :t1 AND :t2
AND    session_type = 'FOREGROUND'
AND    sql_id IS NOT NULL
GROUP  BY sql_id, sql_plan_hash_value
ORDER  BY db_time_s DESC
FETCH FIRST 10 ROWS ONLY;
```

`pct` is each statement's share of foreground DB time in the window. If the top statement shows two plan hash values, and the newer one carries most of the time, you have found a plan change. `executions_seen` separates a single long run (few executions, many samples) from a short statement run constantly.

## Query 3: where inside the plan

This is the query that makes ASH better than any report. It breaks one statement's time down by plan line, so you can see which step is expensive in production, without rerunning the statement.

```sql
SELECT sql_plan_line_id,
       sql_plan_operation || ' ' || sql_plan_options    AS operation,
       NVL(event, 'ON CPU')                             AS activity,
       COUNT(*)                                         AS samples
FROM   v$active_session_history
WHERE  sample_time BETWEEN :t1 AND :t2
AND    sql_id = :sql_id
GROUP  BY sql_plan_line_id, sql_plan_operation || ' ' || sql_plan_options,
          NVL(event, 'ON CPU')
ORDER  BY samples DESC;
```

Then show the plan the line numbers refer to:

```sql
SELECT * FROM TABLE(DBMS_XPLAN.DISPLAY_CURSOR(:sql_id, NULL, 'TYPICAL'));
```

If line 4 is a `TABLE ACCESS BY INDEX ROWID` with most of the `db file sequential read` samples, you know the cost is single-block reads of the table driven by the index on line 5. That points straight at an estimate problem or an index with a poor clustering factor, both covered in [Part 6](/blog/oracle-indexing-strategy/).

## Query 4: what is being waited on

For I/O and concurrency waits, group by the object:

```sql
SELECT o.owner, o.object_name, o.object_type, h.event, COUNT(*) AS samples
FROM   v$active_session_history h
JOIN   dba_objects o ON o.object_id = h.current_obj#
WHERE  h.sample_time BETWEEN :t1 AND :t2
AND    h.wait_class IN ('User I/O', 'Concurrency', 'Application', 'Cluster')
GROUP  BY o.owner, o.object_name, o.object_type, h.event
ORDER  BY samples DESC
FETCH FIRST 15 ROWS ONLY;
```

A single index at the top of `buffer busy waits` or `enq: TX - index contention` is often a right-hand index on a sequence or timestamp key that every insert hits. A table at the top of `enq: TX - row lock contention` is an application locking pattern.

## Query 5: blocking, after the fact

Part 2 found blockers live. ASH finds them after the incident is over:

```sql
SELECT blocking_session, blocking_session_serial#, event,
       COUNT(*)                   AS blocked_samples,
       COUNT(DISTINCT session_id) AS sessions_blocked,
       MIN(sample_time)           AS first_seen,
       MAX(sample_time)           AS last_seen
FROM   v$active_session_history
WHERE  sample_time BETWEEN :t1 AND :t2
AND    blocking_session IS NOT NULL
GROUP  BY blocking_session, blocking_session_serial#, event
ORDER  BY blocked_samples DESC;
```

Then look up what the blocker itself was doing over the same window, using its `SESSION_ID` and `SESSION_SERIAL#`. If it has no samples at all, it was idle while holding the lock, which is the classic uncommitted transaction left open by an application. `BLOCKING_SESSION` is populated only when the blocker is on the same instance; on RAC, `BLOCKING_SESSION_STATUS = 'GLOBAL'` tells you to look across instances.

## Query 6: who sent the work

When the question is "which application or job caused this", group by `MODULE`, `ACTION`, `PROGRAM` or `MACHINE`. These are only as good as what the application sets, which is a good argument for calling `DBMS_APPLICATION_INFO.SET_MODULE` in your own code.

```sql
SELECT module, action, COUNT(*) AS db_time_s
FROM   v$active_session_history
WHERE  sample_time BETWEEN :t1 AND :t2
AND    session_type = 'FOREGROUND'
GROUP  BY module, action
ORDER  BY db_time_s DESC
FETCH FIRST 10 ROWS ONLY;
```

## Going further back

Every query above works against `DBA_HIST_ACTIVE_SESS_HISTORY` with three changes: multiply counts by the persisted interval (about ten), add `dbid` and `instance_number` filters on a shared repository or RAC, and expect less detail for short events. To find the snapshot range for a time window, use `DBA_HIST_ASH_SNAPSHOT`, which the reference recommends over `DBA_HIST_SNAPSHOT` when you join to ASH.

```sql
SELECT sql_id, COUNT(*) * 10 AS approx_db_time_s
FROM   dba_hist_active_sess_history
WHERE  sample_time BETWEEN TIMESTAMP '2026-12-18 02:00:00'
                       AND TIMESTAMP '2026-12-18 03:00:00'
AND    session_type = 'FOREGROUND'
GROUP  BY sql_id
ORDER  BY approx_db_time_s DESC
FETCH FIRST 10 ROWS ONLY;
```

## The ASH report

When you need something to attach to a ticket, generate the ASH report. Cloud Control is the preferred interface; from SQL*Plus, run:

```text
@$ORACLE_HOME/rdbms/admin/ashrpt.sql     -- local instance
@$ORACLE_HOME/rdbms/admin/ashrpti.sql    -- a chosen database and instance, or ALL on RAC
```

The scripts prompt for HTML or text, a begin time (for example `-10` for ten minutes ago), and a duration. The report's sections mirror the queries above: Top Events, Load Profile (top services, modules, client IDs and command types), Top SQL (including top row sources and SQL using literals), Top PL/SQL, Top Sessions and blocking sessions, Top Objects, Files and Latches, and **Activity Over Time**, which splits the window into ten slots so a transient spike stands out.

## Pitfalls

- **Rare events are invisible or noisy.** Something that lasted half a second may not appear at all. ASH is for where the time went, not for counting events.
- **Do not sum ASH and AWR counts.** The in-memory samples and the persisted subset overlap. Use one or the other for a window.
- **Watch the time zone.** `SAMPLE_TIME` is in the database server's local time. Convert the user's reported time first.
- **Background sessions.** Include them when you investigate log writer or checkpoint problems; exclude them for user-facing slowness.

## Summary

- ASH samples every active session once a second; a count of samples approximates seconds of DB time.
- Use `V$ACTIVE_SESSION_HISTORY` for recent, detailed analysis and `DBA_HIST_ACTIVE_SESS_HISTORY` (about ten seconds per row) for older windows.
- The core questions are minute-by-minute shape, top SQL, plan line, object, blocker and module.
- The plan-line breakdown shows where a statement spent its time in production without rerunning it.
- Check your Diagnostics Pack license before you use any of it.

Next, Part 4 opens the AWR report, the database's black box, and reads it section by section.

Sources: [Analyzing sampled data](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/analyzing-sampled-data.html) · [V$ACTIVE_SESSION_HISTORY](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-ACTIVE_SESSION_HISTORY.html) · [DBA_HIST_ACTIVE_SESS_HISTORY](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/DBA_HIST_ACTIVE_SESS_HISTORY.html) · [Measuring database performance](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/measuring-database-performance.html)
