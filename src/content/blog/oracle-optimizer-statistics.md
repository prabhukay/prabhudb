---
title: 'Optimizer statistics in Oracle: what to gather, and what to leave alone'
description: 'Part 5 of Oracle Database performance, from first look to materialized views. What the automatic statistics job already does, the cases where you should gather by hand (bulk loads, partitions, correlated columns, dictionary and fixed objects, volatile tables), the habits that cause plan changes, and how to test and roll back statistics safely.'
pubDate: 2026-12-21
tags: ['oracle', 'sql-tuning']
---

In [Part 2](/blog/oracle-performance-investigation/) the root of the bad plan was one line where the optimizer estimated 3 rows and got 61,042. The optimizer builds its estimates from statistics, so the most common fix for a bad plan is better statistics, and the most common cause of a sudden plan change is new statistics. Both are true, which is why this topic deserves care.

This part is about what Oracle already does for you, what you should add, and what is better left alone.

> **What was tested.** I wrote this from Oracle's public documentation for Oracle AI Database 26ai (the SQL Tuning Guide and the `DBMS_STATS` reference). The calls were not run against a database for this article, so try them on a test system first. Some features below are limited to Exadata or to certain editions; the text names them. These are independent notes, not official Oracle material.

## What the optimizer uses

| Statistics | What they hold | Where to see them |
|---|---|---|
| Table | Rows, blocks, average row length | `DBA_TAB_STATISTICS` |
| Column | Distinct values (NDV), nulls, low and high value, histogram | `DBA_TAB_COL_STATISTICS`, `DBA_TAB_HISTOGRAMS` |
| Index | Levels, leaf blocks, distinct keys, clustering factor | `DBA_IND_STATISTICS` |
| Extended | Column groups and expressions | `DBA_STAT_EXTENSIONS` |
| System | CPU speed and I/O characteristics | `SYS.AUX_STATS$` |
| Dictionary and fixed objects | The same, for `SYS` tables and the `X$` tables behind `V$` views | `DBA_TAB_STATISTICS` with owner `SYS` |

Everything the optimizer estimates, from rows per predicate to join sizes to the cost of an index range scan, is arithmetic on these numbers. A wrong number in, a wrong plan out.

## What Oracle already does

**The automatic statistics job.** Oracle runs optimizer statistics collection in the predefined maintenance windows, one per day of the week. It gathers for objects whose statistics are missing or stale, and prioritizes the ones with no statistics or very old ones so the most important work finishes before the window closes. The SQL Tuning Guide says Oracle strongly recommends not disabling it.

**Staleness.** A monitored table whose rows have changed by more than 10% since the last gather is considered stale (the `STALE_PERCENT` preference, default 10). See it per object:

```sql
SELECT owner, table_name, partition_name, num_rows, last_analyzed, stale_stats
FROM   dba_tab_statistics
WHERE  owner = 'SALES'
AND    (stale_stats = 'YES' OR last_analyzed IS NULL)
ORDER  BY last_analyzed NULLS FIRST;
```

**Sampling.** The default `ESTIMATE_PERCENT` is `DBMS_STATS.AUTO_SAMPLE_SIZE`, which the guide recommends. It reads every row with a hash-based algorithm that gets NDV close to exact at about the cost of a sample, and it is required for incremental statistics, concurrent gathering and the newer histogram types.

**Histograms where they were needed.** With the default `METHOD_OPT` of `SIZE AUTO`, the database records which columns appear in predicates and creates histograms only where there is usage and skew. [Part 7](/blog/oracle-histograms/) covers this in detail.

**Online statistics during bulk loads.** A `CREATE TABLE AS SELECT` or a direct-path `INSERT /*+ APPEND */ ... SELECT` into an **empty** table or partition gathers table and basic column statistics as it loads. It does not create histograms.

For most tables, most of the time, this is enough. The job knows more about your workload than a script written five years ago.

## What you should gather by hand

### After a bulk load, before the queries run

ETL jobs often load a table and query it minutes later, long before the nightly window. If the load went into an empty table by direct path, the basic statistics are there already; follow it with a `GATHER AUTO` so histograms are added where needed without regathering what the load collected:

