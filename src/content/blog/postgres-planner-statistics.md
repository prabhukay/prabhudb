---
title: 'PostgreSQL planner statistics: ANALYZE, pg_stats and extended statistics'
description: 'Part 3 of PostgreSQL performance, from first look to schema design. What the planner knows about your tables, how to read pg_class and pg_stats, when ANALYZE and autovacuum refresh statistics, and how extended statistics fix estimates for correlated columns and expressions.'
pubDate: 2026-12-26
tags: ['postgres', 'sql-tuning']
---

In [Part 2](/blog/postgres-sql-tuning-explain/) the most useful line in every bad plan was the one where the estimated rows and the actual rows were far apart. The planner chooses scan types, join methods and join order from those estimates, and it builds them from statistics. When the numbers going in are wrong, a reasonable cost model still produces a bad plan.

This part covers what PostgreSQL stores about your data, when it refreshes it, and the few cases where you need to give it more.

## What the planner knows

| Statistics | What they hold | Where to see them |
|---|---|---|
| Table size | Estimated rows, pages and all-visible pages | `pg_class` (`reltuples`, `relpages`, `relallvisible`) |
| Per column | Null fraction, distinct values, most common values, histogram, physical correlation | `pg_stats` |
| Extended | Functional dependencies, distinct counts and common value combinations across columns, and statistics on expressions | `pg_stats_ext`, `pg_stats_ext_exprs` |

All three are approximate, even when freshly gathered. They are not the activity counters in `pg_stat_user_tables`; the planner does not use those, but autovacuum does, to decide when to refresh statistics.

The examples below use one table. Paste it into a test database:

```sql
CREATE TABLE customers (
    id      bigint PRIMARY KEY,
    zip     int    NOT NULL,
    city_id int    NOT NULL,
    status  text   NOT NULL,
    email   text   NOT NULL
);

INSERT INTO customers
SELECT i,
       i % 1000,              -- 1,000 zip codes
       (i % 1000) / 10,       -- each zip belongs to exactly one of 100 cities
       CASE WHEN i % 100 = 0 THEN 'closed' ELSE 'active' END,
       'User' || i || '@Example.com'
FROM   generate_series(1, 1000000) AS s(i);

ANALYZE customers;
```

## Table size: reltuples and relpages

```sql
SELECT relname, reltuples, relpages, relallvisible
FROM   pg_class
WHERE  relname = 'customers';
```

```
  relname  | reltuples | relpages | relallvisible
-----------+-----------+----------+---------------
 customers |     1e+06 |     9346 |             0
```

These are updated by `VACUUM`, `ANALYZE` and a few DDL commands such as `CREATE INDEX`, not on every insert. The planner compensates by reading the table's current size in pages, which is cheap, and scaling `reltuples` to it.

A `reltuples` of `-1` means the table has never been vacuumed or analyzed. `relallvisible` matters for index-only scans, covered in [Part 4](/blog/postgres-when-to-index/).

## Column statistics in pg_stats

`pg_stats` is the readable view over the `pg_statistic` catalog:

```sql
SELECT attname, null_frac, n_distinct, most_common_vals, most_common_freqs, correlation
FROM   pg_stats
WHERE  tablename = 'customers' AND attname IN ('id', 'status');
```

```
 attname | null_frac | n_distinct | most_common_vals | most_common_freqs | correlation
---------+-----------+------------+------------------+-------------------+-------------
 id      |         0 |         -1 |                  |                   |           1
 status  |         0 |          2 | {active,closed}  | {0.9903,0.0097}   |  0.98052394
```

The columns that matter most:

- **null_frac**: the fraction of rows where the column is null.
- **n_distinct**: a positive number is an estimated count of distinct values. A negative number is the count divided by the row count, negated, used when `ANALYZE` expects the count to grow with the table. `-1` means every value is distinct, as for a primary key.
- **most_common_vals** and **most_common_freqs**: the common values and the fraction of rows holding each.
- **histogram_bounds**: values that split the remaining (non-common) values into groups of roughly equal size.
- **correlation**: how closely the physical row order follows the column's sort order, from -1 to +1. Near ±1, an index range scan reads neighbouring rows from the same pages and is costed as cheaper.

For `status = 'closed'` the planner uses the listed frequency directly: 0.0097 × 1,000,000 is about 9,700 rows. A value not in the list gets an even share of the leftover frequency. A range such as `id < 50000` is estimated from the histogram bucket the constant falls in.

For two conditions on the same table, the planner assumes they are independent and multiplies their selectivities. On real data that assumption is often wrong, and extended statistics exist to fix it.

## When statistics are refreshed

`ANALYZE` reads a random sample of the table and takes only a read lock, so it runs alongside normal traffic.

