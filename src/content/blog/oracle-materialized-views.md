---
title: 'Materialized views for Oracle performance: fast refresh, query rewrite and real-time MVs'
description: 'Part 8 of Oracle Database performance, from first look to materialized views. When precomputing a join or aggregate beats tuning the query, how to build a fast-refreshable materialized view with the right logs and columns, how to check it with EXPLAIN_MVIEW and EXPLAIN_REWRITE, choosing a refresh mode, and real-time materialized views for fresh answers from a stale summary.'
pubDate: 2026-12-21
tags: ['oracle', 'sql-tuning']
---

Some queries are slow because they do a lot of work, not because the plan is wrong. A dashboard that sums two years of sales by product and month reads two years of sales every time someone opens it. The plan can be perfect and the indexes ideal, and it will still read hundreds of millions of rows. The fix is to do the work once and store the answer.

That is what a **materialized view** is: a query whose result is stored as a table and kept up to date. With **query rewrite**, the optimizer uses it automatically for queries that never mention it. This final part covers when that is the right tool and how to build one that refreshes cheaply.

> **What was tested.** I wrote this from Oracle's public documentation for Oracle AI Database 26ai (the Data Warehousing Guide and the SQL and PL/SQL references). Nothing was run against a database for this article, so build and test on a copy first. These are independent notes, not official Oracle material.

## When a materialized view is the right fix

Use one when all of these are true:

- The expensive part is a **join or aggregation** over a lot of data, repeated by many queries or many users.
- The result is **much smaller** than the data it summarizes.
- Answers that are **slightly stale** are acceptable, or the refresh can keep up with changes (see refresh modes below).

The Data Warehousing Guide's advice on design is worth repeating: create materialized views that satisfy the largest number of queries. Twenty slow report queries can often be served by five or six well-chosen summaries, because rewrite can roll a monthly summary up to quarters and years.

Consider the alternatives first. A query that returns few rows from a large table needs an index ([Part 6](/blog/oracle-indexing-strategy/)). A statement with a bad plan needs better estimates ([Parts 5](/blog/oracle-optimizer-statistics/) and [7](/blog/oracle-histograms/)). A materialized view adds storage, refresh work and something else to monitor, so it should earn its place.

## A summary that can fast refresh

A complete refresh reruns the whole query. A **fast refresh** applies only the changes since the last refresh, recorded in materialized view logs on the base tables. For an aggregate summary, fast refresh after any kind of DML has specific requirements, listed in the guide:

- A materialized view log on every base table, with `ROWID`, `SEQUENCE` for mixed inserts, updates and deletes, the referenced columns, and `INCLUDING NEW VALUES`.
- `COUNT(*)` in the select list. Without it, you may be limited to fast refresh after inserts only.
- `COUNT(expr)` alongside every `SUM(expr)`, and `COUNT(expr)` (and preferably `SUM(expr)`) alongside `AVG(expr)`.
- All `GROUP BY` columns in the select list.
- `MIN` and `MAX` limit fast refresh to inserts and direct loads.

```sql
CREATE MATERIALIZED VIEW LOG ON sales
  WITH ROWID, SEQUENCE (prod_id, time_id, quantity_sold, amount_sold)
  INCLUDING NEW VALUES;

CREATE MATERIALIZED VIEW LOG ON times
  WITH ROWID, SEQUENCE (time_id, calendar_month_desc)
  INCLUDING NEW VALUES;

CREATE MATERIALIZED VIEW sales_by_prod_month_mv
  BUILD IMMEDIATE
  REFRESH FAST ON DEMAND
  ENABLE QUERY REWRITE
AS
SELECT t.calendar_month_desc,
       s.prod_id,
       SUM(s.amount_sold)    AS amount_sold,
       COUNT(s.amount_sold)  AS cnt_amount_sold,
       SUM(s.quantity_sold)  AS quantity_sold,
       COUNT(s.quantity_sold) AS cnt_quantity_sold,
       COUNT(*)              AS cnt_rows
FROM   sales s, times t
WHERE  s.time_id = t.time_id
GROUP  BY t.calendar_month_desc, s.prod_id;
```

