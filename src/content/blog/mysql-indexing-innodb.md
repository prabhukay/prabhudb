---
title: 'Indexing InnoDB tables: covering indexes, column order, histograms and online DDL'
description: 'Part 3 of MySQL for DBAs: InnoDB internals to replication. How secondary indexes carry the primary key, when a covering index removes table lookups, and how column order decides which queries an index serves. Invisible, descending and functional indexes, histograms as an alternative, finding unused and redundant indexes, and adding indexes online.'
pubDate: 2026-12-31
tags: ['mysql', 'sql-tuning']
---

Indexes are the fix for most of the expensive statements that [Part 2](/blog/mysql-explain-analyze-query-tuning/) found, and the cause of a different problem when they pile up. Every index you add makes some reads cheaper and every insert, delete and indexed update more expensive, uses buffer pool memory, and has to be built on a live table without blocking the application. A DBA needs to know which index a query can actually use, how to prove an index is unused before dropping it, and which `ALTER TABLE` operations are instant, online or blocking.

This part uses the one-million-row `orders` table and the 100,000-row `customers` table from [Part 1](/blog/mysql-innodb-how-it-works/) and Part 2. Timings come from a small test VM (4 vCPUs, 16 GB of memory) running MySQL 8.0.46 with a 128 MB buffer pool, each run three times with a warm cache.

## What every index costs

Before adding one, know the price. I loaded the same 500,000 rows into two copies of `orders`: one with only the primary key, one with five secondary indexes (`customer_id`; `customer_id, amount`; `status, created_at`; `created_at`; and a 60-character `note` column filled with hashes, so its index receives values in random order).

| Table | Load time | Data | Indexes |
|---|---|---|---|
| Primary key only | 4.4 s | 56 MB | 0 MB |
| Primary key + 5 secondary indexes | 13.6 s | 56 MB | 124 MB |

Three times the load time and more index than data. Every secondary index entry also stores the row's primary key, as [Part 1](/blog/mysql-innodb-how-it-works/) showed, so a long primary key multiplies this cost. And note the 8.4 default change: `innodb_change_buffering` is now `none` (it was `all` in 8.0), so changes to secondary index pages that are not in the buffer pool are no longer deferred by the change buffer. Check write-heavy tables with many indexes after an upgrade.

## Secondary indexes carry the primary key

An InnoDB secondary index entry holds the indexed columns plus the primary key columns. A query that needs any other column must take that primary key and look the row up in the clustered index: one extra B-tree descent per row. A query that needs only the indexed columns and the primary key never touches the table:

```sql
ALTER TABLE orders ADD INDEX ix_customer (customer_id);

EXPLAIN SELECT order_id FROM orders WHERE customer_id = 4242;
-- type: ref, key: ix_customer, Extra: Using index

EXPLAIN SELECT order_id, created_at, amount FROM orders WHERE customer_id = 4242;
-- type: ref, key: ix_customer, Extra: NULL
```

`Using index` in the `Extra` column means a covering index: the answer came from the index alone. `order_id` is not in the index definition, but it is the primary key, so it is in every entry.

## Covering indexes

For ten rows, the lookups do not matter. For tens of thousands of rows they dominate. This sums the amount for 5,000 customers, 50,000 orders, with only `ix_customer` available:

```sql
EXPLAIN ANALYZE SELECT SUM(amount) FROM orders WHERE customer_id BETWEEN 1 AND 5000;
```

```
-> Aggregate: sum(orders.amount)  (cost=74884 rows=1) (actual time=362..362 rows=1 loops=1)
    -> Index range scan on orders using ix_customer over (1 <= customer_id <= 5000), with index condition: (orders.customer_id between 1 and 5000)  (cost=64385 rows=104988) (actual time=56.9..359 rows=50000 loops=1)
```

Each of the 50,000 index entries leads to a primary key lookup to fetch `amount`. Adding `amount` to the index makes it covering:

```sql
ALTER TABLE orders ADD INDEX ix_cust_amount (customer_id, amount), ALGORITHM=INPLACE, LOCK=NONE;
```

