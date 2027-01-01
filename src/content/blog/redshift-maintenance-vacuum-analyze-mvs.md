---
title: 'Redshift maintenance: VACUUM, ANALYZE, materialized views, snapshots and a weekly health check'
description: 'Part 5 of Amazon Redshift for DBAs. What automatic vacuum, sort and analyze already do and how to tell whether they keep up, when to run VACUUM and ANALYZE by hand, materialized views with incremental and automatic refresh and automatic query rewrite, snapshot and restore basics, and a weekly health-check query set.'
pubDate: 2026-12-31
tags: ['redshift', 'cloud']
---

Most OLTP DBAs arrive with a maintenance calendar: statistics jobs, index rebuilds, a vacuum schedule, backup checks. Ported to Redshift as is, that calendar does harm. A nightly `VACUUM` of the whole database is the default `VACUUM FULL` of every table, and Redshift already runs vacuum delete, table sort and analyze in the background. The DBA's job shifts from running maintenance to checking that the automatic maintenance keeps up, and stepping in for the few tables where it doesn't.

The earlier parts covered the architecture ([Part 1](/blog/redshift-architecture-for-dbas/)), keys ([Part 2](/blog/redshift-distribution-sort-keys/)), loading ([Part 3](/blog/redshift-loading-copy-unload/)) and query tuning ([Part 4](/blog/redshift-query-tuning-explain/)). This part covers what keeps a warehouse healthy after go-live: vacuum and analyze, materialized views, snapshots, and a weekly check that ties the series together. If you know PostgreSQL's autovacuum ([the PostgreSQL VACUUM article](/blog/postgres-vacuum-autovacuum/)), the motive is similar but the mechanics are not: here "vacuum" also means "re-sort", and the default `VACUUM` does both.

## Why tables degrade

Three things happen to a Redshift table as it is loaded and changed:

- **Deleted rows stay on disk.** A `DELETE` marks rows for deletion but doesn't remove them, and an `UPDATE` is implemented as a delete plus an insert. Scans still read the dead rows' blocks until a vacuum delete removes them.
- **New rows land in an unsorted region.** Rows loaded into a table that already has data are not merged into the sorted order. The larger the unsorted region, the less the block min/max metadata can skip.
- **Statistics go stale.** The planner's row estimates drift as data changes, and bad estimates lead to bad join orders and broadcast decisions.

## What Redshift does automatically

| Task | What happens | Documented behaviour |
|---|---|---|
| Vacuum delete | Reclaims space from deleted rows | Runs in the background "based on the number of deleted rows", during periods of reduced load, pausing under high load |
| Table sort | Sorts the unsorted region | Started automatically "depending on the load on the system" |
| Analyze | Updates statistics | On by default; skips tables where fewer rows changed than `analyze_threshold_percent` (default 10) |
| Table optimization | Changes AUTO distribution and sort keys | Covered in [Part 2](/blog/redshift-distribution-sort-keys/) |

Automatic vacuum pauses when a user runs DDL, such as `ALTER TABLE`, that needs an exclusive lock on the table it is working on, and during periods of high load. A cluster that is busy around the clock, or a table under constant DDL, can therefore fall behind. On provisioned clusters, automatic analyze can be switched off with the `auto_analyze` parameter; leave it on.

## Checking whether it keeps up

`SVV_TABLE_INFO` has the current state:

```sql
SELECT "schema", "table",
       size                              AS size_mb,
       tbl_rows - estimated_visible_rows AS deleted_rows_on_disk,
       unsorted,
       vacuum_sort_benefit,
       stats_off
FROM   svv_table_info
WHERE  size > 1000
ORDER  BY vacuum_sort_benefit DESC NULLS LAST, unsorted DESC
LIMIT  25;
```

- `tbl_rows` includes rows marked for deletion and not yet vacuumed; `estimated_visible_rows` does not. A large difference on a big table means vacuum delete is behind.
- `unsorted` is the percent of rows out of sort order, and `vacuum_sort_benefit` the estimated maximum improvement in scan performance from a vacuum sort. The docs' example shows why to prefer the second: a table 86 percent unsorted with a benefit of 5 percent (rarely scanned), and one 45 percent unsorted with a benefit of 67 percent (scanned heavily). Only the second is worth a manual vacuum.
- `stats_off` runs from 0 (current) to 100 (stale).

