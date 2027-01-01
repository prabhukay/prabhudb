---
title: 'Finding and fixing slow MySQL queries: statement digests, the sys schema and EXPLAIN ANALYZE'
description: 'Part 2 of MySQL for DBAs: InnoDB internals to replication. A top-down method that ranks statements with performance_schema digests and the sys schema, and uses the slow query log for what it is good at. Reading plans with EXPLAIN, FORMAT=TREE and EXPLAIN ANALYZE, comparing estimated and actual rows, and the rewrites that fix the most common problems.'
pubDate: 2026-12-31
tags: ['mysql', 'sql-tuning', 'observability']
---

"The database is slow" usually means a handful of statements are doing far more work than they need to. The hard part is finding them. A slow query log full of 10-second reports is easy to read, but on most busy servers the real cost is a statement that takes 25 milliseconds and runs 40 times a second, which never crosses any slow log threshold.

[Part 1](/blog/mysql-innodb-how-it-works/) covered how InnoDB stores and reads rows. This part is the method for finding the statements that consume the server and working out why. It uses the `orders` table from Part 1 (one million rows, `BIGINT` primary key) plus a 100,000-row `customers` table:

```sql
CREATE TABLE customers (
  customer_id INT          NOT NULL PRIMARY KEY,
  email       VARCHAR(100) NOT NULL,
  phone       VARCHAR(20)  NOT NULL,
  country     CHAR(2)      NOT NULL,
  created_at  DATETIME     NOT NULL,
  KEY ix_email (email),
  KEY ix_phone (phone)
);
SET SESSION cte_max_recursion_depth = 200000;
INSERT INTO customers
WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM s WHERE i < 100000)
SELECT i, CONCAT('Customer', i, '@Example.com'), CAST(5550000000 + i AS CHAR),
       ELT(1 + i % 5, 'US', 'IN', 'DE', 'GB', 'BR'),
       '2020-01-01' + INTERVAL (i % 2000) DAY
FROM s;
```

All timings are from a small test VM (4 vCPUs, 16 GB of memory) running MySQL 8.0.46 with a 128 MB buffer pool. Everything shown works the same way on 8.4.

## The method

1. **Define the problem in numbers**: which work, how slow, since when, compared with what baseline.
2. **Find the statements that consumed the time** in that window, ranked by total time, not by the slowest single execution.
3. **Read the plan** of the top statements and compare the optimizer's estimates with what actually happened.
4. **Change one thing**: a rewrite, an index ([Part 3](/blog/mysql-indexing-innodb/)), better statistics.
5. **Measure again** against the baseline, and keep the change only if the time for that work fell.

If the time went to waiting for locks rather than doing work, the lock columns below will show it, and [Part 4](/blog/mysql-locking-deadlocks/) takes over.

## Statement digests: where the time went

The Performance Schema normalizes every statement into a digest: literals become `?`, comments go, whitespace is tidied, and object names are kept. So `WHERE customer_id = 10` and `WHERE customer_id = 20` count as one statement. `performance_schema.events_statements_summary_by_digest` keeps cumulative counters per schema and digest, and it is on by default.

To try it, I reset the counters and ran a mixed workload from one session: 3,000 primary key lookups on `customers`, 300 lookups by email written as `LOWER(email) = ?`, 300 lookups by phone with the number unquoted, 30 lookups of orders by `customer_id`, and 30 "latest orders" queries with `ORDER BY created_at LIMIT 10`.

```sql
CALL sys.ps_truncate_all_tables(FALSE);   -- or TRUNCATE TABLE on individual summary tables
-- ... run the workload ...
SELECT LEFT(digest_text, 60)                AS digest_text,
       count_star,
       ROUND(sum_timer_wait / 1e12, 2)      AS total_s,
       ROUND(avg_timer_wait / 1e9, 2)       AS avg_ms,
       sum_rows_examined, sum_rows_sent,
       sum_no_index_used, sum_sort_rows
FROM   performance_schema.events_statements_summary_by_digest
WHERE  schema_name = 'lab'
ORDER  BY sum_timer_wait DESC
LIMIT  6;
```