The join is written in Oracle's older comma syntax, as the guide's own examples are, which keeps the definition within the well-trodden fast refresh rules. `BUILD IMMEDIATE` populates it now; on a large table schedule that for a quiet time. `BUILD DEFERRED` creates it empty, and the first refresh must be complete. If a summary table already exists and is maintained by your ETL, `ON PREBUILT TABLE` registers it as a materialized view so rewrite can use it.

## Check before you trust it: EXPLAIN_MVIEW

You do not have to guess whether a definition can fast refresh or which kinds of rewrite it supports. `DBMS_MVIEW.EXPLAIN_MVIEW` tells you, either for an existing materialized view or for the text of one you are designing. It writes to `MV_CAPABILITIES_TABLE`, which you create with the `utlxmv.sql` script in `$ORACLE_HOME/rdbms/admin`:

```sql
EXEC DBMS_MVIEW.EXPLAIN_MVIEW('SALES.SALES_BY_PROD_MONTH_MV');

SELECT capability_name, possible, msgtxt
FROM   mv_capabilities_table
WHERE  capability_name LIKE 'REFRESH_FAST%' OR capability_name LIKE 'REWRITE%'
ORDER  BY seq;
```

Each `N` comes with a message saying what is missing, such as a column absent from a log or a missing `COUNT`. `DBMS_ADVISOR.TUNE_MVIEW` goes further and rewrites a definition so it can fast refresh and be used for rewrite.

## Refresh modes

| Mode | When it refreshes | Cost and fit |
|---|---|---|
| `ON DEMAND` | When you call `DBMS_MVIEW.REFRESH`, often at the end of an ETL batch or on a schedule | Most common in warehouses. Stale between refreshes. |
| `ON COMMIT` | As part of each commit on a base table | Always fresh. The guide notes commits take longer and it is not suitable when many users change the base tables concurrently. |
| `ON STATEMENT` | As part of each DML statement, before commit | Fresh even inside the transaction; no MV logs needed, but the view must be fast refreshable. Same concurrency caution. |

```sql
BEGIN
  DBMS_MVIEW.REFRESH(list => 'SALES.SALES_BY_PROD_MONTH_MV', method => 'F');  -- F fast, C complete, ? force
END;
/
```

Two operational notes. If an `ON COMMIT` refresh fails, the guide says you must refresh it explicitly with `DBMS_MVIEW` before automatic refreshes resume. And when a complete refresh is unavoidable on a big summary, look at the `atomic_refresh` and `out_of_place` parameters of `DBMS_MVIEW.REFRESH`, which change how the old rows are replaced and can make the refresh much faster.

## Query rewrite

Rewrite is what makes a materialized view transparent. The guide lists the conditions:

- The materialized view was created or altered with `ENABLE QUERY REWRITE`.
- `query_rewrite_enabled` is `TRUE` (the default) or `FORCE`.
- The optimizer is cost-based (`ALL_ROWS` or a `FIRST_ROWS` mode).
- The data needed by the query can be obtained from the materialized view, and its freshness meets `query_rewrite_integrity`.

`query_rewrite_integrity` is the setting people misunderstand:

| Value | What the optimizer will use |
|---|---|
| `ENFORCED` (default) | Only fresh data, and only relationships backed by enabled, validated constraints |
| `TRUSTED` | Also relationships declared with `RELY` constraints and dimensions, and prebuilt tables, trusting that they are correct |
| `STALE_TOLERATED` | Also stale materialized views, with the risk of out-of-date answers |

With `ENFORCED`, an on-demand summary is not used between a base table change and the next refresh. That is correct, but it surprises people who see rewrite work in the morning and stop working after the first change of the day. Decide which integrity level the business accepts and set it deliberately.

Confirm rewrite in the plan, not by timing. A rewritten query shows the materialized view as `MAT_VIEW REWRITE ACCESS`:

```sql
EXPLAIN PLAN FOR
SELECT t.calendar_month_desc, SUM(s.amount_sold)
FROM   sales s JOIN times t ON t.time_id = s.time_id
GROUP  BY t.calendar_month_desc;

SELECT * FROM TABLE(DBMS_XPLAN.DISPLAY);
```

When it is not rewritten, `DBMS_MVIEW.EXPLAIN_REWRITE` says why: a column the view lacks, a join it cannot prove, staleness under the current integrity level. Its output goes to `REWRITE_TABLE`, created by `utlxrw.sql`. Gather statistics on the materialized view like any table, so the optimizer can cost the rewritten plan properly.

