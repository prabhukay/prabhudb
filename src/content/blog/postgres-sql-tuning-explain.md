---
title: 'SQL tuning in PostgreSQL: reading EXPLAIN ANALYZE and fixing the plan'
description: 'Part 2 of PostgreSQL performance, from first look to schema design. How to read EXPLAIN ANALYZE output, compare estimated and actual rows, recognize scan and join types and spills to disk, apply the rewrites that fix the most common problems, and catch slow plans in production with auto_explain.'
pubDate: 2026-12-26
tags: ['postgres', 'sql-tuning']
---

[Part 1](/blog/postgres-tuning-101/) ended with a short list of statements that consume most of the database time. This part is about finding out why one of them is expensive, by reading its execution plan.

The examples use two tables you can build on a test database:

```sql
CREATE TABLE customers (
  customer_id bigint PRIMARY KEY,
  email       text NOT NULL UNIQUE,
  country     text NOT NULL
);
INSERT INTO customers
SELECT g, 'user' || g || '@example.com', (ARRAY['US','IN','DE','BR','JP'])[1 + g % 5]
FROM generate_series(1, 100000) AS g;

CREATE TABLE orders (
  order_id    bigint PRIMARY KEY,
  customer_id bigint NOT NULL REFERENCES customers,
  status      text NOT NULL,
  amount      numeric(10,2) NOT NULL,
  created_at  timestamptz NOT NULL
);
INSERT INTO orders
SELECT g, 1 + (g::bigint * 7919) % 100000,
       CASE WHEN g % 100 = 0 THEN 'pending' ELSE 'shipped' END,
       (g % 500) + 0.99,
       timestamptz '2026-01-01' + g * interval '30 seconds'
FROM generate_series(1, 1000000) AS g;

CREATE INDEX orders_customer_id_idx ON orders (customer_id);
CREATE INDEX orders_created_at_idx  ON orders (created_at);
VACUUM ANALYZE customers, orders;
```

## EXPLAIN and EXPLAIN ANALYZE

`EXPLAIN` shows the chosen plan and its estimates without running the statement. `EXPLAIN ANALYZE` runs it and adds real time, real row counts and how many times each step ran. `BUFFERS` adds the blocks each step found in shared buffers (`hit`) or read from outside them (`read`). Since PostgreSQL 18, `EXPLAIN ANALYZE` includes buffer counts automatically; `EXPLAIN (ANALYZE, BUFFERS)` works on every release.

Because `ANALYZE` executes the statement, an `UPDATE` or `DELETE` really changes data. Wrap it in a transaction you roll back, as the documentation advises:

```sql
BEGIN;
EXPLAIN (ANALYZE, BUFFERS)
UPDATE orders SET amount = amount * 1.1 WHERE customer_id = 4242;
ROLLBACK;
```

Per-node timing has overhead, which the docs say "can be significant" on systems with slow clock calls, and the reported time excludes sending rows to the client. PostgreSQL 19 adds `EXPLAIN (ANALYZE, IO)` to report asynchronous I/O activity for scans.

## Reading a plan

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT o.order_id, o.amount
FROM   orders o JOIN customers c USING (customer_id)
WHERE  c.country = 'JP'
AND    o.created_at >= '2026-03-01' AND o.created_at < '2026-03-02';
```

```
 Hash Join  (cost=2323.59..2449.31 rows=579 width=14) (actual time=11.337..12.230 rows=576 loops=1)
   Hash Cond: (o.customer_id = c.customer_id)
   Buffers: shared hit=851 read=9
   ->  Index Scan using orders_created_at_idx on orders o  (cost=0.42..118.52 rows=2905 width=22) (actual time=0.020..0.411 rows=2880 loops=1)
         Index Cond: ((created_at >= '2026-03-01 00:00:00+00'::timestamp with time zone) AND ...)
         Buffers: shared hit=27 read=9
   ->  Hash  (cost=2074.00..2074.00 rows=19933 width=8) (actual time=11.221..11.221 rows=20000 loops=1)
         Buckets: 32768  Batches: 1  Memory Usage: 1038kB
         Buffers: shared hit=824
         ->  Seq Scan on customers c  (cost=0.00..2074.00 rows=19933 width=8) (actual time=0.010..8.446 rows=20000 loops=1)
               Filter: (country = 'JP'::text)
               Rows Removed by Filter: 80000
               Buffers: shared hit=824
 Planning Time: 1.097 ms
 Execution Time: 12.295 ms
```

A plan is a tree. The most indented nodes are scans, and rows flow upward into joins, sorts and aggregates. Read from the innermost lines up, asking at each node how many rows came in and went out.

- **cost** is the planner's estimate in arbitrary units and includes all child nodes. Use it to compare plans, not as a time.
- **rows** in the first parenthesis is the estimate; in the `actual` parenthesis it is what happened.
- **actual time** is in milliseconds, to the first row and to the last.
- **loops** is how many times the node ran. Time and rows are per loop, so multiply by `loops` for totals.
- **Buffers** include the node's children.

Here the estimates are close (579 versus 576 joined rows, 19,933 versus 20,000 customers). About 8 ms of the 12 ms is the sequential scan reading all 824 blocks of `customers` to keep one row in five. That is a reasonable plan.

PostgreSQL 18 and later print actual rows with two decimals (`rows=576.00`), since a per-loop average is often not a whole number, and add an `Index Searches` line to index scan nodes. The plans here came from an older release.

## Estimated versus actual rows

The most useful check in any plan is whether estimated rows are close to actual rows. Join methods and join order are chosen from the estimates, so a plan built on a 100-fold error is usually wrong.

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT * FROM customers WHERE lower(email) = 'user4242@example.com';
```

