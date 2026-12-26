---
title: 'When to index in PostgreSQL, and when not to'
description: 'Part 4 of PostgreSQL performance, from first look to schema design. What every index costs in writes, WAL and HOT updates, which queries an index really helps, multicolumn order and skip scan, partial, expression and covering indexes, the other index types, and how to build, rebuild and drop indexes without blocking writes.'
pubDate: 2026-12-26
tags: ['postgres', 'sql-tuning']
---

Two opposite mistakes are common in PostgreSQL schemas: a table with an index on nearly every column, added one slow query at a time, and a busy table with only a primary key and unindexed foreign keys. The docs put the balance in one line: indexes "add overhead to the database system as a whole, so they should be used sensibly."

This part assumes you can read a plan ([Part 2](/blog/postgres-sql-tuning-explain/)) and that statistics are in order ([Part 3](/blog/postgres-planner-statistics/)).

The examples use two tables:

```sql
CREATE TABLE accounts (
    account_id bigint PRIMARY KEY,
    email      text   NOT NULL
);
INSERT INTO accounts
SELECT i, 'Customer' || i || '@Example.com' FROM generate_series(1, 100000) AS s(i);

CREATE TABLE orders (
    order_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id  bigint        NOT NULL REFERENCES accounts,
    status      text          NOT NULL,
    created_at  timestamptz   NOT NULL,
    total       numeric(10,2) NOT NULL
);
INSERT INTO orders (account_id, status, created_at, total)
SELECT 1 + (i::bigint * 7919) % 100000,
       CASE WHEN i % 200 = 0 THEN 'pending' ELSE 'shipped' END,   -- 0.5% pending
       timestamptz '2026-01-01' + i * interval '15 seconds',
       (i % 500) + 0.99
FROM   generate_series(1, 2000000) AS s(i);

VACUUM ANALYZE accounts, orders;
```

## What an index costs

An index is a second, sorted copy of some columns that PostgreSQL keeps in step with the table. That has four costs.

**Writes and WAL.** Every insert adds an entry to every index, and every index change is written to the WAL. Inserting 200,000 rows from `orders` into an empty copy of it:

| Indexes on the copy | WAL written | Time |
|---|---|---|
| None | 18.8 MB | 0.20 s |
| Four single-column B-trees | 74.5 MB | 1.20 s |

Measure it with `EXPLAIN (ANALYZE, WAL)` inside `BEGIN` and `ROLLBACK`. More WAL is also more to archive and replicate.

**Space, cache and planning.** Index pages compete with table pages for memory, and each index is one more path to cost for every query on the table.

**Lost HOT updates.** An update that changes no indexed column, and finds room on the same page, can be a heap-only tuple (HOT) update: no new index entries, and old row versions can be pruned during normal operation. An index on a column you update rules that out. On a 100,000-row test table with `fillfactor = 90`, updating 10,000 rows produced 10,000 HOT updates (`n_tup_hot_upd` in `pg_stat_user_tables`); after adding an index on the updated column, the same update produced none. BRIN indexes are the exception, and [Part 5](/blog/postgres-vacuum-autovacuum/) covers HOT and fillfactor in detail.

## When an index helps

**Selective predicates and joins.** Indexes are, in the docs' words, "more useful when only a few rows need be fetched". That includes the inner side of a nested loop join, probed once per outer row.

**Foreign keys.** PostgreSQL indexes the referenced side (it must be a primary key or unique), but it does **not** index the referencing column. Deleting a parent row, or updating its key, then scans the child table:

```sql
INSERT INTO accounts VALUES (100001, 'nobody@example.com');
BEGIN;
EXPLAIN (ANALYZE, COSTS OFF) DELETE FROM accounts WHERE account_id = 100001;
ROLLBACK;
-- no index on orders.account_id:  Trigger for constraint orders_account_id_fkey: time=130.623 calls=1
-- after the index in the next example:  time=0.279 calls=1
```

Index foreign key columns unless the parent is never deleted from and the child is never joined from it.

**ORDER BY with LIMIT.** An index that matches the sort order returns the first rows without reading the rest:

```sql
EXPLAIN (ANALYZE, COSTS OFF)
SELECT * FROM orders WHERE account_id = 4242 ORDER BY created_at DESC LIMIT 10;
-- no index:   Parallel Seq Scan + Sort,  Execution Time: 43.886 ms

CREATE INDEX orders_account_created_idx ON orders (account_id, created_at);
-- with index: Index Scan Backward using orders_account_created_idx,  Execution Time: 0.041 ms
```

## When an index does not help

- **Low-selectivity columns.** With an index on `status`, `WHERE status = 'shipped'` (99.5% of rows) still uses a sequential scan, correctly.
- **Small tables.** A table of a few pages is read faster whole.
- **Write-heavy tables read by key.** A log table inserted all day and read by primary key needs nothing more.
- **Overlaps.** An index on `(account_id)` is redundant next to `(account_id, created_at)` for almost every query.