`SYS_VACUUM_HISTORY` shows what vacuums ran, automatic or manual, on both provisioned and Serverless:

```sql
SELECT trim(schema_name) || '.' || trim(table_name) AS table_name,
       trim(vacuum_type)                AS vacuum_type,
       is_automatic,
       count(*)                         AS runs,
       sum(reclaimed_rows)              AS reclaimed_rows,
       round(sum(duration) / 6e7, 1)    AS minutes
FROM   sys_vacuum_history
WHERE  start_time > dateadd(day, -7, getdate())
AND    end_time IS NOT NULL
GROUP  BY 1, 2, 3
ORDER  BY minutes DESC
LIMIT  30;
```

`vacuum_type` is `Delete`, `Sort`, `Reindex`, `Recluster` or `Full`, and `is_automatic` is true for background vacuums. A large table with a high `unsorted` value and no automatic sort runs in a week is a table the background process is not reaching. `status` shows a vacuum's current phase, including `Failed` and `Skipped`.

## Running VACUUM by hand

```
VACUUM [ FULL | SORT ONLY | DELETE ONLY | REINDEX | RECLUSTER ]
[ [ table_name ] [ TO threshold PERCENT ] [ BOOST ] [ FORCE ] ]
```

| Command | Use it when |
|---|---|
| `VACUUM table` | Default `FULL`: reclaim deleted rows and sort. After a large `DELETE` or `MERGE` on a table queried in a tight window |
| `VACUUM SORT ONLY table` | High `vacuum_sort_benefit`, few deleted rows |
| `VACUUM DELETE ONLY table` | Rarely: the docs say the automatic delete-only vacuum means "you rarely, if ever, need to run" it |
| `VACUUM RECLUSTER table` | Sort only the unsorted portions, leaving what automatic sort already did; not for interleaved or `ALL` tables |
| `VACUUM REINDEX table` | Interleaved sort keys only; slower than `FULL` |
| `... TO 99 PERCENT` | By default the sort phase is skipped if a table is more than 95 percent sorted; raise the threshold when you need it fully sorted |
| `... BOOST` | Use more memory and disk to finish faster, at the cost of concurrent work; on Serverless, only at 8 RPUs and above |

For example, after a month-end purge on a table that reports read the next morning:

```sql
VACUUM sales.orders TO 99 PERCENT;
ANALYZE sales.orders;
```

Rules that bite:

- `VACUUM` can't run inside a transaction block.
- Several vacuums can run at once in different sessions, but two can't work on the same table. `ALTER DISTKEY`, `ALTER DISTSTYLE` and `ALTER SORTKEY` also can't run on a table while it is being vacuumed ([Part 2](/blog/redshift-distribution-sort-keys/)).
- Writes continue during a vacuum, but the docs don't recommend them, and a vacuum might not start if a load is already running.
- Without the needed table permissions, `VACUUM` "completes successfully but has no effect." Run it as the owner or a user with the VACUUM privilege.
- Vacuum one table at a time, not the whole database, and outside the busiest hours: it is I/O heavy and slows concurrent queries.
- `VACUUM ... FORCE` removes deleted rows even when materialized views on the table have not been refreshed, which forces those views into a full recompute later.

When a table is mostly unsorted, a deep copy (create, insert, rename) is often faster than a vacuum, because "a deep copy recreates and repopulates a table by using a bulk insert, which automatically sorts the table." [Part 2](/blog/redshift-distribution-sort-keys/) shows the pattern.

## ANALYZE

```
ANALYZE [ VERBOSE ] [ table_name [ ( column_name [, ...] ) ] ] [ PREDICATE COLUMNS | ALL COLUMNS ]
```