```
 Seq Scan on customers  (cost=0.00..2324.00 rows=500 width=32) (actual time=1.607..28.747 rows=1 loops=1)
   Filter: (lower(email) = 'user4242@example.com'::text)
   Rows Removed by Filter: 99999
   Buffers: shared hit=824
```

The planner estimated 500 rows and found one. It has statistics on `email` but none on `lower(email)`, so it falls back to a fixed guess; inside a larger query, that error could pick the wrong join. `Rows Removed by Filter: 99999` is the other clue. An expression index ([Part 4](/blog/postgres-when-to-index/)) fixes both, because it also gives the planner statistics on the expression. Where estimates come from is the subject of [Part 3](/blog/postgres-planner-statistics/).

## Scan and join types

| Node | What it does | When it is right |
|---|---|---|
| Seq Scan | Reads every block of the table | Much of the table is needed, or the table is small |
| Index Scan | Walks the index, then fetches each matching row from the table | Few rows, or rows needed in index order |
| Index Only Scan | Answers from the index, visiting the table only for pages the visibility map does not mark all-visible | All needed columns are in the index and most of the table is all-visible |
| Bitmap Index Scan + Bitmap Heap Scan | Collects matching row locations, sorts them into physical order, reads each block once | A moderate number of rows, or several indexes combined with `BitmapOr` or `BitmapAnd` |

A **Nested Loop** runs its inner side once per outer row: ideal when the outer side is small and the inner side is indexed, so watch `loops` on the inner node. A **Hash Join** builds a hash table from the smaller input and probes it with the larger one. A **Merge Join** walks two inputs already sorted on the join key, often by indexes.

## Sorts and hashes that spill to disk

Each sort or hash node may use `work_mem` (4 MB by default) before writing temporary files; hash nodes may use `work_mem` times `hash_mem_multiplier` (default 2.0). The plan shows when the limit was hit:

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT customer_id, amount FROM orders ORDER BY amount DESC, customer_id;
```

```
 Sort  (cost=135082.34..137582.34 rows=1000000 width=14) (actual time=1091.998..1209.313 rows=1000000 loops=1)
   Sort Key: amount DESC, customer_id
   Sort Method: external merge  Disk: 24464kB
   Buffers: shared hit=8263 read=77, temp read=6116 written=6131
```

`external merge Disk` and the `temp` buffers mean the sort spilled. After `SET work_mem = '64MB'` the same query used `quicksort Memory: 63639kB` and took 0.99 s instead of 1.25 s. For hash joins, `Batches` above 1 means the same. Raise `work_mem` for the session or role that needs it, not the whole server, because every sort and hash node in every connection may use that much ([Part 7](/blog/postgres-memory-checkpoints-connections/)). Often the better fix is sorting fewer rows.

## Rewrites that fix common problems

**Keep the column bare.** `WHERE created_at::date = date '2026-03-01'` cannot use the index on `created_at`; it scanned all one million orders in 42 ms. The range `WHERE created_at >= '2026-03-01' AND created_at < '2026-03-02'` used an index-only scan and took 0.5 ms. The cast also depends on the session's `TimeZone`, so different clients can get different answers.

**OR across tables.** In a join of `orders` and `customers`, `WHERE c.email = 'user4242@example.com' OR o.order_id = 77` cannot use either index, because no single scan can apply it. The plan hashed both full tables and filtered the join, in 148 ms. Written as two queries combined with `UNION`, each branch used its own index, in 0.3 ms. OR on one column, such as `customer_id = 1 OR customer_id = 2`, is clearer as `IN (1, 2)` and is already handled well with a `BitmapOr`.

**NOT EXISTS instead of NOT IN.** If the subquery returns any NULL, `NOT IN` yields null rather than true, and the query silently returns nothing. The planner has to respect that:

```sql
EXPLAIN SELECT count(*) FROM customers c
WHERE  c.customer_id NOT IN (SELECT o.customer_id FROM orders o);
```

```
   ->  Parallel Index Only Scan using customers_pkey on customers c  (cost=0.29..619606291.79 rows=20833 width=0)
         Filter: (NOT (SubPlan 1))
         SubPlan 1
           ->  Materialize  (cost=0.00..27241.00 rows=1000000 width=8)