```
-> Aggregate: sum(orders.amount)  (cost=30405 rows=1) (actual time=16.1..16.1 rows=1 loops=1)
    -> Filter: (orders.customer_id between 1 and 5000)  (cost=20340 rows=100652) (actual time=0.388..12.1 rows=50000 loops=1)
        -> Covering index range scan on orders using ix_cust_amount over (1 <= customer_id <= 5000)  (cost=20340 rows=100652) (actual time=0.386..9.21 rows=50000 loops=1)
```

Timed inside the session with `NOW(6)`, the query went from 212 to 918 ms to 12 to 13 ms. The new index cost 25.6 MB against 19.5 MB for `ix_customer` and took 1.4 seconds to build online.

Covering indexes are worth it for a few hot, high-volume queries. Do not widen every index to cover every query: each extra column makes the index larger and its maintenance more expensive. And a covering index does not help when a secondary index page was recently changed by another transaction: the docs note that InnoDB then checks the clustered index for the right row version instead of using the covering technique.

## Column order and the leftmost prefix

A composite index is sorted by its first column, then by the second within each value of the first, and so on. An index on `(status, created_at)` can serve:

- `WHERE status = ?`
- `WHERE status = ? AND created_at >= ?` (equality on the first column, range on the second: the best case)
- `WHERE status IN (?, ?) AND created_at >= ?`
- `ORDER BY created_at` within one `status`

It cannot normally serve `WHERE created_at >= ?` alone, because `created_at` values are spread across every `status`. The rule of thumb: equality columns first, then the one range or sort column. After a range condition, later columns can still filter inside the index but cannot narrow the scan.

```sql
ALTER TABLE orders ADD INDEX ix_status_created (status, created_at);
EXPLAIN SELECT COUNT(*) FROM orders WHERE status = 'PAID' AND created_at >= '2026-12-01';
-- type: range, key: ix_status_created, rows: 21006, Extra: Using where; Using index
```

MySQL 8.0.13 and later have one exception, the skip scan. When the leading column has few distinct values and the query uses only columns in the index, the optimizer runs one range scan per distinct leading value:

```sql
EXPLAIN SELECT COUNT(*) FROM orders
WHERE  created_at >= '2026-12-01' AND created_at < '2026-12-02';
-- type: range, key: ix_status_created, Extra: Using where; Using index for skip scan
```

`EXPLAIN ANALYZE` showed it reading 1,440 entries in under a millisecond. But the docs' conditions are strict: one table, no `GROUP BY` or `DISTINCT`, and the query must reference only columns in the index. Ask for `SUM(amount)` instead of `COUNT(*)` and the plan falls back to a full table scan:

```sql
EXPLAIN SELECT SUM(amount) FROM orders
WHERE  created_at >= '2026-12-01' AND created_at < '2026-12-02';
-- type: ALL, rows: 993020, Extra: Using where
```

So skip scan is a pleasant surprise, not an indexing strategy. The "latest orders" query from Part 2 needed its own index:

| Query | Without index on `created_at` | With `ix_created (created_at)` |
|---|---|---|
| `SUM(amount)` for one day | 164 to 258 ms, full scan | about 3.6 ms, range scan |
| `WHERE created_at >= ? ORDER BY created_at LIMIT 10` | about 191 ms, full scan and filesort | about 5 ms, reads 10 entries |

The second row is the pattern to look for: an index whose order matches `ORDER BY` lets MySQL stop after `LIMIT` rows instead of sorting the whole result.

## Descending indexes

Since 8.0, `DESC` in an index definition really stores that key part in descending order. That matters for mixed sort directions. With only `ix_created`, this query read the whole table and sorted it:

```sql
EXPLAIN SELECT order_id, created_at, amount FROM orders
ORDER BY created_at DESC, amount ASC LIMIT 5;
-- type: ALL, rows: 993020, Extra: Using filesort
```

An index with matching directions turns it into a five-entry index read:

```sql
ALTER TABLE orders ADD INDEX ix_created_desc_amount (created_at DESC, amount);
-- type: index, key: ix_created_desc_amount, rows: 5, Extra: Using index
```

For a single-direction sort, an ascending index already works in both directions, so you only need `DESC` when the directions are mixed.

## Functional indexes

