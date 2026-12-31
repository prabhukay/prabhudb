---
title: 'Redshift distribution and sort keys: where rows live and why it decides join speed'
description: 'Part 2 of Amazon Redshift for DBAs. How DISTSTYLE AUTO, EVEN, KEY and ALL place rows on slices, how to pick a distribution key for joins and spot skew, compound, interleaved and AUTO sort keys, automatic table optimization, and how to check and change keys with SVV_TABLE_INFO and ALTER TABLE.'
pubDate: 2026-12-31
tags: ['redshift', 'cloud', 'sql-tuning']
---

In an OLTP database, the physical design question is mostly "which indexes". In Redshift it is two other questions: on which slice does each row live, and in what order is it stored on disk. Get the first wrong and every large join ships millions of rows across the network before it can start. Get the second wrong and every date-range query reads the whole table.

[Part 1](/blog/redshift-architecture-for-dbas/) showed that a cluster is a set of slices working in parallel, and that block min/max metadata lets a scan skip blocks only when the data is sorted. This part is about the two table attributes that control both: the distribution style and the sort key. It also covers automatic table optimization, which makes both choices for you by default, and when to take them back.

The examples use a small star schema:

```sql
CREATE TABLE sales.customers (
    customer_id  BIGINT       NOT NULL,
    region       VARCHAR(16)  NOT NULL,
    segment      VARCHAR(16),
    created_at   TIMESTAMP    NOT NULL,
    PRIMARY KEY (customer_id)
);

CREATE TABLE sales.orders (
    order_id     BIGINT        NOT NULL,
    customer_id  BIGINT        NOT NULL,
    order_ts     TIMESTAMP     NOT NULL,
    status       VARCHAR(16)   NOT NULL,
    amount       DECIMAL(12,2) NOT NULL,
    PRIMARY KEY (order_id),
    FOREIGN KEY (customer_id) REFERENCES sales.customers (customer_id)
);
```

With no distribution or sort clauses, both tables are created with `DISTSTYLE AUTO` and `SORTKEY AUTO`, and Redshift manages them. The constraints are informational, as Part 1 explained, so declare them only if the load guarantees them.

## The four distribution styles

| Style | Where rows go | Use it for |
|---|---|---|
| `AUTO` | Redshift chooses and changes the style as the table grows | The default; most tables |
| `EVEN` | Round-robin across slices, "regardless of the values in any particular column" | Tables that don't join, or no clear key |
| `KEY` | Rows with the same value in the distribution key column go to the same slice | Large tables joined on that column |
| `ALL` | A full copy of the table on every node | Small, slow-changing tables joined to many others |

With `AUTO`, the docs describe the progression: Redshift "initially assigns the ALL distribution style to a small table", may change it to `KEY` on a primary key column as it grows, and changes it to `EVEN` if no column is suitable. The change "occurs in the background with minimal impact to user queries."

`ALL` costs more than it looks. It "multiplies the storage required by the number of nodes in the cluster" and makes loads and updates slower, and the docs point out that because "the cost of redistributing small tables during a query is low, there isn't a significant benefit to define small dimension tables as DISTSTYLE ALL." Reserve it for mid-sized dimensions that are joined often and changed rarely.

## Choosing a distribution key for joins

A join can run locally on each slice only if matching rows are on the same slice. That is called a collocated join, and it happens when both tables are distributed on the join column (or one of them is `ALL`). Otherwise Redshift must move rows at query time, either by redistributing one or both tables on the join key or by broadcasting a whole table to every node. The plan shows which, as a label on the join step, and [Part 4](/blog/redshift-query-tuning-explain/) reads them in detail. The short version:

| Label | Meaning |
|---|---|
| `DS_DIST_NONE` | No movement; the slices are collocated |
| `DS_DIST_ALL_NONE` | No movement; the inner table is `ALL` |
| `DS_DIST_INNER` / `DS_DIST_OUTER` | The inner or outer table is redistributed |
| `DS_BCAST_INNER` | The entire inner table is broadcast to all compute nodes |
| `DS_DIST_BOTH` | Both tables are redistributed |

The docs' guidance for picking keys, in order:

1. **Distribute the fact table and one dimension on their common column.** A table has only one distribution key, so pick the dimension by how often it is joined and how many rows take part in the join.
2. **Judge dimension size after filtering.** "Only the rows that are used in the join must be distributed", so the dimension that matters is the one with the most rows *after* the query's filters.
3. **Pick a column with high cardinality in the filtered result.** A date column may spread rows evenly overall, but a query for one week then lands on a handful of slices.
4. **Use `ALL` for dimensions that cannot be collocated** and are worth the extra storage and load time.

For the schema above, orders are almost always joined to customers on `customer_id`, which has many distinct values. Taking manual control looks like this:

```sql
ALTER TABLE sales.customers ALTER DISTSTYLE KEY DISTKEY customer_id;
ALTER TABLE sales.orders    ALTER DISTSTYLE KEY DISTKEY customer_id;
```

Then check the plan of a typical join:

```sql
EXPLAIN
SELECT c.region, sum(o.amount)
FROM   sales.orders o
JOIN   sales.customers c ON c.customer_id = o.customer_id
WHERE  o.order_ts >= '2026-12-01'
GROUP  BY c.region;
```

The join step should now carry `DS_DIST_NONE`. If it shows `DS_BCAST_INNER` or `DS_DIST_BOTH`, the tables are not distributed on the join column, or the join uses a different column than you thought.

Columns that make poor distribution keys:

- **Low-cardinality columns** such as `status` or `region`. With five values, at most five slices hold data.
- **Columns with a dominant value**, including NULL or a default like `0` or `'UNKNOWN'`. Every row with that value lands on one slice.
- **Date columns that queries filter narrowly**, for the reason in point 3 above.

## Finding skew

Distribution skew means some slices hold far more rows than others. Since every slice scans its share in parallel, the busiest slice sets the query's elapsed time, and the others sit idle.

`SVV_TABLE_INFO` reports it as `skew_rows`, the rows on the fullest slice divided by the rows on the emptiest:

```sql
SELECT "schema", "table", diststyle, tbl_rows, skew_rows, size AS size_mb
FROM   svv_table_info
WHERE  skew_rows IS NOT NULL
ORDER  BY skew_rows DESC
LIMIT  20;
```

A value near 1.00 is even. `ALL` tables and small tables show no useful skew figure. The docs' own table-design check computes a similar ratio from block counts and suggests reconsidering the distribution style when it reaches 4.00 or higher; treat that as a starting point, and weigh it by table size, since skew on a 50 MB table rarely matters.

On a provisioned cluster you can see the rows per slice directly. `STV_TBL_PERM` has one row per table per slice and is visible only to superusers:

```sql
-- Provisioned only
SELECT slice, sum(rows) AS rows_on_slice
FROM   stv_tbl_perm
WHERE  name = 'orders'
GROUP  BY slice
ORDER  BY rows_on_slice DESC;
```

To find the value behind the skew, look at the key's most frequent values:

```sql
SELECT customer_id, count(*) AS row_count
FROM   sales.orders
GROUP  BY customer_id
ORDER  BY row_count DESC
LIMIT  10;
```

If one value, often NULL, a test account or a placeholder, holds a large share of the rows, either change the key or deal with that value (for example, give placeholder rows real or spread-out keys during the load). If no value dominates but the slices are still uneven, the column simply has too few distinct values.

## Sort keys: compound, interleaved and AUTO

The sort key decides the order of rows within each slice, and so how narrow the min/max range of each 1 MB block is.

| Type | Behaviour | Fits |
|---|---|---|
| Compound (default when you list columns) | Sorted by the first column, then the second, and so on | Filters on a prefix of the key, most often a date or timestamp first |
| Interleaved | "Gives equal weight to each column in the sort key", up to eight columns | Highly selective filters on different key columns, on large, rarely updated tables |
| `SORTKEY AUTO` (default when you specify none) | Redshift chooses, and may change it | The recommended starting point |

The docs recommend creating tables with `SORTKEY AUTO`. Under AUTO, Redshift may also use a multidimensional data layout: rather than one column order, it co-locates rows that satisfy predicates your workload repeats. You can see when a scan used it in `SYS_QUERY_DETAIL`, where `step_attribute` reads `multi-dimensional`.

When you choose a compound key yourself, the usual first column is the one most queries filter by range, typically the event or transaction timestamp. A second reason to choose a key is join performance: a merge join, "typically the fastest Amazon Redshift join algorithm", is possible only when both tables are distributed *and* sorted on the join column.

```sql
ALTER TABLE sales.orders ALTER COMPOUND SORTKEY (order_ts);
```

Interleaved keys carry heavy caveats, all from the docs:

- Don't use them "on columns with monotonically increasing attributes, such as identity columns, dates, or timestamps."
- Loads and vacuums are slower, and restoring sort order needs `VACUUM REINDEX`, which takes longer than `VACUUM FULL`.
- `ALTER DISTKEY`, `ALTER DISTSTYLE ALL` or `EVEN`, and `ALTER COLUMN ... ENCODE` are not supported on tables with interleaved sort keys.
- Interleaved tables cannot be added to a datashare, and concurrency scaling does not support them.
- You can alter an interleaved key to compound or none, but not compound to interleaved.

For a warehouse that loads every day, compound or AUTO is almost always the right answer.

### Checking sort health