```sql
EXEC DBMS_STATS.GATHER_TABLE_STATS('SALES', 'ORDERS_STAGE', options => 'GATHER AUTO');
```

If the load was conventional, or into a table that already had rows, gather in full at the end of the load step. A staging table that is truncated and reloaded daily is the classic source of "the plan was fine until the job ran early".

### Partitioned tables: incremental statistics

Global statistics on a large partitioned table are expensive to gather because NDV cannot be added up across partitions. Incremental statistics keep a synopsis per partition and merge them, so only changed partitions are scanned:

```sql
EXEC DBMS_STATS.SET_TABLE_PREFS('SALES', 'ORDERS', 'INCREMENTAL', 'TRUE');
```

It works only with `PUBLISH` true, `ESTIMATE_PERCENT` at `AUTO_SAMPLE_SIZE` and `GRANULARITY` at `AUTO`, which are the defaults. Gather a new partition as soon as it is loaded, especially "today's" partition: a query for today's data against a partition with no statistics, or with a high value from yesterday, is a common bad-estimate trap.

### Correlated columns: column groups

The optimizer assumes predicates are independent. For `WHERE country = 'US' AND state = 'CA'` it multiplies the two selectivities, and since every California row is also a US row, it underestimates. A column group tells it the combined NDV:

```sql
SELECT DBMS_STATS.CREATE_EXTENDED_STATS('SALES', 'CUSTOMERS', '(COUNTRY, STATE)') FROM dual;
EXEC DBMS_STATS.GATHER_TABLE_STATS('SALES', 'CUSTOMERS');
```

The database can find candidates for you: it monitors column groups used together in predicates, and if the `AUTO_STAT_EXTENSIONS` preference is `ON` (the default is `OFF`) it creates them at the next gather. `DBMS_STATS.SEED_COL_USAGE` records column usage from a SQL tuning set or a monitoring period, and `DBMS_STATS.REPORT_COL_USAGE` shows what was recorded. Add column groups deliberately: each one is a hidden virtual column on the table.

### Dictionary and fixed objects

Slow data dictionary queries (and slow tools that run them) often come from missing or stale `SYS` statistics. The automatic job covers the dictionary, but gather by hand after large schema changes or an upgrade:

```sql
EXEC DBMS_STATS.GATHER_DICTIONARY_STATS;
```

Fixed objects are the `X$` tables behind `V$` views. The guide recommends gathering them while the database has **representative activity**, not on an idle instance, and again after significant changes to the workload or configuration:

```sql
EXEC DBMS_STATS.GATHER_FIXED_OBJECTS_STATS;   -- needs SYSDBA or ANALYZE ANY DICTIONARY
```

### Volatile tables

A queue or work table that swings between empty and a million rows during the day has no single right set of statistics. The guide gives two approaches:

1. **Delete and lock** the statistics, so the optimizer samples the table at parse time with dynamic statistics:
   ```sql
   EXEC DBMS_STATS.DELETE_TABLE_STATS('APP', 'WORK_QUEUE');
   EXEC DBMS_STATS.LOCK_TABLE_STATS('APP', 'WORK_QUEUE');
   ```
2. **Gather while the table is at its typical size, then lock** them, so every gather after that leaves them alone.

The first adapts to each parse; the second gives stable plans. Choose by which matters more for that table.

## What to leave alone

- **Do not disable the automatic job** to replace it with a home-grown script. If a script is needed for a few tables, set preferences on those tables and let the job do the rest.
- **Do not set a fixed small `ESTIMATE_PERCENT`** such as 10 to save time. It loses the accuracy of the hash-based algorithm, prevents incremental statistics, and, as Part 7 explains, makes Oracle build the older height-balanced histograms instead of hybrid or top-frequency ones.
- **Do not force histograms on every column** with `FOR ALL COLUMNS SIZE 254`. Histograms on unique or uniformly distributed columns add gather time and can destabilize plans that use bind variables.
- **Do not gather system statistics** without a reason. The guide says that unless there is a good reason to gather manually, Oracle recommends the defaults. New hardware is a reason; a slow query is not.
- **Do not use `ANALYZE` for optimizer statistics.** `DBMS_STATS` is the supported interface. `ANALYZE ... VALIDATE STRUCTURE` is still fine for checking corruption.
- **Do not gather on a busy production table in the middle of the day** without a way back. Every plan on that table may change at the next hard parse.

