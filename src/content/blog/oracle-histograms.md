---
title: 'Oracle histograms: when skewed data needs one, and when it hurts'
description: 'Part 7 of Oracle Database performance, from first look to materialized views. Why the optimizer assumes even data, how a histogram corrects it, the four histogram types and when Oracle builds each, how column usage decides which columns get one, how histograms interact with bind variables and adaptive cursor sharing, and how to control them per column.'
pubDate: 2026-12-21
tags: ['oracle', 'sql-tuning']
---

Take an `ORDERS` table with ten million rows and a `STATUS` column with five values. Nine million rows are `CLOSED`, a few hundred are `ERROR`. Without more information, the optimizer assumes each status covers a fifth of the table, two million rows. For `WHERE status = 'ERROR'` it overestimates by four orders of magnitude and may choose a full scan instead of an index that would return the rows in milliseconds. For `CLOSED` it underestimates by a factor of four and may choose that index for nine million rows.

A **histogram** is how the optimizer learns that the data is uneven. This part covers what histograms are, how Oracle decides to create them, and when they help or hurt.

> **What was tested.** I wrote this from Oracle's public documentation for Oracle AI Database 26ai (the SQL Tuning Guide's histogram and cursor sharing chapters, and the reference for the statistics views). Nothing was run against a database for this article, so test any change to `METHOD_OPT` first. These are independent notes, not official Oracle material.

## The default: uniform distribution

The SQL Tuning Guide states the starting point: by default the optimizer assumes a uniform distribution of rows across the distinct values in a column. Without a histogram, the estimated rows for `col = value` is the table's row count divided by the column's number of distinct values (NDV). For uniform data, such as a primary key or a well-spread customer ID, that is accurate and a histogram adds nothing. For skewed data, it can be wildly wrong.

## The four histogram types