COPY analyzes a table when it loads into an empty table, and `CREATE TABLE AS`, `CREATE TEMP TABLE AS` and `SELECT INTO` analyze the tables they create. Automatic analyze handles the rest in the background. Run it yourself when a load has significantly changed the size of a non-empty table and queries run straight after, or at the end of a load cycle for the tables it touched.

`PREDICATE COLUMNS` limits the work to columns used in joins, filters and `GROUP BY` (plus distribution and sort key columns), and falls back to all columns if none is marked yet:

```sql
ANALYZE sales.orders PREDICATE COLUMNS;
```

`ANALYZE` skips a table whose changed rows are below `analyze_threshold_percent`. To force it for a session, lower the threshold first; 0 analyzes even unchanged tables:

```sql
SET analyze_threshold_percent TO 0.01;
ANALYZE sales.orders PREDICATE COLUMNS;
```

`SYS_ANALYZE_HISTORY` records each run with `is_automatic` (`t` or `f`), `status` (`Full`, `Skipped` or `PredicateColumn`), `rows`, `modified_rows` and `last_analyze_time`:

```sql
SELECT trim(table_name)  AS table_name,
       max(end_time)     AS last_analyze,
       sum(CASE WHEN is_automatic = 't' THEN 1 ELSE 0 END) AS auto_runs,
       sum(CASE WHEN is_automatic = 'f' THEN 1 ELSE 0 END) AS manual_runs
FROM   sys_analyze_history
WHERE  start_time > dateadd(day, -7, getdate())
GROUP  BY 1
ORDER  BY last_analyze;
```

Tables with a high `stats_off` in `SVV_TABLE_INFO` and no recent runs here are the ones to analyze by hand.

## Materialized views

A materialized view stores a query's result as a table, with its own distribution and sort keys. In a warehouse it is the usual way to precompute dashboard aggregates or the joins that zero-ETL data needs ([Part 3](/blog/redshift-loading-copy-unload/)).

```sql
CREATE MATERIALIZED VIEW sales.daily_region_sales
DISTSTYLE ALL
AUTO REFRESH YES
AS
SELECT trunc(o.order_ts) AS order_date,
       c.region,
       count(*)          AS orders,
       sum(o.amount)     AS revenue
FROM   sales.orders o
JOIN   sales.customers c ON c.customer_id = o.customer_id
GROUP  BY 1, 2;
```

### Incremental or full refresh

Redshift chooses the refresh method from the view's SQL. An **incremental** refresh applies only the changes since the last refresh; a **full** refresh reruns the whole query. Incremental refresh works for `SELECT`, `FROM`, inner joins, `WHERE`, `GROUP BY` and `HAVING`, with aggregates such as `SUM`, `MIN`, `MAX`, `AVG` and `COUNT` and most immutable functions. These force a full refresh:

- Outer joins; `UNION`, `INTERSECT`, `EXCEPT` and `MINUS`
- `MEDIAN`, `PERCENTILE_CONT`, `LISTAGG`, `STDDEV_SAMP`, `STDDEV_POP` and the approximate and bitwise aggregates
- `DISTINCT` aggregates, window functions and subqueries

A view that could be incremental is also fully recomputed after a base-table `VACUUM ... FORCE` while it was stale, or when it has not been refreshed for a long time. Design the view to stay incremental: it is the difference between a refresh of seconds and one that rescans the fact table.

### Automatic and manual refresh

With `AUTO REFRESH YES`, Redshift refreshes the view once per interval if it is stale. The interval can be 60 to 86,400 seconds (`AUTO REFRESH YES INTERVAL 600`); without one, the cluster-wide default applies, 300 seconds unless changed with `ALTER SYSTEM SET default_mv_auto_refresh_interval`. Auto refresh queries run at normal user priority. Only one auto refresh runs at a time per view, so an interval shorter than the refresh time means the view may never catch up.

`AUTO REFRESH YES` is not allowed when the view uses mutable functions or external schemas, and the `CREATE MATERIALIZED VIEW` page says it is not allowed for a view defined on another materialized view. Refresh nested views by hand, from the top, with `CASCADE`, which refreshes the whole chain in one transaction:

```sql
REFRESH MATERIALIZED VIEW sales.region_rollup CASCADE;
```

Check state and staleness in `SVV_MV_INFO`:

```sql
SELECT trim(schema_name) AS schema_name, trim(name) AS mv_name,
       is_stale, state, autorefresh, autorefresh_interval, autorewrite
FROM   svv_mv_info
ORDER  BY is_stale DESC, state DESC;
```

`is_stale = 't'` means base tables changed since the last refresh (`u` means unknown, for example on external tables). `state` is `1` for incremental, `0` for full recompute, and 101 to 105 for a view that can't be refreshed at all because a column was dropped, retyped or renamed, or a table or schema renamed. The 10x codes need a `DROP` and `CREATE`; they don't fix themselves.

`SYS_MV_REFRESH_HISTORY` shows each refresh, manual or automatic, with `refresh_type`, `status` and `duration` in microseconds:

```sql
SELECT trim(mv_name) AS mv_name, trim(refresh_type) AS refresh_type,
       start_time, round(duration / 1e6, 1) AS seconds, trim(status) AS status
FROM   sys_mv_refresh_history
WHERE  start_time > dateadd(day, -1, getdate())
ORDER  BY start_time DESC;
```

A status such as "Refresh successfully recomputed MV from scratch" on a view you expected to be incremental tells you to revisit its SQL.

### Automatic query rewrite

Redshift can rewrite queries against the base tables to read an eligible materialized view instead, so dashboards get faster without changing their SQL. It uses only views that are up to date, so results stay current. Eligible views can't contain outer joins, subqueries, set operations, `DISTINCT` or `HAVING`, window functions, aggregates other than `SUM`, `COUNT`, `MIN`, `MAX` and `AVG`, external or shared tables, or other materialized views. `autorewrite = 't'` in `SVV_MV_INFO` marks an eligible view.

To see whether a query was rewritten, run `EXPLAIN` on it: a rewritten plan scans an internal table named like `mv_tbl__<view name>__0` instead of the base tables. `SET mv_enable_aqmv_for_session TO false;` turns rewriting off for a session, which is useful when you compare timings. One security note from the docs: rewrite can answer a user's query on a base table from a view they have SELECT on, even when they lack SELECT on the base table, so grant materialized views with the same care as tables.

## Snapshots and restore basics

| | Provisioned (RA3, RG) | Serverless |
|---|---|---|
| Automatic backups | Automated snapshots, about every eight hours or every 5 GB per node of changes, whichever comes first (at least 15 minutes apart); can't be disabled | Recovery points every 30 minutes or every 5 GB of changes per node, whichever comes first |
| Retention | Default one day, settable 1 to 35 days | Recovery points kept 24 hours |
| Manual | Manual snapshots; retained indefinitely by default | Manual snapshots |
| Single table | `restore-table-from-cluster-snapshot` | Restore a table from a snapshot or a recovery point |

Snapshots are incremental and stored by Redshift in S3. System tables are not included, so copy out any monitoring history you want to keep. `BACKUP NO` on a table has no effect on RA3, RG or Serverless: the table is always backed up and restored.

Take a manual snapshot before risky changes such as a large key change or a deep copy:

```bash
# Provisioned; retention in days, -1 (the default) keeps it until you delete it
aws redshift create-cluster-snapshot \
  --cluster-identifier analytics-prod \
  --snapshot-identifier pre-orders-rekey-2026-12-31 \
  --manual-snapshot-retention-period 30

# Serverless
aws redshift-serverless create-snapshot \
  --namespace-name analytics \
  --snapshot-name pre-orders-rekey-2026-12-31
```

Restoring a whole provisioned snapshot creates a **new** cluster, available for queries before all data is loaded. More often you need one table back, under a new name, which you then compare with or swap for the damaged one:

```bash
aws redshift restore-table-from-cluster-snapshot \
  --cluster-identifier analytics-prod \
  --snapshot-identifier pre-orders-rekey-2026-12-31 \
  --source-database-name dev \
  --source-schema-name sales \
  --source-table-name orders \
  --new-table-name orders_restored

aws redshift describe-table-restore-status --cluster-identifier analytics-prod
```