[Part 2](/blog/mysql-explain-analyze-query-tuning/) rewrote `LOWER(email) = ?` to remove the function. When you cannot rewrite the query, index the expression. Functional key parts (8.0.13 and later) go in double parentheses and are implemented as hidden virtual generated columns:

```sql
ALTER TABLE customers ADD INDEX ix_email_domain ((SUBSTRING_INDEX(email, '@', -1)));

EXPLAIN SELECT COUNT(*) FROM customers
WHERE  SUBSTRING_INDEX(email, '@', -1) = 'example.org';
-- type: ref, key: ix_email_domain, rows: 1
```

The query has to use the same expression with the same arguments. Two traps from the docs: a functional key part on JSON needs a `CAST`, and `CAST()` returns the server default collation (`utf8mb4_0900_ai_ci`) while `->>` returns `utf8mb4_bin`, so the index may not match the query's comparison unless you add a `COLLATE` or write the query with the same `CAST`. Primary keys cannot contain functional key parts.

For date ranges, prefer the plain range rewrite (`created_at >= '2026-03-01' AND created_at < '2026-04-01'`) on an ordinary index: it serves every range query, while a functional index on `DATE_FORMAT(created_at, '%Y-%m')` serves only queries written exactly that way.

## Invisible indexes: test before you drop

Dropping a large index is quick; rebuilding it when you find out a monthly report needed it is not. An invisible index is still maintained on every write, and a unique invisible index still rejects duplicates, but the optimizer ignores it:

```sql
ALTER TABLE orders ALTER INDEX ix_created INVISIBLE;

SELECT index_name, is_visible
FROM   information_schema.statistics
WHERE  table_schema = 'lab' AND table_name = 'orders' AND index_name = 'ix_created';
```

After this, the one-day `SUM(amount)` query went back to a full table scan. To compare plans in one session without changing the index for anyone else:

```sql
SET SESSION optimizer_switch = 'use_invisible_indexes=on';
EXPLAIN SELECT SUM(amount) FROM orders WHERE created_at >= '2026-12-01' AND created_at < '2026-12-02';
-- type: range, key: ix_created
SET SESSION optimizer_switch = 'use_invisible_indexes=off';
```

The routine: make the candidate invisible, watch the digest table and slow log for a full business cycle (including month-end jobs), then drop it or make it visible again, which is instant. A primary key, or the unique `NOT NULL` index acting as one, cannot be made invisible. Queries with an index hint that names an invisible index fail with an error, which is a quick way to find them.

## Histograms instead of an index

[Part 2](/blog/mysql-explain-analyze-query-tuning/) fixed a bad join order with histograms on `orders.status` and `customers.country`, without adding an index. That is their purpose. A histogram records how values are distributed in a column, so the optimizer can estimate how many rows a filter keeps. Unlike an index, it costs nothing on writes, because it is built only when you run `ANALYZE TABLE`. Unlike an index, it cannot be used to find rows, and it goes stale as the data changes.

```sql
ANALYZE TABLE orders UPDATE HISTOGRAM ON status WITH 16 BUCKETS;   -- buckets 1 to 1024, default 100
ANALYZE TABLE orders DROP HISTOGRAM ON status;

SELECT schema_name, table_name, column_name,
       histogram->>'$."histogram-type"' AS type,
       histogram->>'$."sampling-rate"'  AS sampling_rate,
       histogram->>'$."last-updated"'   AS last_updated
FROM   information_schema.column_statistics;
```

When a column has no more distinct values than buckets, you get a `singleton` histogram with exact frequencies; otherwise `equi-height`. Large tables are sampled when the data would not fit in `histogram_generation_max_mem_size`; `sampling-rate` tells you how much was read.

Choosing between them:

| Use a histogram when | Use an index when |
|---|---|
| The column is filtered but the filter is not selective enough to use an index well, or its skew misleads join order | The filter is selective and you need to find the rows fast |
| Writes are heavy and another index is expensive | The column is used for joins, sorting or `LIMIT` |
| The distribution changes slowly | You need the estimate to track the data automatically |

For indexed columns, the optimizer estimates equality ranges by diving into the index, and the docs note that it prefers those range estimates to a histogram, so histograms on indexed columns rarely help. Histograms are not supported on JSON or spatial columns, on columns covered by a single-column unique index, or on encrypted and temporary tables.