```
+--------------------------------------------------------------+------------+---------+--------+-------------------+---------------+-------------------+---------------+
| digest_text                                                  | count_star | total_s | avg_ms | sum_rows_examined | sum_rows_sent | sum_no_index_used | sum_sort_rows |
+--------------------------------------------------------------+------------+---------+--------+-------------------+---------------+-------------------+---------------+
| SELECT `order_id` , `created_at` , `amount` FROM `orders` WH |         30 |    9.74 | 324.73 |          30000300 |           300 |                30 |           300 |
| SELECT `customer_id` FROM `customers` WHERE `LOWER` ( `email |        300 |    8.71 |  29.02 |          30000000 |           300 |                 0 |             0 |
| SELECT `order_id` , `amount` FROM `orders` WHERE `customer_i |         30 |    8.41 | 280.42 |          30000000 |           300 |                30 |             0 |
| SELECT `customer_id` , `email` FROM `customers` WHERE `phone |        300 |     6.5 |  21.67 |          30000000 |           300 |               300 |             0 |
| SELECT `customer_id` , `email` , `country` FROM `customers`  |       3000 |    0.34 |   0.11 |              3000 |          3000 |                 0 |             0 |
+--------------------------------------------------------------+------------+---------+--------+-------------------+---------------+-------------------+---------------+
```

Timer columns are in picoseconds, hence the divisions. The ratio that matters most is `sum_rows_examined / sum_rows_sent`. Every one of the top four statements read 100,000 or a million rows to return one or ten. The primary key lookup, which ran ten times as often as any of them, examined exactly one row per call and cost 0.34 seconds in total.

The `query_sample_text` column holds one real statement with its literals, which is what you need to run `EXPLAIN`. The table has a fixed number of rows (`performance_schema_digests_size`, sized automatically at startup; 10,000 on the test server). When it fills up, new digests are counted in a single row with a `NULL` digest. If that row is large, raise the size at the next restart:

```sql
SELECT count_star, ROUND(sum_timer_wait / 1e12, 1) AS total_s
FROM   performance_schema.events_statements_summary_by_digest
WHERE  digest IS NULL;
```

## The sys schema views

The sys schema wraps the same data in friendlier views. `sys.statement_analysis` is sorted by total latency and formats times for you:

```sql
SELECT LEFT(query, 60) AS query, exec_count, total_latency, avg_latency,
       rows_examined_avg, rows_sent_avg, full_scan
