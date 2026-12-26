---
title: 'VACUUM and autovacuum in PostgreSQL: dead rows, bloat and wraparound'
description: 'Part 5 of PostgreSQL performance, from first look to schema design. Why every UPDATE and DELETE leaves a dead row behind, what VACUUM and autovacuum do about it, how to tune autovacuum for large tables, how to measure dead rows and bloat, what holds cleanup back, and how freezing prevents transaction ID wraparound.'
pubDate: 2026-12-26
tags: ['postgres', 'sql-tuning', 'observability']
---

A PostgreSQL table that gets slower month after month, with the same queries and about the same number of rows, is often a table that is not vacuumed well enough. The rows the application sees have not grown; the rows PostgreSQL keeps on disk have. This part explains where those rows come from, what VACUUM and autovacuum do about them, and the checks that keep a busy table healthy.

## Why dead rows exist

PostgreSQL uses multiversion concurrency control (MVCC). In the words of the concurrency chapter, each SQL statement sees a snapshot of data as it was some time ago, so reading never blocks writing and writing never blocks reading. The price is that old row versions have to stay on disk while any snapshot might still need them.

An `UPDATE` writes a new row version and marks the old one as replaced; a `DELETE` marks the row as deleted. Once no transaction can see the old versions, they are **dead rows**: still on the page, still read by scans, still pointed to by index entries. Removing them is VACUUM's job.

A demo, with autovacuum switched off for this table only so the dead rows stay visible:

```sql
CREATE TABLE orders (
    order_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL,
    status      text   NOT NULL,
    amount      numeric(12,2) NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
) WITH (autovacuum_enabled = off);   -- demo only

INSERT INTO orders (customer_id, status, amount)
SELECT g % 5000, 'new', (g % 1000) + 0.99
FROM   generate_series(1, 200000) AS g;
CREATE INDEX orders_customer_ix ON orders (customer_id);
VACUUM ANALYZE orders;                              -- table is 13 MB

UPDATE orders SET status = 'shipped', updated_at = now()
WHERE  order_id % 2 = 0;

SELECT n_dead_tup, n_tup_upd, n_tup_hot_upd, last_autovacuum
FROM   pg_stat_user_tables
WHERE  relname = 'orders';
```

```
 n_dead_tup | n_tup_upd | n_tup_hot_upd | last_autovacuum
------------+-----------+---------------+-----------------
     100000 |    100000 |             0 |
```

The table still holds 200,000 current rows, but it has grown from 13 MB to 20 MB, and a third of the tuples on disk are dead.

## What VACUUM does, and what it does not

VACUUM makes dead-row space reusable, updates the **visibility map** that index-only scans rely on ([Part 4](/blog/postgres-when-to-index/)), and freezes old rows against wraparound (below). With `ANALYZE`, it also refreshes statistics.

```sql
VACUUM (VERBOSE) orders;
```

```
tuples: 100000 removed, 200000 remain, 0 are dead but not yet removable
index scan needed: 1667 pages from table (66.68% of total) had 100000 dead item identifiers removed
```

Afterwards `n_dead_tup` is zero, but the table is still 20 MB. Plain VACUUM keeps the space for future rows of the same table and returns it to the operating system only when whole pages at the end of the table are empty and a short exclusive lock is available. The `pgstattuple` extension shows where the space went:

```sql
CREATE EXTENSION IF NOT EXISTS pgstattuple;
SELECT table_len, tuple_count, dead_tuple_count, free_percent
FROM   pgstattuple('orders');
```

```
 table_len | tuple_count | dead_tuple_count | free_percent
-----------+-------------+------------------+--------------
  20480000 |      200000 |                0 |        31.33
```

Free space that new rows will fill is fine. It is **bloat** when the table never grows back into it. Plain VACUUM runs alongside reads and writes, so it should run often, not in a maintenance window.

## When autovacuum runs

The autovacuum launcher checks each database every `autovacuum_naptime` (default 1 minute) and starts up to `autovacuum_max_workers` workers (default 3). A table is vacuumed when its dead rows exceed:

```
vacuum threshold = Minimum(autovacuum_vacuum_max_threshold,
                           autovacuum_vacuum_threshold + autovacuum_vacuum_scale_factor * reltuples)
```

The defaults are 50 rows, a scale factor of 0.2 (20% of the table) and, since PostgreSQL 18, a cap of 100,000,000 rows. Inserts alone also trigger a vacuum, through `autovacuum_vacuum_insert_threshold` (1000) and `autovacuum_vacuum_insert_scale_factor` (0.2), which in current releases is applied to the unfrozen part of the table. `ANALYZE` has its own pair, `autovacuum_analyze_threshold` (50) and `autovacuum_analyze_scale_factor` (0.1), covered in [Part 3](/blog/postgres-planner-statistics/).

Twenty percent of a billion-row table is 200 million dead rows before the first vacuum. Set per-table values on large, busy tables rather than lowering the global defaults:

```sql
ALTER TABLE orders SET (autovacuum_vacuum_scale_factor  = 0.01,
                        autovacuum_vacuum_threshold     = 1000,
                        autovacuum_analyze_scale_factor = 0.02);
```

The `pg_stat_user_tables` query from the demo, without the filter and ordered by `n_dead_tup DESC`, shows which tables are falling behind.

Autovacuum cannot reach temporary tables, so the session that loads one should vacuum and analyze it. Partitioned parents hold no rows and are skipped, though their partitions are not; analyze the parent yourself.

## How fast autovacuum works

Autovacuum is throttled on purpose. Each page adds to a cost counter (`vacuum_cost_page_hit` 1, `vacuum_cost_page_miss` 2, `vacuum_cost_page_dirty` 20). At the limit (`autovacuum_vacuum_cost_limit`, default -1, which means `vacuum_cost_limit`, default 200) the worker sleeps for `autovacuum_vacuum_cost_delay` (2 ms). The limit is split among running workers. Manual `VACUUM` is not throttled, since `vacuum_cost_delay` defaults to 0.

If workers are always busy and dead rows still pile up, raise the cost limit, globally or per table. Raising `autovacuum_max_workers` alone does not help, because the same limit is then split more ways.

PostgreSQL 19 adds two levers. **Parallel autovacuum**: `autovacuum_max_parallel_workers` (default 0, off) and the per-table storage parameter `autovacuum_parallel_workers` let one autovacuum worker use parallel workers for the index phases. Each index gets at most one worker and must be larger than `min_parallel_index_scan_size`, so this helps tables with several large indexes. **Prioritization**: tables are ordered by a score built from transaction ID age, multixact age and the vacuum, insert and analyze thresholds, each with a weight such as `autovacuum_vacuum_score_weight` (default 1.0). The new view shows the scores:

```sql
SELECT * FROM pg_stat_autovacuum_scores;   -- PostgreSQL 19 and later
```

## HOT updates and fillfactor

A **heap-only tuple** (HOT) update is possible when it changes no indexed column (summarizing indexes such as BRIN aside) and the new version fits on the same page. No new index entries are written, and old versions can be pruned during normal page access, without waiting for VACUUM.

The `orders` update above changed only unindexed columns, yet `n_tup_hot_upd` was 0: the pages were full. Leaving free space with a lower `fillfactor` changes that. The same table and update, with `WITH (fillfactor = 80, autovacuum_enabled = off)` added to the `CREATE TABLE`:

```sql
SELECT relname, n_tup_upd, n_tup_hot_upd,
       round(100.0 * n_tup_hot_upd / nullif(n_tup_upd, 0), 1) AS hot_pct
FROM   pg_stat_user_tables
WHERE  relname IN ('orders', 'orders_ff');
```

```
  relname  | n_tup_upd | n_tup_hot_upd | hot_pct
-----------+-----------+---------------+---------
 orders    |    100000 |             0 |     0.0
 orders_ff |    100000 |         50008 |    50.0
```

Half the updates became HOT with 20% of each page kept free. Two levers raise the ratio: a lower `fillfactor` on frequently updated tables, and no indexes on columns that change, since one index on `updated_at` makes every such update non-HOT. `ALTER TABLE ... SET (fillfactor = ...)` affects only pages written afterwards.

## What holds VACUUM back

VACUUM can remove a dead row only when no transaction could still see it. The oldest snapshot still in use sets the **xmin horizon**, and anything newer must stay. With a `REPEATABLE READ` transaction left open in another session, a second update of the same rows followed by a vacuum reports:

```
tuples: 0 removed, 300000 remain, 100000 are dead but not yet removable
```

The routine vacuuming chapter names what holds the horizon back, with a query to find each:

```sql
-- 1. Long-running and idle-in-transaction sessions
SELECT pid, usename, state, xact_start, age(backend_xmin) AS xmin_age, left(query, 60) AS query
FROM   pg_stat_activity
WHERE  backend_xmin IS NOT NULL AND pid <> pg_backend_pid()
ORDER  BY age(backend_xmin) DESC;

-- 2. Replication slots, including ones nobody consumes any more
SELECT slot_name, slot_type, active, age(xmin) AS xmin_age, age(catalog_xmin) AS catalog_xmin_age
FROM   pg_replication_slots;

-- 3. Forgotten prepared transactions
SELECT gid, prepared, owner, age(transaction) AS xid_age
FROM   pg_prepared_xacts;
```

The usual culprit is a session `idle in transaction` for hours, which `idle_in_transaction_session_timeout` ([Part 7](/blog/postgres-memory-checkpoints-connections/)) can cap. A slot that nothing reads any more is the worst, because it holds the horizon back until someone drops it.

## Transaction ID wraparound and freezing