New in 8.4: `ANALYZE TABLE ... UPDATE HISTOGRAM ON col AUTO UPDATE` makes later `ANALYZE TABLE` runs, and InnoDB's background recalculation of persistent statistics, refresh the histogram too. `MANUAL UPDATE` remains the default. On 8.0 you have to schedule the `ANALYZE TABLE ... UPDATE HISTOGRAM` yourself.

## Finding unused and redundant indexes

The sys schema has two views for this. `sys.schema_redundant_indexes` compares index definitions and reports indexes that duplicate, or are a leftmost prefix of, another index:

```sql
SELECT table_name, redundant_index_name, redundant_index_columns,
       dominant_index_name, dominant_index_columns, sql_drop_index
FROM   sys.schema_redundant_indexes
WHERE  table_schema = 'lab';
```

```
+------------+----------------------+-------------------------+---------------------+------------------------+-----------------------------------------------------+
| table_name | redundant_index_name | redundant_index_columns | dominant_index_name | dominant_index_columns | sql_drop_index                                      |
+------------+----------------------+-------------------------+---------------------+------------------------+-----------------------------------------------------+
| orders     | ix_customer          | customer_id             | ix_cust_amount      | customer_id,amount     | ALTER TABLE `lab`.`orders` DROP INDEX `ix_customer` |
+------------+----------------------+-------------------------+---------------------+------------------------+-----------------------------------------------------+
```

`sys.schema_unused_indexes` lists indexes with no recorded I/O in `performance_schema.table_io_waits_summary_by_index_usage`, and `sys.schema_index_statistics` shows rows read and changed per index:

```sql
SELECT * FROM sys.schema_unused_indexes WHERE object_schema = 'lab';

SELECT table_name, index_name, rows_selected, select_latency, rows_inserted, rows_updated
FROM   sys.schema_index_statistics
WHERE  table_schema = 'lab';
```

Both need care before anything is dropped:

- **Unused means unused since the counters started.** They live in memory and start from zero at server restart. In the test, they also restarted for `orders` after an `ALTER TABLE` on it: its primary key showed zero reads right after a long query workload. The docs say the view is meaningful only once the server "has been up and processing long enough that its workload is representative". Check uptime and recent DDL first, and check every replica, because a report may run only on one of them.
- **A redundant index may still have a job.** An index that a foreign key needs, or a unique index that enforces a constraint, must stay even if a wider index covers its columns. Read `redundant_index_non_unique` and the table's constraints.
- **Go through the invisible step** above instead of dropping directly.

## Online DDL: INSTANT, INPLACE and COPY

`ALTER TABLE` in InnoDB has three algorithms:

- **INSTANT** changes only metadata in the data dictionary. Adding or dropping a column, renaming a column, and setting a default are instant in 8.4, and `INSTANT` is the default for adding and dropping columns.
- **INPLACE** works without copying the table into a new one, and for many operations allows concurrent reads and writes (`LOCK=NONE`). Adding a secondary index is the important one.
- **COPY** builds a new copy of the table and blocks writes for the duration. Changing a column's data type needs it.

Always name the algorithm and lock level you expect. If the operation cannot be done that way, the statement fails at once instead of quietly falling back to a blocking copy. Results on the one-million-row `orders` table:

| Statement | Result |
|---|---|
| `ADD COLUMN channel VARCHAR(10) NULL, ALGORITHM=INSTANT` | 0.02 s |
| `ADD COLUMN region CHAR(2) NULL AFTER customer_id, ALGORITHM=INSTANT` | 0.02 s |
| `ADD INDEX ix_channel (channel), ALGORITHM=INSTANT` | `ERROR 1845: ALGORITHM=INSTANT is not supported for this operation. Try ALGORITHM=COPY/INPLACE.` |
| `ADD INDEX ix_channel (channel), ALGORITHM=INPLACE, LOCK=NONE` | 1.2 s, concurrent reads and writes permitted |
| `MODIFY note VARCHAR(200) NOT NULL, ALGORITHM=INPLACE, LOCK=NONE` (was `VARCHAR(100)`) | 0.007 s |
| `MODIFY amount DECIMAL(12,2) NOT NULL, ALGORITHM=INPLACE, LOCK=NONE` | `ERROR 1846: ALGORITHM=INPLACE is not supported. Reason: Cannot change column type INPLACE. Try ALGORITHM=COPY.` |
| `MODIFY amount DECIMAL(12,2) NOT NULL, ALGORITHM=COPY, LOCK=SHARED` | 15.6 s, writes blocked |
| `DROP COLUMN sales_channel, ALGORITHM=INSTANT` while an index used the column | `ERROR 1845` |

