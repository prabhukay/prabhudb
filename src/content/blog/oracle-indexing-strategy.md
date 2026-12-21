---
title: 'Index everything? Choosing which Oracle columns deserve an index'
description: 'Part 6 of Oracle Database performance, from first look to materialized views. What every index costs, which columns deserve one (selective predicates, joins, foreign keys, covering columns), column order in composite indexes, B-tree versus bitmap, why an existing index is ignored, and how to add or drop one safely with invisible indexes and DBA_INDEX_USAGE.'
pubDate: 2026-12-21
tags: ['oracle', 'sql-tuning']
---

Two opposite mistakes show up in almost every schema I have looked at. One is a table with an index on nearly every column, added one incident at a time, slowing every insert and confusing the optimizer. The other is a large table with only a primary key, where every report does a full scan of hundreds of gigabytes. The right number of indexes is not "all" or "none". It is the smallest set that serves the queries that matter.

This part covers what an index costs, which columns deserve one, how to order a composite index, and how to add or drop one without risk.

> **What was tested.** I wrote this from Oracle's public documentation for Oracle AI Database 26ai (the Administrator's Guide, the SQL Tuning Guide and the SQL Reference) and from general practice. Nothing was run against a database for this article; test every index change on a copy of production data first. These are independent notes, not official Oracle material.

## What an index costs

An index is a second copy of some columns, kept sorted and kept in step with the table. Every `INSERT` and `DELETE` on the table changes every index on it, and every `UPDATE` changes each index that contains an updated column. That means:

- **More work per DML**: extra block changes, extra undo and extra redo for each index.
- **More contention**: a B-tree on an ever-increasing key (a sequence, a timestamp) sends every insert to the same right-hand leaf block, which shows up as `buffer busy waits` or `enq: TX - index contention` in ASH.
- **More space and cache**: index blocks compete with table blocks for the buffer cache.
- **More choices for the optimizer**: each index is another access path to cost, and another plan that can change when statistics change.

Oracle's Administrator's Guide puts it plainly: a table can have any number of indexes, but the more indexes there are, the more overhead is incurred as the table is modified. Read-mostly tables can carry more; heavily updated ones should carry fewer.

## Which columns deserve an index

### Selective predicates on large tables

The guide's rule of thumb is to create an index if you frequently retrieve less than 15% of the rows in a large table, and it adds the important qualifier: the faster the table scan, the lower that percentage; the more clustered the row data, the higher. On modern storage, with multiblock reads and Exadata smart scans, the break-even is often far lower than 15%, sometimes well under 1%.

The reason is the **clustering factor**. An index range scan finds row addresses in key order, then visits table blocks. If rows with neighbouring keys sit in the same blocks, a few block visits fetch many rows. If they are scattered, each row costs a separate single-block read.

```sql
SELECT i.index_name, i.clustering_factor, t.blocks, t.num_rows
FROM   dba_indexes i
JOIN   dba_tables  t ON t.owner = i.table_owner AND t.table_name = i.table_name
WHERE  i.table_owner = 'SALES' AND i.table_name = 'ORDERS';
```

A clustering factor close to the table's block count is good: rows are stored in roughly index order. A clustering factor close to the row count is poor: nearly every row is in a different block from its neighbour. The same predicate can be a great index candidate on one table and a poor one on another.

### Join columns and foreign keys

Index the columns you join on when a nested loop drives into the table from a small set of rows, which is the typical OLTP pattern. Primary and unique keys get indexes automatically; foreign keys do not.

Index a foreign key when the child is joined from the parent, and when rows in the parent are deleted or their key updated. Without an index on the child's foreign key column, those parent operations have to check the whole child table and take a table-level lock on it, which turns an occasional delete into a system-wide blocking event. The guide's own phrasing is that you might want to create an index on a foreign key; in OLTP schemas I treat it as the default.

### Covering columns

If a frequent query needs only three columns from a wide table, an index containing all three answers it without visiting the table at all. The plan shows `INDEX RANGE SCAN` or `INDEX FAST FULL SCAN` with no `TABLE ACCESS BY INDEX ROWID` above it. That removes the clustering factor from the equation entirely. Use it for a handful of hot queries, not as a general habit, since wide indexes cost more on every DML.

### Expressions you filter on

A predicate like `WHERE UPPER(email) = :e` or `WHERE TRUNC(created_at) = :d` cannot use a plain index on the column. Index the expression, or a virtual column defined as that expression, which the guide notes is equivalent:

```sql
CREATE INDEX cust_email_upper_ix ON customers (UPPER(email));
```

User-defined functions in such an index must be declared `DETERMINISTIC`. Often the better fix is the predicate: `created_at >= :d AND created_at < :d + 1` uses an ordinary index on `created_at`.

## Composite indexes: column order

A composite index on `(a, b, c)` serves predicates on `a`, on `a, b` and on `a, b, c`. It does not serve a predicate on `b` alone, except through an index skip scan, which the optimizer considers only when the leading column has very few distinct values. Two rules decide the order:

1. **Columns used with equality come before columns used with ranges.** For `WHERE status = :s AND created_at > :t`, index `(status, created_at)`. The range on the second column then reads one contiguous slice. In the other order, the range on the first column forces a scan across every `status` value inside it.
2. **Among equality columns, lead with the one most queries use**, so one index serves several statements. The Administrator's Guide says the same: in general, specify the most frequently used columns first.

Selectivity of the leading column matters less than people think when all columns are used with equality: the combined key is equally selective in any order. It matters for skip scans and for sharing the index with other queries.

Before adding `(a, b)`, check for an existing index on `(a)`. The new one makes the old one redundant for most queries, and dropping the old one pays for the new one's DML cost.