FROM   sys.statement_analysis
WHERE  db = 'lab'
ORDER  BY total_latency DESC
LIMIT  6;
```

```
+--------------------------------------------------------------+------------+---------------+-------------+-------------------+---------------+-----------+
| query                                                        | exec_count | total_latency | avg_latency | rows_examined_avg | rows_sent_avg | full_scan |
+--------------------------------------------------------------+------------+---------------+-------------+-------------------+---------------+-----------+
| SELECT `order_id` , `created_a ...  ORDER BY `created_at` LI |         30 | 9.74 s        | 324.73 ms   |           1000010 |            10 | *         |
| SELECT `customer_id` FROM `cus ...  WHERE `LOWER` ( `email`  |        300 | 8.71 s        | 29.02 ms    |            100000 |             1 |           |
| SELECT `order_id` , `amount` F ... rders` WHERE `customer_id |         30 | 8.41 s        | 280.42 ms   |           1000000 |            10 | *         |
| SELECT `customer_id` , `email` ...  `customers` WHERE `phone |        300 | 6.50 s        | 21.67 ms    |            100000 |             1 | *         |
| SELECT `customer_id` , `email` ... omers` WHERE `customer_id |       3000 | 335.55 ms     | 111.85 us   |                 1 |             1 |           |
+--------------------------------------------------------------+------------+---------------+-------------+-------------------+---------------+-----------+
```

`sys.statements_with_full_table_scans` lists statements that used no index, or no good index, sorted by how often that happened:

```sql
SELECT LEFT(query, 60) AS query, exec_count, no_index_used_count,
       no_index_used_pct, rows_examined_avg
FROM   sys.statements_with_full_table_scans
WHERE  db = 'lab';
```

It listed three statements here, and one is missing: `LOWER(email) = ?` read every entry of the `ix_email` index, a full index scan, which these counters do not treat as "no index used". So use this view as a quick list of candidates, and rank by `rows_examined_avg` against `rows_sent_avg` in `statement_analysis` to catch the rest. Other useful views: `sys.statements_with_sorting`, `sys.statements_with_temp_tables` (look at `disk_tmp_tables`), and `sys.statements_with_errors_or_warnings`.

Each sys view has an `x$` twin (for example `sys.x$statement_analysis`) that returns raw numbers instead of formatted strings, which is what you want when sorting or storing the results.

## The slow query log, and what it misses

The slow query log records each statement that runs longer than `long_query_time` seconds (default 10, resolution in microseconds). The time to acquire initial locks is not counted as execution time. For the test I set:

```sql
SET GLOBAL slow_query_log_file = '/var/lib/mysql/slow.log';
SET GLOBAL long_query_time = 0.05;      -- 50 ms; affects new connections
SET GLOBAL slow_query_log = ON;
SET GLOBAL log_slow_extra = ON;         -- adds per-statement read, sort and temp table counters (FILE output)
```

and summarized it with `mysqldumpslow`, sorted by total time:

```bash
mysqldumpslow -s t -t 3 /var/lib/mysql/slow.log
```

```
Count: 30  Time=0.32s (9s)  Lock=0.00s (0s)  Rows=10.0 (300), root[root]@localhost
  SELECT order_id, created_at, amount FROM orders WHERE created_at >= 'S' ORDER BY created_at LIMIT N

Count: 30  Time=0.28s (8s)  Lock=0.00s (0s)  Rows=10.0 (300), root[root]@localhost
  SELECT order_id, amount FROM orders WHERE customer_id = N

Count: 4  Time=0.06s (0s)  Lock=0.00s (0s)  Rows=1.0 (4), root[root]@localhost
  SELECT customer_id FROM customers WHERE LOWER(email) = 'S'
```

Even with a 50 ms threshold, the log caught only 4 of the 300 email lookups and none of the phone lookups, which together cost 15 seconds, more than the two queries it did report. A 10-second default threshold would have caught nothing at all. That is the typical shape of a real problem.

Use the slow log for what it is good at: a per-execution record with the exact literals, the user and host, and a timestamp, which digests do not keep. `log_queries_not_using_indexes` adds unindexed queries regardless of time; pair it with `log_throttle_queries_not_using_indexes` so it cannot flood the disk. Setting `long_query_time = 0` logs everything, which is useful for a short capture window and expensive to leave on.

## What is running right now

For a live problem, start from the current sessions. `sys.session` joins the processlist with Performance Schema data:

```sql
SELECT conn_id, user, db, command, state, time,
       LEFT(current_statement, 50) AS current_statement,
       statement_latency, rows_examined
FROM   sys.session
WHERE  command = 'Query' AND conn_id <> CONNECTION_ID();
```

```
+---------+----------------+------+---------+-----------+------+----------------------------------------------------+-------------------+---------------+
| conn_id | user           | db   | command | state     | time | current_statement                                  | statement_latency | rows_examined |
+---------+----------------+------+---------+-----------+------+----------------------------------------------------+-------------------+---------------+
|      68 | root@localhost | lab  | Query   | executing |    2 | SELECT COUNT(*) FROM orders o  ...  '%zz%' AND c.e | 1.54 s            |             0 |
+---------+----------------+------+---------+-----------+------+----------------------------------------------------+-------------------+---------------+
```

`rows_examined` can read 0 while a statement is still running, as here, so do not take it as progress. To see the plan the running statement is using, without running it again:

```sql
EXPLAIN FOR CONNECTION 68;
```

`EXPLAIN FOR CONNECTION` needs the `PROCESS` privilege for another user's connection, and it cannot be combined with `ANALYZE`. In 8.4, `INFORMATION_SCHEMA.PROCESSLIST` is deprecated; use `performance_schema.processlist`, `SHOW PROCESSLIST` or `sys.session`.

## Reading the plan: EXPLAIN

Take the phone lookup, the most frequent full scan. Its sample text is `SELECT customer_id, email FROM customers WHERE phone = 5550012345`, and there is an index on `phone`:

```sql
EXPLAIN SELECT customer_id, email FROM customers WHERE phone = 5550012345;
SHOW WARNINGS;
```

```
+----+-------------+-----------+------------+------+---------------+------+---------+------+-------+----------+-------------+
| id | select_type | table     | partitions | type | possible_keys | key  | key_len | ref  | rows  | filtered | Extra       |
+----+-------------+-----------+------------+------+---------------+------+---------+------+-------+----------+-------------+
|  1 | SIMPLE      | customers | NULL       | ALL  | ix_phone      | NULL | NULL    | NULL | 99902 |    10.00 | Using where |
+----+-------------+-----------+------------+------+---------------+------+---------+------+-------+----------+-------------+
Warning | 1739 | Cannot use ref access on index 'ix_phone' due to type or collation conversion on field 'phone'
Warning | 1739 | Cannot use range access on index 'ix_phone' due to type or collation conversion on field 'phone'
```

The columns to read first in the traditional format:

| Column | What to look for |
|---|---|
| `type` | `ALL` is a full table scan; `index` is a full index scan; `range`, `ref`, `eq_ref` and `const` use the index to narrow the search |
| `possible_keys` / `key` | An index that is possible but not chosen, as here, is a clue worth chasing |
| `rows` × `filtered` | The optimizer's estimate of rows read, and the percentage it expects to survive the `WHERE` clause |
| `Extra` | `Using filesort`, `Using temporary` and `Using where` on a large row count are the expensive ones; `Using index` means a covering index ([Part 3](/blog/mysql-indexing-innodb/)) |

`SHOW WARNINGS` after `EXPLAIN` is worth the extra line: here it names the problem. `phone` is a `VARCHAR`, the literal is a number, so MySQL compares them as numbers, converting every `phone` value, and the index cannot be used.

## EXPLAIN FORMAT=TREE and EXPLAIN ANALYZE

`EXPLAIN FORMAT=TREE` shows the plan as a tree of iterators, read from the innermost line outward, each with an estimated cost and row count. It is the only format that shows hash joins. `EXPLAIN ANALYZE` runs the statement and adds what actually happened to each iterator:

```sql
EXPLAIN ANALYZE SELECT customer_id, email FROM customers WHERE phone = 5550012345;
```

```
-> Filter: (customers.phone = 5550012345)  (cost=10110 rows=9990) (actual time=5.48..51.4 rows=1 loops=1)
    -> Table scan on customers  (cost=10110 rows=99902) (actual time=0.126..40.3 rows=100000 loops=1)
```

`actual time=5.48..51.4` is the time in milliseconds to the first row and to the last row; `rows` is rows returned and `loops` is how many times the iterator ran. When `loops` is more than one, the time is an average per loop and `rows` is per loop too, so multiply by `loops` to get the totals.

Two warnings. `EXPLAIN ANALYZE` executes the statement, so on an expensive query it takes as long as the query, and it holds whatever locks the query takes while it runs. It accepts `SELECT`, `TABLE` and multi-table `UPDATE` and `DELETE` statements. On the 8.0.46 test server, a multi-table `UPDATE` under `EXPLAIN ANALYZE` left the rows unchanged, but analyze data-changing statements on a test copy anyway. And it always uses the tree format; asking for `FORMAT=TRADITIONAL` with it is an error.

## Estimated versus actual rows

The optimizer chooses join order and access paths from row estimates. When an estimate is badly wrong, the plan built on it usually is too, and `EXPLAIN ANALYZE` shows exactly where. I made `status = 'REFUND'` rare (1,003 orders out of a million; the other four statuses have about 250,000 each), added an index on `orders.customer_id`, and asked for refunds by US customers:

```sql
EXPLAIN ANALYZE
SELECT c.country, COUNT(*), SUM(o.amount)
FROM   orders o JOIN customers c ON c.customer_id = o.customer_id
WHERE  o.status = 'REFUND' AND c.country = 'US'
GROUP  BY c.country;
```

```
-> Group aggregate: count(0), sum(o.amount)  (cost=46226 rows=316) (actual time=1975..1975 rows=1 loops=1)
    -> Nested loop inner join  (cost=45230 rows=9965) (actual time=1.09..1973 rows=201 loops=1)
        -> Filter: (c.country = 'US')  (cost=10352 rows=9990) (actual time=0.134..53 rows=20000 loops=1)
            -> Table scan on c  (cost=10352 rows=99902) (actual time=0.128..43.9 rows=100000 loops=1)
        -> Filter: (o.`status` = 'REFUND')  (cost=2.49 rows=0.997) (actual time=0.0958..0.0958 rows=0.01 loops=20000)
            -> Index lookup on o using ix_customer (customer_id=c.customer_id)  (cost=2.49 rows=9.97) (actual time=0.0937..0.0949 rows=10 loops=20000)
```

Compare `rows` in the estimate with `rows` in the actual on each line:

- `c.country = 'US'`: estimated 9,990, actual 20,000. With no index or histogram on `country`, the optimizer fell back to a default guess of 10% for the equality.
- `o.status = 'REFUND'`: estimated 0.997 per loop (10% again), actual 0.01. Out by a factor of 100.
- The join: estimated 9,965 rows, actual 201.

Believing that 10% of orders are refunds, the optimizer started from customers and probed orders 20,000 times. The fix here is statistics, not an index: histograms tell the optimizer how values are distributed in a column without the write cost of an index ([Part 3](/blog/mysql-indexing-innodb/) compares the two).

```sql
ANALYZE TABLE orders    UPDATE HISTOGRAM ON status;
ANALYZE TABLE customers UPDATE HISTOGRAM ON country;
```

```
-> Group aggregate: count(0), sum(o.amount)  (cost=102432 rows=5) (actual time=556..556 rows=1 loops=1)
    -> Nested loop inner join  (cost=102411 rows=211) (actual time=1.1..556 rows=201 loops=1)
        -> Filter: (o.`status` = 'REFUND')  (cost=102041 rows=1056) (actual time=0.444..545 rows=1003 loops=1)
            -> Table scan on o  (cost=102041 rows=993020) (actual time=0.273..493 rows=1e+6 loops=1)
        -> Filter: (c.country = 'US')  (cost=0.25 rows=0.2) (actual time=0.01..0.01 rows=0.2 loops=1003)
            -> Single-row index lookup on c using PRIMARY (customer_id=o.customer_id)  (cost=0.25 rows=1) (actual time=0.00949..0.00952 rows=1 loops=1003)
```

Estimates now match: 1,056 refunds estimated against 1,003 actual, 211 join rows against 201. The optimizer scans orders once and probes customers 1,003 times by primary key. Run three times each with a warm cache, the query took 940 to 1,170 ms before and 230 to 500 ms after. A plan that is right but slow, like this table scan, is the next problem to solve, usually with an index.

## Rewrites that fix the common problems

Most expensive statements fall into a few patterns. Each of these was timed three times on the test server with a warm cache, measured inside the session with `NOW(6)` before and after the statement:

| Pattern | Before | After | Time before | Time after |
|---|---|---|---|---|
| Type conversion on an indexed column | `WHERE phone = 5550012345` | `WHERE phone = '5550012345'` | 23 to 24 ms | under 1 ms |
| Function on an indexed column | `WHERE LOWER(email) = 'customer777@example.com'` | `WHERE email = 'customer777@example.com'` | 30 to 34 ms | under 1 ms |
| Deep `OFFSET` pagination | `ORDER BY order_id LIMIT 20 OFFSET 900000` | `WHERE order_id > 900000 ORDER BY order_id LIMIT 20` | 135 to 221 ms | 1 to 4 ms |

Notes on each:

- **Type conversion.** Match the literal's type to the column's type. The same trap appears in joins between columns of different types or character sets, where `SHOW WARNINGS` after `EXPLAIN` shows the same 1739 warning.
- **Functions on columns.** The default collation in MySQL 8.x, `utf8mb4_0900_ai_ci`, is case-insensitive, so `email = 'CUSTOMER777@EXAMPLE.COM'` already finds `Customer777@Example.com`. The `LOWER()` added nothing but a full index scan. When you really need a function, such as `DATE(created_at) = '2026-03-01'`, rewrite it as a range (`created_at >= '2026-03-01' AND created_at < '2026-03-02'`) or use a functional index ([Part 3](/blog/mysql-indexing-innodb/)).
- **Deep OFFSET.** `OFFSET 900000` reads and throws away 900,000 rows. Keyset pagination remembers the last key the client saw and starts from there, so every page costs the same.
- **Missing index for the filter or sort.** The two `orders` queries at the top of the digest list need indexes on `customer_id` and `created_at`; [Part 3](/blog/mysql-indexing-innodb/) covers column order and covering indexes.

After each change, go back to the digest table, reset or take a new baseline, and confirm that the statement's total time fell.

## Summary

- Rank statements by total time in `events_statements_summary_by_digest` or `sys.statement_analysis`, and compare rows examined with rows sent.
- The slow query log misses frequent, moderately slow statements; in the test it caught 4 of 600 statements that cost 15 seconds together.
- `sys.statements_with_full_table_scans` misses full index scans; check `rows_examined_avg` too.
- `EXPLAIN ANALYZE` runs the statement and shows estimated and actual rows per iterator; a large gap points to missing statistics or a misleading predicate.
- Fix type conversions, functions on indexed columns and deep `OFFSET` pagination before reaching for server settings.

Next, Part 3 covers how InnoDB secondary indexes work, how to choose column order and covering indexes, and how to add, test and drop indexes safely online.

Sources: [EXPLAIN statement](https://dev.mysql.com/doc/refman/8.4/en/explain.html) · [Performance Schema statement digests](https://dev.mysql.com/doc/refman/8.4/en/performance-schema-statement-digests.html) · [sys.statement_analysis](https://dev.mysql.com/doc/refman/8.4/en/sys-statement-analysis.html) · [sys.statements_with_full_table_scans](https://dev.mysql.com/doc/refman/8.4/en/sys-statements-with-full-table-scans.html) · [The slow query log](https://dev.mysql.com/doc/refman/8.4/en/slow-query-log.html) · [What is new in MySQL 8.4 since 8.0](https://dev.mysql.com/doc/refman/8.4/en/mysql-nutshell.html)