## Multicolumn indexes and column order

A B-tree is most efficient with conditions on its leading columns: equality on leading columns, plus an inequality on the next one, limit the part of the index scanned. So:

1. **Equality columns first, then the range or sort column.** `(account_id, created_at)` serves `WHERE account_id = $1 AND created_at > $2` and the sort above. The reverse order would scan every account inside the date range.
2. **Lead with the column most queries share**, so one index serves several statements.
3. **Keep them short.** The docs say more than three columns rarely helps.

PostgreSQL 18 and later can use **skip scan** when the leading column has no condition: given `(x, y)` and `WHERE y = 7700`, it searches each distinct `x`. The planner chooses it only when `x` has so few distinct values that most of the index can be skipped, so column order still matters.

## Partial indexes

A partial index covers only the rows that match its `WHERE` clause, which suits queries on a small subset:

```sql
CREATE INDEX orders_pending_idx ON orders (created_at) WHERE status = 'pending';

EXPLAIN (ANALYZE, COSTS OFF)
SELECT * FROM orders WHERE status = 'pending' ORDER BY created_at LIMIT 20;
-- Index Scan using orders_pending_idx,  Execution Time: 0.098 ms
```

It is 240 kB, against 43 MB for a full index on `created_at`, because rows outside the subset get no entries. The planner uses it only when the query's `WHERE` clause provably implies the predicate, checked at plan time, so `status = $1` in a prepared statement does not match. One partial index per value of a column is, in the docs' words, "a bad idea".

## Expression indexes

A condition on `lower(email)` cannot use an index on `email`. Index the expression:

```sql
CREATE INDEX accounts_email_lower_idx ON accounts (lower(email));
ANALYZE accounts;

EXPLAIN (ANALYZE, COSTS OFF)
SELECT * FROM accounts WHERE lower(email) = 'customer4242@example.com';
-- before: Seq Scan,  37.6 ms    after: Index Scan using accounts_email_lower_idx,  0.039 ms
```

The expression is computed on every insert and non-HOT update, so this trades write cost for read speed. Run `ANALYZE` afterwards so the planner has statistics on the expression.

## Covering indexes and index-only scans

If every column a query needs is in the index, the scan can skip the table. `INCLUDE` adds payload columns that are stored but not searched on:

```sql
DROP INDEX orders_account_created_idx;
CREATE INDEX orders_account_cov_idx ON orders (account_id, created_at) INCLUDE (total);

EXPLAIN (ANALYZE, COSTS OFF)
SELECT created_at, total FROM orders WHERE account_id = 4242;
-- Index Only Scan using orders_account_cov_idx ... Heap Fetches: 0
```

An index-only scan still checks the table's **visibility map**, and for pages not marked all-visible it visits the table, counted as `Heap Fetches`. After updating the 10,000 pending orders, the query showed `Heap Fetches: 14`; after `VACUUM orders`, 0. Covering indexes pay on tables that vacuum keeps mostly all-visible. In PostgreSQL 19, ordinary table scans can also set all-visible bits, which previously only `VACUUM` and `COPY ... FREEZE` did.

Be conservative with `INCLUDE`. Included columns enlarge the index, and they count as indexed for HOT: with `total` included, updating `total` is no longer a HOT update.

## Other index types

| Type | Use it for | Note |
|---|---|---|
| B-tree | Equality, ranges, sorting, anchored `LIKE 'abc%'` | The default, and usually the right choice |
| GIN | Arrays, `jsonb` containment (`@>`), full-text search | One entry per element, so writes cost more |
| GiST / SP-GiST | Geometric data, nearest-neighbour `ORDER BY ... <->` | Frameworks for many strategies |
| BRIN | Huge tables whose values follow physical order, such as append-only timestamps | A summary per block range; tiny but lossy |
| Hash | Equality only | Stores a 32-bit hash of the value |

On `orders`, `created_at` rises with insertion order:

```sql
CREATE INDEX orders_created_brin ON orders USING brin (created_at);
-- size: 24 kB, against 43 MB for a B-tree on the same column

EXPLAIN (ANALYZE, COSTS OFF)
SELECT count(*) FROM orders WHERE created_at >= '2026-03-01' AND created_at < '2026-03-02';
-- Bitmap Index Scan on orders_created_brin ... Heap Blocks: lossy=238,  Execution Time: 3.542 ms
```

It reads whole page ranges and rechecks every row in them, which suits reports over ranges, not single-row lookups. If values stop following insertion order, it stops pruning.

## Building, rebuilding and dropping without blocking writes

A plain `CREATE INDEX` blocks writes until it finishes. `CREATE INDEX CONCURRENTLY` does not, but it scans the table twice, waits for transactions that could use the index, and cannot run in a transaction block. On a partitioned table, build it on each partition concurrently, then create the parent index.

If a concurrent build fails, it leaves an **invalid** index behind that queries ignore but writes still maintain:

```sql
CREATE UNIQUE INDEX CONCURRENTLY orders_account_uq ON orders (account_id);
-- ERROR:  could not create unique index "orders_account_uq"

SELECT indexrelid::regclass AS index_name, indrelid::regclass AS table_name
FROM   pg_index
WHERE  NOT indisvalid;

DROP INDEX CONCURRENTLY orders_account_uq;
```

`REINDEX INDEX CONCURRENTLY` rebuilds a bloated or invalid index without blocking writes. If it fails, drop the leftover `_ccnew` index and retry; a leftover `_ccold` index means the rebuild succeeded and it can be dropped. `DROP INDEX CONCURRENTLY` avoids the `ACCESS EXCLUSIVE` lock of a plain drop.

## Finding unused and duplicate indexes

`pg_stat_user_indexes` counts scans per index. `last_idx_scan` is available in PostgreSQL 16 and later:

```sql
SELECT s.relname AS table_name, s.indexrelname AS index_name,
       s.idx_scan, s.last_idx_scan,
       pg_size_pretty(pg_relation_size(s.indexrelid)) AS index_size
FROM   pg_stat_user_indexes s
JOIN   pg_index i ON i.indexrelid = s.indexrelid
WHERE  s.idx_scan = 0
AND    NOT i.indisunique          -- keep primary keys and unique constraints
ORDER  BY pg_relation_size(s.indexrelid) DESC;
```

Treat the result as candidates, not proof:

- Counters restart after a crash or immediate shutdown, when a server starts from a base backup or point-in-time recovery, and after `pg_stat_reset()`. In PostgreSQL 19, `pg_stat_all_indexes` has a `stats_reset` column that says since when.
- Each server keeps its own counters. An index unused on the primary may serve every read on a replica.
- Month-end jobs, and foreign key checks like the one above, may need an index that is rarely scanned.

This finds plain indexes whose key columns lead another index on the same table:

```sql
SELECT a.indrelid::regclass   AS table_name,
       a.indexrelid::regclass AS redundant_index,
       b.indexrelid::regclass AS covered_by
FROM   pg_index a
JOIN   pg_index b ON  b.indrelid = a.indrelid
                  AND b.indexrelid <> a.indexrelid
                  AND b.indnkeyatts >= a.indnkeyatts
                  AND (b.indkey::int2[])[0:a.indnkeyatts - 1]
                    = (a.indkey::int2[])[0:a.indnkeyatts - 1]
WHERE  NOT a.indisunique
AND    a.indpred IS NULL AND b.indpred IS NULL
AND    a.indexprs IS NULL AND b.indexprs IS NULL;
```

Check index types and operator classes before dropping one: a B-tree and a GIN index on the same column are not duplicates.

## Summary

- Every index costs WAL, write time, memory and possibly HOT updates; keep the smallest set that serves the important queries.
- Index selective predicates, `ORDER BY ... LIMIT` paths, join columns probed by nested loops, and foreign key columns.
- Put equality columns before range columns; skip scan (18+) helps only when the leading column has few values.
- Use partial, expression and covering indexes for specific hot queries, and BRIN for huge append-only tables.
- Build, rebuild and drop with `CONCURRENTLY`, check for invalid indexes, and treat `idx_scan = 0` as a lead to investigate.

Next, Part 5 covers VACUUM and autovacuum: dead rows, bloat, HOT and fillfactor, and transaction ID wraparound.

Sources: [Indexes](https://www.postgresql.org/docs/current/indexes.html) · [Introduction to indexes](https://www.postgresql.org/docs/current/indexes-intro.html) · [Index types](https://www.postgresql.org/docs/current/indexes-types.html) · [Multicolumn indexes](https://www.postgresql.org/docs/current/indexes-multicolumn.html) · [Indexes and ORDER BY](https://www.postgresql.org/docs/current/indexes-ordering.html) · [Indexes on expressions](https://www.postgresql.org/docs/current/indexes-expressional.html) · [Partial indexes](https://www.postgresql.org/docs/current/indexes-partial.html) · [Index-only scans and covering indexes](https://www.postgresql.org/docs/current/indexes-index-only-scans.html) · [Cumulative statistics system](https://www.postgresql.org/docs/current/monitoring-stats.html) · [Constraints](https://www.postgresql.org/docs/current/ddl-constraints.html) · [Heap-only tuples](https://www.postgresql.org/docs/current/storage-hot.html) · [GIN indexes](https://www.postgresql.org/docs/current/gin.html) · [BRIN indexes](https://www.postgresql.org/docs/current/brin.html) · [CREATE INDEX](https://www.postgresql.org/docs/current/sql-createindex.html) · [REINDEX](https://www.postgresql.org/docs/current/sql-reindex.html) · [DROP INDEX](https://www.postgresql.org/docs/current/sql-dropindex.html) · [Release 19](https://www.postgresql.org/docs/current/release-19.html)