## Real-time materialized views: fresh answers from a stale summary

Oracle 12.2 added a way around the stale-or-slow choice. A **real-time materialized view**, created with `ENABLE ON QUERY COMPUTATION`, can answer a query correctly even when it is stale: the database combines the stored result with the changes waiting in the materialized view logs, at query time. The refresh itself still happens on demand or on a schedule.

```sql
ALTER MATERIALIZED VIEW sales_by_prod_month_mv ENABLE ON QUERY COMPUTATION;
```

The guide's requirements and limits:

- Materialized view logs on every base table, and a definition that supports out-of-place, log-based (or partition change tracking) fast refresh.
- Refresh on demand or on a schedule, **not** `ON COMMIT`.
- Through rewrite, it is used under `ENFORCED` or `TRUSTED` integrity. Under `STALE_TOLERATED`, on-query computation is not used, because stale results are already allowed.
- A query that names the materialized view directly gets the stored, possibly stale data unless it uses the `FRESH_MV` hint.

```sql
SELECT /*+ FRESH_MV */ calendar_month_desc, prod_id, amount_sold
FROM   sales_by_prod_month_mv
WHERE  prod_id = 116;
```

On-query computation costs more as the logs grow, so keep refreshing regularly. The guide recommends frequent refreshes, and statistics on the base tables, the materialized view and its logs.

## Pitfalls

- **Logs that never shrink.** A log is purged once every materialized view that depends on it has refreshed past those rows. A dropped or abandoned materialized view can leave a log growing on a busy table. Check log sizes alongside the views that use them.
- **The DML cost moves, it does not vanish.** Every change to a logged table also writes the log. On a high-volume OLTP table, measure that before you add one.
- **Querying the summary by name in application code.** The guide advises against it, because any change to the materialized view affects the queries that reference it. Let rewrite find it.
- **Forgetting it is there.** Track `STALENESS` and `LAST_REFRESH_DATE` in `DBA_MVIEWS`, and alert when a summary falls behind its refresh schedule.

## Series summary

This series followed one path from complaint to fix:

1. [Tuning 101](/blog/oracle-tuning-101/): measure DB time, separate CPU from waits, change one thing at a time.
2. [Investigation](/blog/oracle-performance-investigation/): host, active sessions, blockers, top SQL, and plans with actual row counts.
3. [ASH](/blog/oracle-ash-active-session-history/): second-by-second history by SQL, plan line, object and blocker.
4. [AWR](/blog/oracle-awr-report/): the black box for days and weeks, and the compare-periods report.
5. [Statistics](/blog/oracle-optimizer-statistics/): what the automatic job does, and what to add or leave alone.
6. [Indexing](/blog/oracle-indexing-strategy/): the smallest set of indexes that serves the important queries.
7. [Histograms](/blog/oracle-histograms/): telling the optimizer about skew, and living with bind variables.
8. Materialized views: doing expensive work once.

## Summary

- Use a materialized view when a large join or aggregation is repeated and its result is small; fix plans and indexes first.
- For fast refresh of aggregates, add `COUNT(*)`, `COUNT(expr)` for each `SUM`, and logs with `ROWID`, `SEQUENCE` and `INCLUDING NEW VALUES`.
- Check definitions with `EXPLAIN_MVIEW`, and rewrite with `EXPLAIN_REWRITE` and the plan.
- Pick the refresh mode for your concurrency, and the rewrite integrity level for your tolerance of stale answers.
- Real-time materialized views give fresh answers from a stale summary, if you keep refreshing them.

Sources: [Basic materialized views](https://docs.oracle.com/en/database/oracle/oracle-database/26/dwhsg/basic-materialized-views.html) · [Basic query rewrite for materialized views](https://docs.oracle.com/en/database/oracle/oracle-database/26/dwhsg/basic-query-rewrite-materialized-views.html) · [Advanced materialized views](https://docs.oracle.com/en/database/oracle/oracle-database/26/dwhsg/advanced-materialized-views.html) · [Refreshing materialized views](https://docs.oracle.com/en/database/oracle/oracle-database/26/dwhsg/refreshing-materialized-views.html) · [DBMS_MVIEW](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_MVIEW.html) · [CREATE MATERIALIZED VIEW](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/CREATE-MATERIALIZED-VIEW.html)