Notes on the less obvious rows:

- The `VARCHAR(100)` to `VARCHAR(200)` change was metadata-only because, in `utf8mb4`, both sizes need two length bytes. Growing a column across the 255-byte boundary (one length byte to two) needs a table copy.
- `DROP COLUMN ... ALGORITHM=INSTANT` failed because the same statement would also have had to drop an index on that column. Dropping the index first made the column drop instant.
- Each instant add or drop creates a row version, counted in `information_schema.innodb_tables.total_row_versions`. The limit is 64 row versions in 8.4 (255 from 9.1); after that, instant add and drop are refused until the table is rebuilt, which resets the count.

```sql
SELECT name, total_row_versions FROM information_schema.innodb_tables WHERE name = 'lab/orders';
```

The catch with "online" is the metadata lock. Even `LOCK=NONE` operations take an exclusive metadata lock briefly at the start and at the end. If a long transaction has touched the table, the `ALTER` waits for it, and every new query on the table queues behind the waiting `ALTER`. [Part 4](/blog/mysql-locking-deadlocks/) shows how to see that chain. Before any DDL on a busy table, check `information_schema.innodb_trx` for old transactions, and set a short `lock_wait_timeout` in the session that runs the DDL so it gives up instead of stalling the application. A large `INPLACE` index build also buffers concurrent changes in a temporary log limited by `innodb_online_alter_log_max_size`; if a busy table overflows it, the operation fails and has to be retried. Run large builds off-peak.

## Summary

- Every secondary index carries the primary key; add the extra columns a hot query reads and it becomes covering, which cut one test query from hundreds of milliseconds to 12 ms.
- Put equality columns first and the range or sort column last; skip scan helps only when the query is covered by the index.
- Use `DESC` key parts for mixed-direction sorts, functional indexes when you cannot rewrite the expression, and invisible indexes to test a drop.
- Histograms fix row estimates on non-indexed columns with no write cost; 8.4 can refresh them automatically with `AUTO UPDATE`.
- Treat `sys.schema_unused_indexes` as a lead, check uptime, replicas and constraints, and always state `ALGORITHM` and `LOCK` on `ALTER TABLE`.

Next, Part 4 covers InnoDB locking: record, gap and next-key locks, metadata locks, lock waits and how to read a deadlock.

Sources: [Clustered and secondary indexes](https://dev.mysql.com/doc/refman/8.4/en/innodb-index-types.html) · [InnoDB multi-versioning](https://dev.mysql.com/doc/refman/8.4/en/innodb-multi-versioning.html) · [CREATE INDEX](https://dev.mysql.com/doc/refman/8.4/en/create-index.html) · [Range optimization](https://dev.mysql.com/doc/refman/8.4/en/range-optimization.html) · [Invisible indexes](https://dev.mysql.com/doc/refman/8.4/en/invisible-indexes.html) · [Optimizer statistics](https://dev.mysql.com/doc/refman/8.4/en/optimizer-statistics.html) · [ANALYZE TABLE](https://dev.mysql.com/doc/refman/8.4/en/analyze-table.html) · [sys.schema_unused_indexes](https://dev.mysql.com/doc/refman/8.4/en/sys-schema-unused-indexes.html) · [sys.schema_redundant_indexes](https://dev.mysql.com/doc/refman/8.4/en/sys-schema-redundant-indexes.html) · [Online DDL operations](https://dev.mysql.com/doc/refman/8.4/en/innodb-online-ddl-operations.html) · [Online DDL performance and concurrency](https://dev.mysql.com/doc/refman/8.4/en/innodb-online-ddl-performance.html) · [What is new in MySQL 8.4 since 8.0](https://dev.mysql.com/doc/refman/8.4/en/mysql-nutshell.html)