## Gathering safely

Use preferences instead of parameters in scripts, so the automatic job and your manual calls behave the same:

```sql
EXEC DBMS_STATS.SET_TABLE_PREFS('SALES', 'ORDERS', 'STALE_PERCENT', '5');
SELECT DBMS_STATS.GET_PREFS('STALE_PERCENT', 'SALES', 'ORDERS') FROM dual;
```

Test new statistics before the optimizer uses them with **pending statistics**. With `PUBLISH` set to `FALSE`, a gather stores the statistics in a private area that the optimizer ignores unless `optimizer_use_pending_statistics` is `TRUE` in your session:

```sql
EXEC DBMS_STATS.SET_TABLE_PREFS('SALES', 'ORDERS', 'PUBLISH', 'FALSE');
EXEC DBMS_STATS.GATHER_TABLE_STATS('SALES', 'ORDERS');

ALTER SESSION SET optimizer_use_pending_statistics = TRUE;
-- run the important queries and compare plans and timings

EXEC DBMS_STATS.PUBLISH_PENDING_STATS('SALES', 'ORDERS');   -- or DELETE_PENDING_STATS
EXEC DBMS_STATS.SET_TABLE_PREFS('SALES', 'ORDERS', 'PUBLISH', 'TRUE');
```

Roll back when new statistics caused a regression. Oracle saves old statistics automatically whenever they change, for the history retention period (`DBMS_STATS.GET_STATS_HISTORY_RETENTION` shows it):

```sql
-- What changed between yesterday and now?
SELECT * FROM TABLE(DBMS_STATS.DIFF_TABLE_STATS_IN_HISTORY(
         ownname      => 'SALES',
         tabname      => 'ORDERS',
         time1        => SYSTIMESTAMP - INTERVAL '1' DAY,
         time2        => SYSTIMESTAMP,
         pctthreshold => 10));

-- Put yesterday's back
EXEC DBMS_STATS.RESTORE_TABLE_STATS('SALES', 'ORDERS', SYSTIMESTAMP - INTERVAL '1' DAY);
```

Restoring is a quick fix. Afterwards find out why the new statistics produced a worse plan; the answer is usually a histogram, a column group, or a gather that ran at the wrong moment in a load cycle.

## Features that depend on the platform

Two newer features help with fast-changing data, but Oracle's 26ai licensing manual lists them as available only on Exadata (Enterprise Edition on Exadata and Exadata Database Service), not on other Enterprise Edition or Base Database Service deployments:

- **High-frequency automatic statistics collection**, a lightweight task that gathers stale statistics every 15 minutes by default (`AUTO_TASK_STATUS` and `AUTO_TASK_INTERVAL` global preferences).
- **Real-time statistics**, which record essential values such as the new maximum of a column during conventional DML, when `optimizer_real_time_statistics` is `TRUE` (default `FALSE`). They show as `STATS_ON_CONVENTIONAL_DML` in the `NOTES` column.

Check the licensing manual for your platform before planning around them.

## Summary

- Let the automatic job run; it gathers missing and stale (over 10% changed) statistics with `AUTO_SAMPLE_SIZE`.
- Gather by hand after bulk loads, for new partitions (with incremental statistics), for correlated columns (column groups), for the dictionary after big changes, and for fixed objects under representative load.
- Delete and lock, or gather and lock, statistics on volatile tables.
- Avoid fixed small sample sizes, histograms on every column, manual system statistics and `ANALYZE`.
- Use pending statistics to test, and `RESTORE_TABLE_STATS` to roll back.

Next, Part 6 is about indexing: why "index every column" fails, which columns deserve an index, and how to test one safely.

Sources: [Gathering optimizer statistics](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgsql/gathering-optimizer-statistics.html) · [Optimizer statistics concepts](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgsql/optimizer-statistics-concepts.html) · [Controlling the use of optimizer statistics](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgsql/controlling-the-use-of-optimizer-statistics.html) · [DBMS_STATS](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_STATS.html) · [Licensing information](https://docs.oracle.com/en/database/oracle/oracle-database/26/dblic/Licensing-Information.html)
