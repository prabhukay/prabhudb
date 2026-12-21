---
title: 'Reading the AWR report: Oracle''s black box, section by section'
description: 'Part 4 of Oracle Database performance, from first look to materialized views. How AWR snapshots work, how to pick the right snapshot range, and an order for reading the report that gets from DB time to the guilty SQL in ten minutes, plus compare-periods reports and DBA_HIST queries for plan changes.'
pubDate: 2026-12-21
tags: ['oracle', 'sql-tuning', 'observability']
---

The Automatic Workload Repository is the database's flight recorder. Every hour it takes a snapshot of hundreds of cumulative counters, and an AWR report is simply the difference between two snapshots, laid out in a few dozen sections. A full report runs to many pages, and most of them do not matter for any given problem.

This part covers how AWR collects, how to choose the snapshot range, and an order for reading the report that gets you to the answer without reading everything. [Part 3](/blog/oracle-ash-active-session-history/) covered ASH, which is better for the last hour; AWR is better for comparing days and weeks.

> **What was tested.** I wrote this from Oracle's public documentation for Oracle AI Database 26ai. The queries and report excerpts were not produced from a real database for this article. AWR, its reports and the `DBA_HIST_` views are part of the Oracle Diagnostics Pack on Enterprise Edition: check your license. Section names in the report can differ slightly between releases. These are independent notes, not official Oracle material.

## How AWR collects

Oracle's tuning guide states the defaults: a snapshot **once every hour**, kept for **8 days**, stored in `SYSAUX`. Check yours:

```sql
SELECT snap_interval, retention, topnsql FROM dba_hist_wr_control;
```

Eight days is short. If your business has a monthly close, you cannot compare this month's close with last month's. The guide recommends a retention long enough to capture at least one complete workload cycle. A common setting is 30 to 45 days at 30-minute intervals, sized against the space `SYSAUX` can give it:

```sql
BEGIN
  DBMS_WORKLOAD_REPOSITORY.MODIFY_SNAPSHOT_SETTINGS(
    retention => 43200,   -- minutes: 30 days
    interval  => 30);     -- minutes
END;
/
```

For a test or a known event, take a snapshot by hand before and after, so the report covers exactly that window:

```sql
EXEC DBMS_WORKLOAD_REPOSITORY.CREATE_SNAPSHOT;
```

## Choosing the snapshot range

An AWR report averages everything between two snapshots. A ten-minute spike inside a four-hour report disappears into the average. So:

- **Match the window to the problem.** If users were slow from 10:00 to 11:00, use the snapshots that bound that hour, not the whole day.
- **Prefer one interval for a spike**, and use ASH for anything shorter than the interval.
- **Do not span an instance restart.** Counters reset at startup, and the report will refuse or mislead.
- **Pick a baseline window** with the same kind of workload when it was fine: same hour last week, or last month's close. You will need it for the compare-periods report below.

```sql
SELECT snap_id, begin_interval_time, end_interval_time
FROM   dba_hist_snapshot
WHERE  begin_interval_time >= TIMESTAMP '2026-12-21 09:00:00'
ORDER  BY snap_id;
```

## Generating the report

From SQL*Plus, as a user with the DBA role (or `ADVISOR`, `SELECT_CATALOG_ROLE` and execute on `DBMS_WORKLOAD_REPOSITORY`):

| Script | Report |
|---|---|
| `awrrpt.sql` | Local instance, for a snapshot range |
| `awrrpti.sql` | A chosen database and instance |
| `awrgrpt.sql` | Global report across RAC instances |
| `awrsqrpt.sql` | One SQL statement over a snapshot range |
| `awrddrpt.sql` | Compare two periods for the local instance |

```text
@$ORACLE_HOME/rdbms/admin/awrrpt.sql
```

Choose HTML. It has links between sections and is far easier to scan. The same reports are available as functions in `DBMS_WORKLOAD_REPOSITORY` if you want to generate them from a job.

## A reading order that works

Read the report top down in this order and stop as soon as you know the answer.

### 1. The header: elapsed time and DB time

The first table gives **Elapsed** and **DB Time** for the range. Divide one by the other:

```text
              Snap Id      Snap Time      Sessions
Begin Snap:     41207 21-Dec-26 10:00:12       412
  End Snap:     41208 21-Dec-26 11:00:05       437
   Elapsed:               59.88 (mins)
   DB Time:              479.30 (mins)
```

About 8 average active sessions over the hour. On a 32-core host that is moderate; on a 4-core host it is saturation. Compare it with the same hour in the baseline window: if DB time doubled while the business did the same work, something got less efficient.

### 2. Load Profile: is the workload the same?

Load Profile gives rates per second and per transaction: DB time, DB CPU, redo size, logical reads, physical reads, executes, parses, hard parses, transactions. Compare against the baseline before anything else.

- Executes per second up 5x with the same transactions: a loop in the application or a new feature.
- Logical reads per execute up sharply: a worse plan somewhere.
- Hard parses per second in the hundreds: literals instead of bind variables, or cursors that cannot be shared.

If the workload itself changed, the problem may be the demand, not the database.

### 3. Top foreground events

The **Top 10 Foreground Events by Total Wait Time** table is the report's centre. Read three columns together: total wait time, average wait, and % DB time. `DB CPU` appears in this list too, which lets you see at once whether the instance is mostly working or mostly waiting.

```text
Event                          Waits  Total Wait Time (sec)  Avg Wait  % DB time  Wait Class
DB CPU                                             17,102              59.5
db file sequential read   14,210,330                6,921   487.07us      24.1  User I/O
enq: TX - row lock content     1,204                1,880      1.56 s       6.5  Application
log file sync                812,433                  612   753.30us       2.1  Commit
```

Here CPU dominates, then single-block reads at a healthy half millisecond each. The lock waits are few but average 1.56 seconds: something is holding row locks for a long time. Two leads, both pointing at SQL and application behaviour, not at storage.

### 4. Time model statistics

This section splits DB time by activity: SQL execute elapsed time, parse time, hard parse time, PL/SQL execution, connection management. If parse time is a large share, the fix is cursor sharing and bind variables. If SQL execute time is 90% or more, go to the SQL sections.

### 5. SQL ordered by ...

The SQL sections are where most investigations end. Read **SQL ordered by Elapsed Time** first, then the section that matches your top event:

| Top event | SQL section to read |
|---|---|
| DB CPU | SQL ordered by CPU Time, then by Gets |
| db file sequential/scattered read, direct path read | SQL ordered by User I/O Wait Time, then by Reads |
| Hard parsing, library cache waits | SQL ordered by Parse Calls, by Version Count, by Sharable Memory |
| High executions with low time each | SQL ordered by Executions |

For each top statement, note elapsed time per execution, gets per execution and the share of DB time. Two or three statements usually account for most of it. Their full text is in the Complete List of SQL Text at the end.

### 6. Segment statistics

Segments by Logical Reads, by Physical Reads, by Row Lock Waits, by ITL Waits and by Buffer Busy Waits tell you which tables and indexes the top SQL and top waits are hitting. A segment at the top of Row Lock Waits matches the `enq: TX` event above. An index at the top of Buffer Busy Waits is often a hot insert point.

### 7. Everything else, only when needed

- **Instance Activity Stats**: raw counters, for confirming a theory (for example `table scans (long tables)` or `parse count (hard)`).
- **IO Stats** by function and file: whether reads are slow everywhere or only on some files.
- **Advisory statistics** (buffer cache, PGA, shared pool, SGA target): predicted gains from more memory. Trust them only when they predict a large change in DB time or physical reads.
- **init.ora Parameters**: what was set when the snapshot ended. Look here when two periods behave differently on the same hardware.

## When the question is "what changed?"

### The compare-periods report

`awrddrpt.sql` compares two snapshot ranges, for example last Tuesday 10:00 to 11:00 and today 10:00 to 11:00. The tuning guide describes it as comparing performance attributes and configuration settings between two periods; it normalizes the statistics by DB time so the periods can differ in length, and orders the differences by size. Its sections include host and system configuration comparison, load profile, top timed events, time model, wait events, SQL statistics and init.ora parameters. It is the fastest way to answer "same work, why slower?".