Table restore has limits: one table at a time, the new name can't already exist, views and grants on the original are not recreated, foreign keys are not inherited, and on provisioned clusters it works only into the same running cluster and not from snapshots taken before a resize (except an elastic resize that kept the node type). On Serverless, `aws redshift-serverless restore-table-from-snapshot` does the same with `--namespace-name`, `--workgroup-name`, `--snapshot-name`, `--source-database-name`, `--source-table-name` and `--new-table-name`. Practise a table restore once before you need it.

## A weekly health check

Run these as a superuser (several views show only your own rows otherwise), and save the results to a table if you want trends. Each comes from an earlier section or part.

```sql
-- 1. Table health: size, deleted rows, sort, statistics, skew
SELECT "schema", "table", size AS size_mb,
       tbl_rows - estimated_visible_rows AS deleted_rows_on_disk,
       unsorted, vacuum_sort_benefit, stats_off, skew_rows, diststyle, sortkey1
FROM   svv_table_info
WHERE  size > 1000
AND   (unsorted > 20 OR stats_off > 10 OR skew_rows > 4
       OR vacuum_sort_benefit > 20 OR tbl_rows > estimated_visible_rows * 1.2)
ORDER  BY size DESC;

-- 2. Did automatic maintenance run on the big tables?
SELECT trim(schema_name) || '.' || trim(table_name) AS table_name,
       trim(vacuum_type) AS vacuum_type, is_automatic, count(*) AS runs
FROM   sys_vacuum_history
WHERE  start_time > dateadd(day, -7, getdate())
GROUP  BY 1, 2, 3
ORDER  BY 1;

-- 3. Materialized views that are stale, broken or recomputing
SELECT trim(schema_name) AS schema_name, trim(name) AS mv_name, is_stale, state, autorefresh
FROM   svv_mv_info
WHERE  is_stale = 't' OR state <> 1;

-- 4. Loads that failed or rejected rows
SELECT trim(table_name) AS table_name, status, count(*) AS loads, sum(error_count) AS errors
FROM   sys_load_history
WHERE  start_time > dateadd(day, -7, getdate())
AND   (status <> 'completed' OR error_count > 0)
GROUP  BY 1, 2;

-- 5. Top query shapes by total time, with queueing
SELECT generic_query_hash, count(*) AS runs,
       round(sum(elapsed_time) / 1e6, 1) AS total_s,
       round(sum(queue_time)   / 1e6, 1) AS queue_s,
       max(left(trim(query_text), 60))   AS sample_text
FROM   sys_query_history
WHERE  start_time > dateadd(day, -7, getdate())
AND    status = 'success'
GROUP  BY 1
ORDER  BY sum(elapsed_time) DESC
LIMIT  15;

-- 6. Design recommendations waiting
SELECT type, table_id, ddl, auto_eligible
FROM   svv_alter_table_recommendations;

-- 7. Serverless only: RPU-hours per day
SELECT trunc(start_time) AS day, round(sum(charged_seconds) / 3600.0, 1) AS rpu_hours
FROM   sys_serverless_usage
WHERE  start_time > dateadd(day, -7, getdate())
GROUP  BY 1
ORDER  BY 1;
```

How to act on each:

1. Deleted rows or a high `vacuum_sort_benefit` on a table that matters: a manual vacuum of that table in a quiet window. High `stats_off`: `ANALYZE ... PREDICATE COLUMNS`. Skew: [Part 2](/blog/redshift-distribution-sort-keys/).
2. Big, busy tables with no automatic runs: the cluster may be too busy for background work; schedule manual vacuums or look at capacity.
3. `state` 101 to 105: recreate the view. Many stale views with auto refresh on: check refresh durations against intervals.
4. Read `SYS_LOAD_ERROR_DETAIL` for the failing feeds ([Part 3](/blog/redshift-loading-copy-unload/)).
5. New entries or growing totals: start the method in [Part 4](/blog/redshift-query-tuning-explain/).
6. Apply, or record why you won't, the recommendations for your largest tables.
7. A step change in RPU-hours: match the day against query 5.