Autovacuum runs `ANALYZE` on a table when the rows inserted, updated or deleted since the last analyze exceed:

```
autovacuum_analyze_threshold + autovacuum_analyze_scale_factor × reltuples
```

The defaults are 50 and 0.1, so a million-row table is analyzed after about 100,050 changed rows. This query shows how close each table is (it ignores per-table overrides):

```sql
SELECT s.relname,
       s.n_mod_since_analyze,
       current_setting('autovacuum_analyze_threshold')::int
         + current_setting('autovacuum_analyze_scale_factor')::float8
           * greatest(c.reltuples, 0) AS autoanalyze_after,
       s.last_analyze,
       s.last_autoanalyze
FROM   pg_stat_user_tables s
JOIN   pg_class c ON c.oid = s.relid
ORDER  BY s.n_mod_since_analyze DESC
LIMIT  20;
```

`last_analyze` is the last manual run and `last_autoanalyze` the last automatic one. On a very large table 10% can be too coarse: with ever-increasing timestamps, queries for "today" fall beyond the histogram's upper bound long before 10% of rows have changed. Lower the setting for that table alone:

```sql
ALTER TABLE customers SET (autovacuum_analyze_scale_factor = 0.01);
```

Three gaps autovacuum does not cover:

- **Partitioned tables.** Autovacuum analyzes each partition but never the partitioned parent, because the parent stores no rows. Analyze the parent after loading it and when the data distribution changes; in PostgreSQL 18 and later, `ANALYZE ONLY parent` skips re-analyzing the partitions.
- **Temporary tables.** Autovacuum cannot access them. Analyze them in the session that fills them.
- **Bulk loads.** Queries that run right after a large `COPY` or `INSERT ... SELECT` can beat autovacuum to the table. Run `ANALYZE` as the last step of the load.

The temporary table case is easy to reproduce:

```sql
CREATE TEMP TABLE stage AS SELECT * FROM customers WHERE id <= 200000;

EXPLAIN SELECT * FROM stage WHERE status = 'active';
--  Seq Scan on stage  (cost=0.00..3720.00 rows=720 width=80)

ANALYZE stage;

EXPLAIN SELECT * FROM stage WHERE status = 'active';
--  Seq Scan on stage  (cost=0.00..4420.00 rows=198040 width=45)
```

Without statistics the planner guessed 720 rows for 198,000.

## The statistics target

`default_statistics_target` (default 100) caps the entries in `most_common_vals` and `histogram_bounds` for each column. A higher target gives finer detail for irregular distributions, at the cost of a longer `ANALYZE`. Raise it per column, not globally:

```sql
ALTER TABLE customers ALTER COLUMN zip SET STATISTICS 1000;   -- 0 to 10000
ANALYZE customers;
```

`SET STATISTICS DEFAULT` reverts it in PostgreSQL 17 and later; older releases use `-1`.

Raise it for columns used in `WHERE` clauses with skewed distributions, after you have seen a misestimate on them. When a sample gets `n_distinct` badly wrong on a huge table, `ALTER TABLE ... ALTER COLUMN ... SET (n_distinct = ...)` overrides it at the next `ANALYZE`.

## Correlated columns: extended statistics

In the test table, `zip` decides `city_id`. The planner does not know that:

```sql
EXPLAIN ANALYZE
SELECT * FROM customers WHERE city_id = 42 AND zip = 421;
```

```
 Gather  (cost=1000.00..16597.00 rows=10 width=45) (actual time=0.452..29.920 rows=1000 loops=1)
   ->  Parallel Seq Scan on customers  (cost=0.00..15596.00 rows=4 width=45) (actual time=0.071..23.910 rows=333 loops=3)
         Filter: ((city_id = 42) AND (zip = 421))
```

It multiplied 1% (one city in 100) by 0.1% (one zip in 1,000) and estimated 10 rows for 1,000. In a join, an underestimate like this can be enough to choose a nested loop over a hash join. `CREATE STATISTICS` only creates a catalog entry; the next `ANALYZE` collects the data.

```sql
CREATE STATISTICS customers_city_zip_dep (dependencies) ON city_id, zip FROM customers;
ANALYZE customers;

EXPLAIN SELECT * FROM customers WHERE city_id = 42 AND zip = 421;
--  Gather  (cost=1000.00..16695.80 rows=998 width=45)
```

The three kinds do different jobs:

- **dependencies** records how far one column determines another. It is applied only to equality and `IN` conditions against constants, not to ranges or `LIKE`. It also assumes the conditions are compatible: `city_id = 42 AND zip = 999`, a combination that does not exist, is still estimated at 998 rows.
- **mcv** stores the most common combinations of values. It catches impossible combinations, but only for combinations in the list. With the default target of 100, the list holds at most 100 of this table's 1,000 combinations; tested on its own, the estimate for zip 421 fell back to 10 rows. Raising the target on the statistics object fixed both cases:

```sql
CREATE STATISTICS customers_city_zip_mcv (mcv) ON city_id, zip FROM customers;
ALTER STATISTICS customers_city_zip_mcv SET STATISTICS 1000;
ANALYZE customers;

EXPLAIN SELECT * FROM customers WHERE city_id = 42 AND zip = 999;
--  Gather  (cost=1000.00..16596.10 rows=1 width=45)
```

- **ndistinct** stores distinct counts for column combinations, for `GROUP BY`. Without it, `GROUP BY city_id, zip` was estimated at 100,000 groups; with it, 1,000. That estimate drives the choice between hashing and sorting, and the memory the plan expects to use.

```sql
CREATE STATISTICS customers_city_zip_nd (ndistinct) ON city_id, zip FROM customers;
ANALYZE customers;
```

`pg_stats_ext` shows what was collected. Create them for strongly related columns that queries filter or group on together, not for every pair. The planner does not yet use them for join selectivity. And analyze the whole table: `ANALYZE customers (zip)` with a column list cannot rebuild an object that also covers `city_id`, and warns about it.

## Statistics on expressions

A condition on an expression, such as `lower(email) = '...'`, has no column statistics to use, so the planner falls back to a default selectivity. On this table it estimated 5,000 rows for a query that returns one. In PostgreSQL 14 and later you can ask for statistics on the expression itself, without the write cost of an expression index:

```sql
CREATE STATISTICS customers_lower_email ON (lower(email)) FROM customers;
ANALYZE customers;

EXPLAIN SELECT * FROM customers WHERE lower(email) = 'user42@example.com';
--  Gather  (cost=1000.00..16596.10 rows=1 width=45)
```

An expression index gets the same statistics as a side effect, so you do not need both.

## Statistics across upgrades and restores

Before PostgreSQL 18, `pg_upgrade` and `pg_dump` did not carry planner statistics, and every table started without them until it was analyzed. PostgreSQL 18 changed that:

- `pg_upgrade` transfers most optimizer statistics. In 18, extended statistics were not included. Afterwards the docs recommend `vacuumdb --all --analyze-in-stages --missing-stats-only`, then `vacuumdb --all --analyze-only`.
- `pg_dump` and `pg_restore` gained `--statistics`, `--statistics-only` and `--no-statistics`, and functions such as `pg_restore_relation_stats()` load statistics directly.

PostgreSQL 19 adds `pg_restore_extended_stats()` and `pg_clear_extended_stats()`, and `pg_dump` can include restorable extended statistics. After any upgrade or restore, analyze tables with extended statistics if you are not sure they came across.

## Summary

- The planner estimates rows from `pg_class` (size) and `pg_stats` (per-column distribution), scaled to the table's current size.
- Autovacuum analyzes a table after about 10% of its rows change; lower the scale factor per table on very large tables with moving data.
- Analyze partitioned parents, temporary tables and freshly loaded tables yourself.
- Raise the statistics target per column, where a misestimate shows it is needed.
- Use `CREATE STATISTICS` for correlated columns and expressions, choose the kind for the query shape, and run `ANALYZE` after creating it.

Next, Part 4 turns to indexes: what each one costs, when it pays, and how to find the ones you can drop.

Sources: [Statistics used by the planner](https://www.postgresql.org/docs/current/planner-stats.html) · [Row estimation examples](https://www.postgresql.org/docs/current/row-estimation-examples.html) · [pg_stats](https://www.postgresql.org/docs/current/view-pg-stats.html) · [pg_stats_ext](https://www.postgresql.org/docs/current/view-pg-stats-ext.html) · [pg_class](https://www.postgresql.org/docs/current/catalog-pg-class.html) · [ANALYZE](https://www.postgresql.org/docs/current/sql-analyze.html) · [Routine vacuuming](https://www.postgresql.org/docs/current/routine-vacuuming.html) · [Vacuuming settings](https://www.postgresql.org/docs/current/runtime-config-vacuum.html) · [Query planning settings](https://www.postgresql.org/docs/current/runtime-config-query.html) · [ALTER TABLE](https://www.postgresql.org/docs/current/sql-altertable.html) · [CREATE STATISTICS](https://www.postgresql.org/docs/current/sql-createstatistics.html) · [ALTER STATISTICS](https://www.postgresql.org/docs/current/sql-alterstatistics.html) · [pg_upgrade](https://www.postgresql.org/docs/current/pgupgrade.html) · [System administration functions](https://www.postgresql.org/docs/current/functions-admin.html) · [Release 19](https://www.postgresql.org/docs/current/release-19.html)