Oracle stores a histogram as a set of buckets. The guide calls the number of buckets *n*, with a default of 254, and defines a threshold *p* = (1 − 1/*n*) × 100, which is 99.6% for 254 buckets. Which type you get depends on the column's NDV, the data, and the sampling setting:

| Type | When Oracle builds it | What it captures |
|---|---|---|
| **Frequency** | NDV ≤ *n* | One bucket per distinct value with its exact count. The ideal case. |
| **Top frequency** | NDV > *n*, the top *n* values cover at least *p*% of rows, and `ESTIMATE_PERCENT` is `AUTO_SAMPLE_SIZE` | Exact counts for the popular values; the statistically insignificant rest is ignored |
| **Hybrid** | NDV > *n*, the top-frequency test fails, and `ESTIMATE_PERCENT` is `AUTO_SAMPLE_SIZE` | Buckets of roughly equal rows, but no value spans two buckets, and each endpoint records how often it repeats |
| **Height-balanced** (legacy) | NDV > *n* and `ESTIMATE_PERCENT` is **not** `AUTO_SAMPLE_SIZE` | Buckets of equal row count; popular values are those that span several endpoints |

The guide notes that with `AUTO_SAMPLE_SIZE`, new histograms on a high-NDV column are top frequency or hybrid, never height-balanced. This is one of the strongest reasons not to set a fixed `ESTIMATE_PERCENT` ([Part 5](/blog/oracle-optimizer-statistics/)): you lose the better histogram types.

Look at a column's histogram:

```sql
SELECT column_name, num_distinct, num_buckets, histogram, sample_size, last_analyzed
FROM   dba_tab_col_statistics
WHERE  owner = 'SALES' AND table_name = 'ORDERS'
ORDER  BY column_name;

SELECT endpoint_number, endpoint_actual_value, endpoint_repeat_count
FROM   dba_tab_histograms
WHERE  owner = 'SALES' AND table_name = 'ORDERS' AND column_name = 'STATUS'
ORDER  BY endpoint_number;
```

For a frequency histogram, `ENDPOINT_NUMBER` is cumulative: subtract the previous bucket's value to get each value's row count. `ENDPOINT_REPEAT_COUNT` is filled only for hybrid histograms. The reference also warns that a one-bucket entry in these views means no histogram, so use the `HISTOGRAM` column in `DBA_TAB_COL_STATISTICS` to check.

## How Oracle decides which columns get one

The default `METHOD_OPT` is `FOR ALL COLUMNS SIZE AUTO`. The guide describes what `SIZE AUTO` does:

1. You gather statistics. No usage has been recorded yet.
2. Queries run. The database notes which columns appear in predicates (equality, range, `LIKE` and so on) and records it in `SYS.COL_USAGE$`.
3. The next gather reads that usage, checks the data for skew, and creates histograms only on columns that are both used in predicates and skewed.

Two consequences follow, both straight from the guide:

- **A table that is never queried gets no histograms**, however skewed its data.
- **Plans can change when the data has not**, because a new query pattern adds column usage and the next gather adds a histogram.

The second is behind many "nothing changed but the plan did" incidents. You can see the recorded usage:

```sql
SELECT DBMS_STATS.REPORT_COL_USAGE('SALES', 'ORDERS') FROM dual;
```

The other `SIZE` options:

| Setting | Meaning |
|---|---|
| `SIZE AUTO` | Histograms where usage and skew both say so (the default) |
| `SIZE REPEAT` | Only on columns that already have one, with the same number of buckets |
| `SIZE SKEWONLY` | On any skewed column, whether or not queries use it |
| `SIZE n` | Up to *n* buckets on the named columns |
| `SIZE 1` | No histogram |

## When histograms help

- **Skewed columns filtered with literals**, the textbook case: status codes, flags, country, tenant ID in a multi-tenant table where one customer is huge.
- **Range predicates over uneven data.** Dates with gaps, such as a `ship_date` that is mostly in the last two years plus a block of placeholder dates like `9999-12-31`. Without a histogram, the low-to-high range makes every range look tiny.
- **Join cardinality** when the join column is skewed on one side.

## When histograms hurt

- **On columns that do not need them.** A unique or uniformly distributed column gains nothing, and the gather costs more.
- **Plan instability with bind variables.** The optimizer peeks at the bind values once, at hard parse, and builds the plan for those. With a histogram on `STATUS`, a statement hard parsed with `'ERROR'` gets an index plan, and every later execution with `'CLOSED'` reuses it. Without the histogram both values got the same, mediocre plan; with it, the plan depends on who ran the statement first after the cursor was loaded.
- **After a gather adds one unexpectedly**, through the column-usage mechanism above, on a column where the old plan was fine.

### Adaptive cursor sharing fixes most of the bind problem

Oracle's answer to the bind-peeking problem is adaptive cursor sharing. The guide explains the steps: when the optimizer peeks at binds and the bind is used in an equality or range predicate, typically on a column with a histogram, the cursor is marked **bind-sensitive**. After executions, if the execution statistics vary greatly between bind values, the cursor is marked **bind-aware**, and later executions get a plan suited to their bind's selectivity. You can watch it happen:

```sql
SELECT child_number, executions, buffer_gets,
       is_bind_sensitive, is_bind_aware, is_shareable, plan_hash_value
FROM   v$sql
WHERE  sql_id = :sql_id;
```

`V$SQL_CS_SELECTIVITY` shows the selectivity ranges each child cursor covers. Two things to know: adaptive cursor sharing needs a bad execution or two before it reacts, and it does not apply to statements that use only literals. It works with bind variables, which the guide strongly recommends for enterprise applications anyway.

## Controlling histograms per column

The cleanest control is a table preference, so the automatic job and every manual gather honour it. For example, keep automatic behaviour everywhere but never build a histogram on `ORDER_ID`, and always keep one on `STATUS`:

```sql
BEGIN
  DBMS_STATS.SET_TABLE_PREFS(
    ownname => 'SALES',
    tabname => 'ORDERS',
    pname   => 'METHOD_OPT',
    pvalue  => 'FOR ALL COLUMNS SIZE AUTO FOR COLUMNS SIZE 1 ORDER_ID FOR COLUMNS SIZE 254 STATUS');
END;
/
```

To remove a histogram that is causing trouble, set `SIZE 1` for that column in the preference and regather, rather than deleting column statistics by hand. And when you change histogram settings on a busy table, use pending statistics from Part 5 to test the plans before you publish.

## A short decision guide

| Situation | What I would do |
|---|---|
| Skewed column, queried with literals | Let `SIZE AUTO` build it, or force it with a table preference |
| Skewed column, queried with binds | Keep the histogram; check that cursors become bind-aware; consider separate statements for the rare and common values if the application knows which is which |
| Unique or uniform column | `SIZE 1` |
| Plan changed after a gather added a histogram | Compare plans, restore the previous statistics if needed, then decide per column with a preference |
| Never-queried staging table | Expect no histograms; gather with `GATHER AUTO` after the first real queries |
| Fixed `ESTIMATE_PERCENT` in old scripts | Remove it so top-frequency and hybrid histograms can be built |

## Summary

- Without a histogram the optimizer assumes every distinct value has the same number of rows.
- Oracle builds frequency, top-frequency or hybrid histograms with `AUTO_SAMPLE_SIZE`; a fixed sample size falls back to legacy height-balanced ones.
- `SIZE AUTO` creates histograms only on columns that are skewed and used in predicates, so new queries can change future plans.
- With bind variables, histograms make plans depend on the peeked value; adaptive cursor sharing corrects this after a few executions.
- Control histograms per column with a `METHOD_OPT` table preference and test changes with pending statistics.

Next, Part 8 closes the series with materialized views: precomputing expensive joins and aggregates, fast refresh, query rewrite and real-time materialized views.

Sources: [Histograms](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgsql/histograms.html) · [Improving real-world performance through cursor sharing](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgsql/improving-rwp-cursor-sharing.html) · [ALL_TAB_HISTOGRAMS](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/ALL_TAB_HISTOGRAMS.html) · [DBMS_STATS](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_STATS.html) · [Gathering optimizer statistics](https://docs.oracle.com/en/database/oracle/oracle-database/26/tgsql/gathering-optimizer-statistics.html)