```

When the subquery result fits in `work_mem`, PostgreSQL hashes it, which is fast. When it does not, as here, it rescans one million materialized rows for each customer, at an estimated cost of 619 million. `WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)` became a parallel hash anti join and finished in 0.1 s. PostgreSQL 19 can convert `NOT IN` to an anti join itself when NULLs are not present, but `NOT EXISTS` is correct and fast on every release.

**Keyset pagination instead of OFFSET.** Rows skipped by `OFFSET` "still have to be computed inside the server", in the docs' words. `ORDER BY order_id LIMIT 20 OFFSET 500000` walked 500,020 index entries to return 20 rows, in 98 ms. Remembering the last key, `WHERE order_id > 500000 ORDER BY order_id LIMIT 20` read 4 blocks in 0.03 ms, and stays that fast on any page.

**CTEs.** Since PostgreSQL 12, a non-recursive, side-effect-free `WITH` query referenced once is folded into the outer query, so filters reach the base table. `WITH recent AS (SELECT * FROM orders WHERE created_at >= '2026-03-01') SELECT * FROM recent WHERE customer_id = 4242` became a bitmap scan on `orders_customer_id_idx`. With `AS MATERIALIZED`, the plan scanned about 830,000 rows into a `CTE Scan` and filtered afterward. Use `MATERIALIZED` deliberately, for example so an expensive function runs once for a CTE referenced twice.

## Prepared statements: generic and custom plans

A prepared statement, from `PREPARE`, PL/pgSQL or a driver, runs with either a custom plan built for each set of parameter values or one generic plan reused for all. With `plan_cache_mode = auto`, the default, the first five executions use custom plans; after that PostgreSQL switches to the generic plan if its estimated cost is not much higher than their average. That hurts when skewed data needs a different plan for some values.

```sql
PREPARE orders_by_customer(bigint) AS
  SELECT order_id, amount FROM orders WHERE customer_id = $1;
-- after six EXECUTEs:
EXPLAIN EXECUTE orders_by_customer(7);   -- "customer_id = $1" means a generic plan
SELECT name, generic_plans, custom_plans FROM pg_prepared_statements;
```

If a statement turns slow after five executions, test with `SET plan_cache_mode = force_custom_plan`. PostgreSQL 19 adds `generic_plan_calls` and `custom_plan_calls` to `pg_stat_statements`, so the split is visible for every statement.

## auto_explain: plans from production

The slow execution you need often happened at night, with unknown values. `auto_explain` logs the plan of any statement slower than `auto_explain.log_min_duration` (default `-1`, off). Load it through `session_preload_libraries` or `shared_preload_libraries`, or for a test:

```sql
LOAD 'auto_explain';
SET auto_explain.log_min_duration = '500ms';
SET auto_explain.log_analyze = on;
SET auto_explain.log_buffers = on;
SET auto_explain.log_timing = off;
```

The docs warn that `log_analyze` times every node of every statement, logged or not, which "can have an extremely negative impact on performance". Turning off `log_timing` keeps the actual row counts, which matter most, at a lower cost, and `auto_explain.sample_rate` explains only a fraction of statements.

## Comparing a fast and a slow copy

When a query is fast in one environment and slow in another, compare. Run `EXPLAIN (ANALYZE, BUFFERS, SETTINGS)` with the same values on both; `SETTINGS` lists planner settings that differ from the defaults. Find the first node, reading upward, where the plans diverge, and compare its estimated rows. Then compare what produced them: `reltuples` and `relpages` in `pg_class`, the column's rows in `pg_stats`, and the indexes. The cause is nearly always in the data, the statistics or a setting.

## Summary

- `EXPLAIN ANALYZE` runs the statement: wrap DML in `BEGIN` and `ROLLBACK`, and use `BUFFERS` (automatic since PostgreSQL 18).
- Read plans from the inside up, multiply per-loop figures by `loops`, and compare estimated with actual rows first.
- `external merge Disk` or hash `Batches` above 1 means a spill past `work_mem`.
- Keep columns bare, prefer `NOT EXISTS` to `NOT IN`, page by key, and use `MATERIALIZED` on purpose.
- Check generic versus custom plans, and capture production plans with `auto_explain`.

Next, Part 3 looks at where row estimates come from: `pg_stats`, `ANALYZE`, statistics targets and extended statistics for correlated columns.

Sources: [Using EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html) · [EXPLAIN](https://www.postgresql.org/docs/current/sql-explain.html) · [auto_explain](https://www.postgresql.org/docs/current/auto-explain.html) · [PREPARE](https://www.postgresql.org/docs/current/sql-prepare.html) · [pg_prepared_statements](https://www.postgresql.org/docs/current/view-pg-prepared-statements.html) · [Query planning](https://www.postgresql.org/docs/current/runtime-config-query.html) · [Resource consumption](https://www.postgresql.org/docs/current/runtime-config-resource.html) · [Index-only scans](https://www.postgresql.org/docs/current/indexes-index-only-scans.html) · [WITH queries](https://www.postgresql.org/docs/current/queries-with.html) · [LIMIT and OFFSET](https://www.postgresql.org/docs/current/queries-limit.html) · [Subquery expressions](https://www.postgresql.org/docs/current/functions-subquery.html) · [pg_stat_statements](https://www.postgresql.org/docs/current/pgstatstatements.html) · [Release 19](https://www.postgresql.org/docs/current/release-19.html)