The thresholds in query 1 are starting points (the 20 percent unsorted and the skew of 4 echo the docs' own table-design check); tune them to your warehouse once you have a few weeks of results.

## Summary

- Redshift runs vacuum delete, table sort and analyze in the background; check that they keep up with `SVV_TABLE_INFO`, `SYS_VACUUM_HISTORY` and `SYS_ANALYZE_HISTORY` rather than scheduling blanket jobs.
- Vacuum by hand only for specific tables: after big deletes or merges, or when `vacuum_sort_benefit` is high, outside transaction blocks and one table at a time.
- Keep materialized views incremental, use `AUTO REFRESH` with an interval longer than the refresh takes, refresh nested views with `CASCADE`, and watch `SVV_MV_INFO` for stale or broken views.
- Automated snapshots or recovery points can't be relied on beyond their retention; take manual snapshots before risky changes and practise a single-table restore.
- A short weekly query set over the SYS and SVV views covers table health, maintenance, views, loads, workload and cost on both provisioned and Serverless.

That completes the series: from architecture to a warehouse you can keep healthy week after week.

Sources: [VACUUM](https://docs.aws.amazon.com/redshift/latest/dg/r_VACUUM_command.html) · [Vacuuming tables](https://docs.aws.amazon.com/redshift/latest/dg/t_Reclaiming_storage_space202.html) · [SYS_VACUUM_HISTORY](https://docs.aws.amazon.com/redshift/latest/dg/SYS_VACUUM_HISTORY.html) · [Analyzing tables](https://docs.aws.amazon.com/redshift/latest/dg/t_Analyzing_tables.html) · [ANALYZE](https://docs.aws.amazon.com/redshift/latest/dg/r_ANALYZE.html) · [SYS_ANALYZE_HISTORY](https://docs.aws.amazon.com/redshift/latest/dg/SYS_ANALYZE_HISTORY.html) · [SVV_TABLE_INFO](https://docs.aws.amazon.com/redshift/latest/dg/r_SVV_TABLE_INFO.html) · [Performing a deep copy](https://docs.aws.amazon.com/redshift/latest/dg/performing-a-deep-copy.html) · [CREATE MATERIALIZED VIEW](https://docs.aws.amazon.com/redshift/latest/dg/materialized-view-create-sql-command.html) · [Refreshing a materialized view](https://docs.aws.amazon.com/redshift/latest/dg/materialized-view-refresh.html) · [Automatic query rewriting](https://docs.aws.amazon.com/redshift/latest/dg/materialized-view-auto-rewrite.html) · [SVV_MV_INFO](https://docs.aws.amazon.com/redshift/latest/dg/r_SVV_MV_INFO.html) · [SYS_MV_REFRESH_HISTORY](https://docs.aws.amazon.com/redshift/latest/dg/SYS_MV_REFRESH_HISTORY.html) · [Snapshots and backups](https://docs.aws.amazon.com/redshift/latest/mgmt/working-with-snapshots.html) · [Serverless snapshots and recovery points](https://docs.aws.amazon.com/redshift/latest/mgmt/serverless-snapshots-recovery-points.html) · [Restoring a table from a snapshot](https://docs.aws.amazon.com/redshift/latest/mgmt/working-with-snapshot-restore-table-from-snapshot.html) · [Restoring a table (Serverless)](https://docs.aws.amazon.com/redshift/latest/mgmt/serverless-table-restore.html) · [create-cluster-snapshot](https://docs.aws.amazon.com/cli/latest/reference/redshift/create-cluster-snapshot.html) · [create-snapshot (Serverless)](https://docs.aws.amazon.com/cli/latest/reference/redshift-serverless/create-snapshot.html) · [restore-table-from-snapshot (Serverless)](https://docs.aws.amazon.com/cli/latest/reference/redshift-serverless/restore-table-from-snapshot.html) · [Compute capacity for Redshift Serverless](https://docs.aws.amazon.com/redshift/latest/mgmt/serverless-capacity.html)