```sql
SELECT "schema", "table", sortkey1, sortkey_num, unsorted, vacuum_sort_benefit, size AS size_mb
FROM   svv_table_info
WHERE  size > 1000
ORDER  BY unsorted DESC
LIMIT  20;
```

`unsorted` is the percent of rows not in sort order. `vacuum_sort_benefit` is "the estimated maximum percentage improvement of scan query performance" from a vacuum sort, and it is the better guide: a table can be 80 percent unsorted with little benefit if queries rarely scan it. [Part 5](/blog/redshift-maintenance-vacuum-analyze-mvs/) covers when to act on it. `skew_sortkey1` is the ratio of the largest non-sort-key column's size to the first sort key column's size, which the docs say to use "to evaluate the effectiveness of the sort key." A high ratio means each block of the sort key column covers many blocks of the other columns, so skipping is coarser than the sort key suggests.

## Automatic table optimization

Tables created without explicit distribution or sort keys are set to AUTO, and automatic table optimization (ATO) watches the workload and applies changes in the background. If you set a key explicitly, the table "is not automatically managed."

Three views show what ATO is doing. All three are superuser-visible:

```sql
-- Is the table AUTO? Look for AUTO(...) in these two columns
SELECT "schema", "table", diststyle, sortkey1
FROM   svv_table_info
ORDER  BY 1, 2;

-- Current recommendations, for AUTO and non-AUTO tables
SELECT type, database, table_id, group_id, ddl, auto_eligible
FROM   svv_alter_table_recommendations;
```

In `SVV_ALTER_TABLE_RECOMMENDATIONS`, `ddl` is the exact `ALTER TABLE` statement Redshift recommends, and `auto_eligible = 't'` means Redshift can apply it itself. `group_id` ties recommendations together: "All recommendations in a group should be applied to see the maximum benefit." A recommendation disappears once it has been applied, by you or by Redshift.

On provisioned clusters, `SVL_AUTO_WORKER_ACTION` is the audit log of what ATO changed. SVL views hold no data on Serverless:

```sql
-- Provisioned only
SELECT table_id, type, status, eventtime, previous_state
FROM   svl_auto_worker_action
ORDER  BY eventtime DESC
LIMIT  50;
```

`status` values include `Start`, `Complete`, `Skipped:...`, `Abort:...` and `Checkpoint: progress N%`. `previous_state` records the keys before the change, which is what you need if a change made things worse.

To hand a table back to ATO, or to take it away:

```sql
ALTER TABLE sales.orders ALTER DISTSTYLE AUTO;   -- keeps the current style until ATO decides otherwise
ALTER TABLE sales.orders ALTER SORTKEY AUTO;     -- keeps the current sort key, as above

ALTER TABLE sales.orders ALTER DISTSTYLE KEY DISTKEY customer_id;  -- explicit: no longer AUTO
ALTER TABLE sales.orders ALTER SORTKEY NONE;                       -- removes the sort key
```

A reasonable policy: leave new tables on AUTO, review `SVV_ALTER_TABLE_RECOMMENDATIONS` weekly, and set keys explicitly only for the few large tables where you have a plan or a measurement that says the AUTO choice is wrong.

## Changing keys on an existing table

`ALTER TABLE` can change distribution and sort keys in place, which saves the classic rebuild. Know the rules first:

- `ALTER TABLE` "locks the table for read and write operations until the transaction enclosing the ALTER TABLE operation completes", unless the docs say a specific operation allows access.
- `ALTER DISTKEY` and `VACUUM` cannot run on the same table at the same time; neither can `ALTER DISTSTYLE`, `ALTER SORTKEY` and `VACUUM`. If a vacuum is running, the alter returns an error. Only one `ALTER DISTKEY` runs on a table at a time.
- `ALTER SORTKEY`, `ALTER DISTSTYLE ALL` and `ALTER DISTSTYLE EVEN` are not supported on temporary tables.
- Changing the sort key makes Redshift reorder the data, and columns that become sort key columns are changed to RAW encoding, which can increase storage.
- Setting any key explicitly removes the table from automatic optimization for that key.

Run these in a quiet window, one large table at a time, and check `SVV_TABLE_INFO` afterwards.

When `ALTER TABLE` cannot do it (an interleaved table you want to redistribute, or a change of several attributes at once), the fallback is a deep copy: create a new table with the right definition, insert from the old one, and swap names. Redshift's `SHOW TABLE` returns the current DDL to start from:

```sql
SHOW TABLE sales.orders;

BEGIN;
CREATE TABLE sales.orders_new (
    order_id     BIGINT        NOT NULL,
    customer_id  BIGINT        NOT NULL,
    order_ts     TIMESTAMP     NOT NULL,
    status       VARCHAR(16)   NOT NULL,
    amount       DECIMAL(12,2) NOT NULL,
    PRIMARY KEY (order_id)
)
DISTSTYLE KEY DISTKEY (customer_id)
COMPOUND SORTKEY (order_ts);

INSERT INTO sales.orders_new SELECT * FROM sales.orders;
ALTER TABLE sales.orders RENAME TO orders_old;
ALTER TABLE sales.orders_new RENAME TO orders;
COMMIT;
```

The bulk insert sorts the new table, so "if a table has a large unsorted region, a deep copy is much faster than a vacuum." Writes that arrive during the copy are not carried over, so stop the loads or track the delta. Re-grant privileges on the new table (check `SVV_RELATION_PRIVILEGES` on the old one), recreate dependent views if needed, and drop `orders_old` once you have verified row counts.

## Dos and don'ts

- **Do** start with AUTO for distribution, sort and encoding, and review the recommendations view before overriding.
- **Do** collocate the largest fact table with its most-joined large dimension on a high-cardinality key.
- **Do** put the main range-filter column first in a compound sort key.
- **Don't** distribute on low-cardinality columns, columns dominated by NULL or a placeholder, or a date that queries filter narrowly.
- **Don't** make large or frequently loaded tables `ALL`.
- **Don't** reach for interleaved sort keys on tables you load daily, or on timestamp and identity columns.

## Summary

- Distribution decides which slice holds each row; a join is cheap only when matching rows are collocated (`DS_DIST_NONE` or `DS_DIST_ALL_NONE`).
- Choose one distribution key per fact table: the high-cardinality join column shared with its largest filtered dimension.
- Check skew with `skew_rows` in `SVV_TABLE_INFO` and per-slice counts in `STV_TBL_PERM` on provisioned clusters, then find the dominant key values.
- Compound or AUTO sort keys fit most warehouses; interleaved keys trade slower loads and vacuums for flexible filtering and carry many restrictions.
- Automatic table optimization manages AUTO tables; `SVV_ALTER_TABLE_RECOMMENDATIONS` and `SVL_AUTO_WORKER_ACTION` show what it proposes and what it did, and `ALTER TABLE` changes keys in place under a table lock.

Next, Part 3 covers getting data in and out: COPY from Amazon S3, load errors, staging tables with MERGE, COPY jobs and UNLOAD to Parquet.

Sources: [Distribution styles](https://docs.aws.amazon.com/redshift/latest/dg/c_choosing_dist_sort.html) · [Choose the best distribution style](https://docs.aws.amazon.com/redshift/latest/dg/c_best-practices-best-dist-key.html) · [Evaluating query plans: data redistribution](https://docs.aws.amazon.com/redshift/latest/dg/c_data_redistribution.html) · [EXPLAIN](https://docs.aws.amazon.com/redshift/latest/dg/r_EXPLAIN.html) · [Sort keys](https://docs.aws.amazon.com/redshift/latest/dg/t_Sorting_data.html) · [Multidimensional data layout sorting](https://docs.aws.amazon.com/redshift/latest/dg/t_Sorting_mutidimensional-sort-key.html) · [Interleaved sort key](https://docs.aws.amazon.com/redshift/latest/dg/t_Sorting_data-interleaved.html) · [Enabling, disabling, and monitoring automatic table optimization](https://docs.aws.amazon.com/redshift/latest/dg/c_ato-enabling-disabling-monitoring.html) · [SVV_TABLE_INFO](https://docs.aws.amazon.com/redshift/latest/dg/r_SVV_TABLE_INFO.html) · [Identifying tables with data skew or unsorted rows](https://docs.aws.amazon.com/redshift/latest/dg/identify-tables-with-data-skew-or-unsorted-rows.html) · [STV_TBL_PERM](https://docs.aws.amazon.com/redshift/latest/dg/r_STV_TBL_PERM.html) · [SVV_ALTER_TABLE_RECOMMENDATIONS](https://docs.aws.amazon.com/redshift/latest/dg/r_SVV_ALTER_TABLE_RECOMMENDATIONS.html) · [SVL_AUTO_WORKER_ACTION](https://docs.aws.amazon.com/redshift/latest/dg/r_SVL_AUTO_WORKER_ACTION.html) · [ALTER TABLE](https://docs.aws.amazon.com/redshift/latest/dg/r_ALTER_TABLE.html) · [CREATE TABLE](https://docs.aws.amazon.com/redshift/latest/dg/r_CREATE_TABLE_NEW.html) · [Performing a deep copy](https://docs.aws.amazon.com/redshift/latest/dg/performing-a-deep-copy.html) · [Concurrency scaling](https://docs.aws.amazon.com/redshift/latest/dg/concurrency-scaling.html)