Transaction IDs are 32-bit and compared in a circle, so every table must be vacuumed at least once every two billion transactions. VACUUM **freezes** old rows so their transaction IDs no longer matter. It freezes rows older than `vacuum_freeze_min_age` (default 50 million transactions), and past `vacuum_freeze_table_age` (150 million) it scans every page not already all-frozen. Past `autovacuum_freeze_max_age` (200 million), autovacuum processes the table even if autovacuum is off, and lock conflicts do not cancel it. At `vacuum_failsafe_age` (1.6 billion), VACUUM drops its cost delay and skips non-essential work.

```sql
SELECT datname, age(datfrozenxid) AS xid_age,
       current_setting('autovacuum_freeze_max_age')::int AS freeze_max_age
FROM   pg_database
ORDER  BY 2 DESC;
```

`age(relfrozenxid)` in `pg_class` gives the same figure per table.

Alert long before two billion. PostgreSQL 19 starts warning when wraparound is less than 100 million transactions away (40 million before), and with fewer than three million left the server refuses to assign new transaction IDs. The documented recovery: resolve old prepared transactions, end long-running sessions, drop stale slots, then run a plain `VACUUM`, not `VACUUM FULL` or `VACUUM FREEZE`. No restart or single-user mode is needed.

## Removing bloat: VACUUM FULL and REPACK

To return space from a bloated table, it has to be rewritten. `VACUUM FULL` writes a new copy of the table and its indexes under an `ACCESS EXCLUSIVE` lock, blocking reads and writes for the whole run.

PostgreSQL 19 adds `REPACK`, which replaces both `VACUUM FULL` and `CLUSTER` (the old commands still work, and the docs now call `VACUUM FULL` deprecated). Its `CONCURRENTLY` option holds the exclusive lock only to swap the files at the end, and uses logical decoding to capture changes made meanwhile:

```sql
-- PostgreSQL 19 and later
REPACK (VERBOSE) orders;
REPACK (CONCURRENTLY) orders;
```

`REPACK (CONCURRENTLY)` needs a primary key or index-based replica identity, a table that is neither partitioned nor unlogged, no surrounding transaction block, and a free slot under `max_repack_replication_slots`. It is not MVCC-safe: a transaction using a snapshot from before it started sees the table as empty afterwards. Both forms need free disk space for the table plus its indexes.

Fix the cause first (the open transaction, the stale slot, settings too slow for the table), or the bloat returns.

## Watching a vacuum

A running vacuum reports its progress:

```sql
SELECT p.pid, p.relid::regclass AS table_name, p.phase,
       p.heap_blks_total, p.heap_blks_scanned, p.heap_blks_vacuumed,
       p.index_vacuum_count
FROM   pg_stat_progress_vacuum p;
```

An `index_vacuum_count` above 1 means the dead-row list filled its memory (`maintenance_work_mem`) and the indexes were scanned more than once. PostgreSQL 19 adds `started_by` (`manual`, `autovacuum`, `autovacuum_wraparound`) and `mode` (`normal`, `aggressive`, `failsafe`), and `pg_stat_progress_repack` covers `REPACK`, `CLUSTER` and `VACUUM FULL`. Since PostgreSQL 18, `pg_stat_user_tables` has `total_autovacuum_time`.

For history, use `log_autovacuum_min_duration` ([Part 7](/blog/postgres-memory-checkpoints-connections/)); in PostgreSQL 19 it covers only vacuums, and `log_autoanalyze_min_duration` covers analyzes.

## Summary

- Every `UPDATE` and `DELETE` leaves a dead row. VACUUM makes the space reusable but rarely shrinks the file.
- The default trigger is 20% of the table. Lower the scale factor per table for large, busy tables, and raise the cost limit if autovacuum cannot keep up.
- Watch `n_dead_tup`, `last_autovacuum` and the HOT update ratio; use `pgstattuple` to measure bloat.
- Long transactions, idle-in-transaction sessions, stale replication slots and prepared transactions stop cleanup. Find and end them before tuning anything else.
- Monitor `age(datfrozenxid)`. Wraparound is prevented by plain VACUUM, not by `VACUUM FULL`.
- Rewrite a bloated table with `VACUUM FULL`, or `REPACK (CONCURRENTLY)` on PostgreSQL 19, only after fixing what caused the bloat.

Next, Part 6 moves from maintenance to design: data types, keys, constraints and partitioning choices that make a schema fast from the start.

Sources: [Routine vacuuming](https://www.postgresql.org/docs/current/routine-vacuuming.html) · [Vacuuming parameters](https://www.postgresql.org/docs/current/runtime-config-vacuum.html) · [VACUUM](https://www.postgresql.org/docs/current/sql-vacuum.html) · [REPACK](https://www.postgresql.org/docs/current/sql-repack.html) · [Heap-only tuples](https://www.postgresql.org/docs/current/storage-hot.html) · [pgstattuple](https://www.postgresql.org/docs/current/pgstattuple.html) · [Progress reporting](https://www.postgresql.org/docs/current/progress-reporting.html) · [MVCC introduction](https://www.postgresql.org/docs/current/mvcc-intro.html) · [Release 19](https://www.postgresql.org/docs/current/release-19.html) · [Release 18](https://www.postgresql.org/docs/current/release-18.html)