## B-tree or bitmap

| | B-tree | Bitmap |
|---|---|---|
| Best for | OLTP, selective lookups, ranges, uniqueness | Read-mostly warehouses, low-cardinality columns combined in ad hoc filters |
| DML | Row-level, fine under concurrency | One bitmap entry covers many rows: concurrent DML on the same key values blocks and the index grows quickly |
| Combining | One index per access, or index joins | Several bitmaps combined with AND/OR very cheaply |

Bitmap indexes are compact and powerful on star schemas, where a query filters on `region`, `channel` and `product_category` together. In an OLTP table with concurrent inserts and updates, they cause locking problems. A low number of distinct values alone is not a reason for a bitmap index in OLTP.

## Why the optimizer ignores your index

Before adding another index, check why the existing one is not used. The usual reasons:

- **The predicate wraps the column**: `TRUNC(col)`, `col + 0`, `NVL(col, ...)`.
- **Implicit type conversion**: a `VARCHAR2` column compared with a number is converted with `TO_NUMBER` on the column side, which disables the index. The plan's predicate section shows `INTERNAL_FUNCTION` or `TO_NUMBER`.
- **A leading wildcard**: `LIKE '%smith'` cannot range-scan a B-tree.
- **`IS NULL` on a single-column B-tree**: entries whose key columns are all null are not stored, so the index cannot find them. A composite index with a non-null second column (or a constant, such as `(col, 0)`) can.
- **The optimizer is right**: the predicate is not selective enough, or the clustering factor makes the table visits more expensive than a full scan. Check E-Rows against A-Rows as in [Part 2](/blog/oracle-performance-investigation/) before you argue with it.
- **The estimate is wrong**: stale statistics or missing histograms ([Part 5](/blog/oracle-optimizer-statistics/), [Part 7](/blog/oracle-histograms/)).

## Adding an index safely: invisible first

An invisible index is maintained by DML but ignored by the optimizer unless a session sets `optimizer_use_invisible_indexes` to `TRUE`. That lets you build an index in production and test it on the real data without changing anyone else's plans:

```sql
CREATE INDEX ord_status_created_ix ON orders (status, created_at) INVISIBLE ONLINE;

ALTER SESSION SET optimizer_use_invisible_indexes = TRUE;
-- run the target queries; compare plans, buffer gets and elapsed time
-- also run the table's other frequent queries, to catch plans that get worse

ALTER INDEX ord_status_created_ix VISIBLE;
```

`ONLINE` lets DML continue during the build. The guide notes that build time grows with the table size and the concurrent DML, so start it at a quiet time.

## Dropping an index safely

Oracle tracks index usage automatically. `DBA_INDEX_USAGE` holds cumulative figures such as `TOTAL_ACCESS_COUNT`, `TOTAL_EXEC_COUNT` and `LAST_USED`, flushed from memory every fifteen minutes:

```sql
SELECT i.owner, i.index_name, i.table_name, u.total_access_count, u.last_used
FROM   dba_indexes i
LEFT   JOIN dba_index_usage u ON u.owner = i.owner AND u.name = i.index_name
WHERE  i.owner = 'SALES'
ORDER  BY u.last_used NULLS FIRST;
```

An index with no usage after a full business cycle (including month-end and year-end jobs) is a candidate, but not proof: it may enforce a constraint, protect a foreign key from locking, or be used by a job that runs once a quarter. Make it invisible first, wait through another cycle, then drop it. Making it visible again is instant; recreating a large index is not.

## Maintenance myths

- **Regular rebuilds are rarely needed.** B-tree indexes reuse space as they go. Rebuild or coalesce after a mass delete that will not be followed by inserts into the same key range, or to move or compress an index. The guide compares the two: a rebuild needs more space but can shrink the tree's height; a coalesce frees leaf blocks in place.
- **Compression is often worth it.** Prefix compression (`COMPRESS n`) suits non-unique indexes with many repeated leading values. Advanced index compression (`COMPRESS ADVANCED LOW` or `HIGH`) works on most B-trees but needs the Advanced Compression option. Smaller indexes mean fewer reads.

## Automatic indexing

Oracle's automatic indexing creates candidate indexes as invisible, verifies them against the workload, makes the useful ones visible and drops auto indexes that go unused. The 26ai licensing manual lists it as available only on Exadata (Enterprise Edition on Exadata and Exadata Database Service), and the Administrator's Guide also says it requires the Real Application Testing option. If you have it, the same principles apply: it is still choosing the smallest useful set.

## Summary

- Every index costs DML, redo, space and plan stability; keep the smallest set that serves the important queries.
- Index selective predicates on large tables (check the clustering factor), join columns, and foreign keys on parents that see deletes or key updates.
- Order composite indexes with equality columns before range columns, and the most widely used column first.
- Bitmap indexes belong in read-mostly warehouses, not OLTP tables with concurrent DML.
- Add indexes invisible and test them; check `DBA_INDEX_USAGE` and make an index invisible before you drop it.

Next, Part 7 explains histograms: how Oracle sees skewed data, the four kinds of histogram, and when one helps or hurts.

Sources: [Managing indexes](https://docs.oracle.com/en/database/oracle/oracle-database/26/admin/managing-indexes.html) · [Indexes and index-organized tables](https://docs.oracle.com/en/database/oracle/oracle-database/26/cncpt/indexes-and-index-organized-tables.html) · [CREATE INDEX](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/CREATE-INDEX.html) · [DBMS_AUTO_INDEX](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_AUTO_INDEX.html) · [Licensing information](https://docs.oracle.com/en/database/oracle/oracle-database/26/dblic/Licensing-Information.html)