### Plan changes from DBA_HIST_SQLSTAT

A statement that used to be fast is most often a plan change. AWR keeps per-snapshot statistics for the top SQL by plan hash value, which shows exactly when a new plan appeared and what it cost:

```sql
SELECT s.snap_id,
       TO_CHAR(sn.begin_interval_time, 'YYYY-MM-DD HH24:MI') AS begin_time,
       s.plan_hash_value,
       s.executions_delta                                    AS execs,
       ROUND(s.elapsed_time_delta / NULLIF(s.executions_delta, 0) / 1e3, 1) AS ms_per_exec,
       ROUND(s.buffer_gets_delta  / NULLIF(s.executions_delta, 0))         AS gets_per_exec
FROM   dba_hist_sqlstat  s
JOIN   dba_hist_snapshot sn
       ON  sn.snap_id = s.snap_id
       AND sn.dbid = s.dbid
       AND sn.instance_number = s.instance_number
WHERE  s.sql_id = :sql_id
ORDER  BY s.snap_id;
```

When `plan_hash_value` changes and `ms_per_exec` jumps in the same snapshot, you have your answer. Show both plans from the repository with `DBMS_XPLAN.DISPLAY_WORKLOAD_REPOSITORY`, which replaces the deprecated `DISPLAY_AWR` and also reads imported snapshots:

```sql
SELECT *
FROM   TABLE(DBMS_XPLAN.DISPLAY_WORKLOAD_REPOSITORY(
               sql_id          => :sql_id,
               plan_hash_value => NULL,     -- NULL shows every plan kept for this SQL
               format          => 'TYPICAL'));
```

Then check what happened just before: a statistics gather on the tables involved ([Part 5](/blog/oracle-optimizer-statistics/)), a new or dropped index ([Part 6](/blog/oracle-indexing-strategy/)), or a new histogram ([Part 7](/blog/oracle-histograms/)). If the old plan was good and you need it back today, a SQL plan baseline can pin it while you fix the cause.

## ADDM: let Oracle read it first

The Automatic Database Diagnostic Monitor analyzes each pair of snapshots and writes findings ranked by DB time impact, with recommendations. It is worth a look before you open the report, as long as you treat it as a second opinion: it is good at ranking where time went and less good at knowing your application. Run `@$ORACLE_HOME/rdbms/admin/addmrpt.sql` for a chosen range. ADDM is part of the Diagnostics Pack too.

## Habits worth keeping

- **Save a good report** for each critical workload (month-end, daily batch, peak hour) when things are fine. An AWR baseline (`DBMS_WORKLOAD_REPOSITORY.CREATE_BASELINE`) keeps those snapshots past normal retention.
- **Never tune from ratios** in the Instance Efficiency section alone. They describe the workload; they do not tell you what to fix.
- **Read the per-execution numbers.** "SQL X used 40% of DB time" means something different if it ran once or a million times.
- **Look at the same hour on a good day** before forming a theory.

## Summary

- AWR snapshots hourly and keeps 8 days by default; raise retention to cover a full business cycle.
- Report on the window of the problem; averages hide spikes, so use ASH for anything shorter.
- Read in order: DB time against elapsed, Load Profile, top events, time model, SQL ordered by, segments.
- Use `awrddrpt.sql` and `DBA_HIST_SQLSTAT` to answer "what changed?", and `DISPLAY_WORKLOAD_REPOSITORY` for historical plans.
- Check the Diagnostics Pack license before you use any of it.

Next, Part 5 is about optimizer statistics: what Oracle gathers on its own, what you should gather by hand, and what to leave alone.

Sources: [Managing snapshots](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/managing-snapshots.html) · [Generating AWR reports](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/generating-automatic-workload-repository-reports.html) · [Comparing database performance over time](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/comparing-database-performance-time.html) · [AWR settings](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgdba/awr-settings.html) · [DBMS_XPLAN](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_XPLAN.html) · [DBMS_WORKLOAD_REPOSITORY](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_WORKLOAD_REPOSITORY.html)
