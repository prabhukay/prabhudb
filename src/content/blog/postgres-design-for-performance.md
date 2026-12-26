---
title: 'Designing a PostgreSQL schema for performance: types, keys and partitioning'
description: 'Part 6 of PostgreSQL performance, from first look to schema design. How data types, primary keys, column order, TOAST, constraints, partitioning, generated columns, JSONB and materialized views decide how fast a schema can be, with measurements you can repeat on a test database.'
pubDate: 2026-12-26
tags: ['postgres', 'sql-tuning']
---

Most of this series is about fixing a database that already exists. This part is about decisions made before the first row is inserted. A query can be rewritten in an afternoon, but changing a key type or partitioning scheme on a large table is a migration project. Each choice below is small. Together they decide how many bytes every query reads, how well indexes fit in memory, and how much work VACUUM ([Part 5](/blog/postgres-vacuum-autovacuum/)) has to do.

## Use the type that matches the data

The right type is usually the smallest exact type for the values, and never text for something that is not text. Stored sizes of one value in each type, measured with `pg_column_size` on a real row:

```sql
CREATE TABLE type_sizes (
    i_small smallint, i_int integer, i_big bigint,
    n_num numeric(12,2), f_dbl double precision,
    ts timestamptz, d_date date, d_text text, u_uuid uuid
);
INSERT INTO type_sizes
VALUES (1, 1, 1, 1234.56, 1234.56, now(), current_date, '2026-12-26', gen_random_uuid());

SELECT pg_column_size(i_small) AS smallint, pg_column_size(i_int) AS integer,
       pg_column_size(i_big) AS bigint, pg_column_size(n_num) AS numeric,
       pg_column_size(f_dbl) AS float8, pg_column_size(ts) AS timestamptz,
       pg_column_size(d_date) AS date, pg_column_size(d_text) AS date_as_text,
       pg_column_size(u_uuid) AS uuid
FROM   type_sizes;
```

```
 smallint | integer | bigint | numeric | float8 | timestamptz | date | date_as_text | uuid
----------+---------+--------+---------+--------+-------------+------+--------------+------
        2 |       4 |      8 |       7 |      8 |           8 |    4 |           11 |   16
```

The guidelines that follow from the data type chapter:

- **Integers.** The docs call `integer` the common choice, with the best balance of range, storage and performance. Use `bigint` when the range of `integer` (about 2.1 billion) may not be enough, which for the key of any table that grows without limit is a safe assumption. Changing a key type later is a large migration.
- **numeric or floating point.** `numeric` is exact and is recommended for money and other quantities where exactness is required, but the docs warn that calculations on it are very slow compared with integer and floating-point types. `double precision` is fast and inexact: `0.1::float8 + 0.2::float8 = 0.3::float8` is false. Use `numeric` for amounts and floats for measurements.
- **text or varchar(n).** There is no performance difference between `text`, `varchar(n)` and `char(n)`, apart from the length check and the padding of `char(n)`, which the docs say is usually the slowest of the three. Use `text`, or `varchar(n)` when the limit is a real business rule.
- **timestamptz.** `timestamp with time zone` is 8 bytes, the same as `timestamp`, and is stored internally in UTC. It records a point in time unambiguously, which `timestamp` without time zone does not.

Storing numbers or dates as text costs more than space. Comparisons and sorts follow string rules, invalid values get in, and every query that needs the real value has to cast the column, which stops a plain index on it from being used ([Part 2](/blog/postgres-sql-tuning-explain/)):

```sql
SELECT v FROM (VALUES ('9'), ('10'), ('100')) AS t(v) ORDER BY v;   -- returns 10, 100, 9
```

## Keys: bigint identity or UUID

For a surrogate key, an identity column is the SQL-standard choice:

```sql
CREATE TABLE customers (
    customer_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        text NOT NULL
);
```

`GENERATED ALWAYS` rejects explicit values unless the insert says `OVERRIDING SYSTEM VALUE`. An identity column is `NOT NULL` but does not guarantee uniqueness by itself, so declare it the primary key.

UUIDs are useful when keys are generated outside the database or must not be guessable. A random (version 4) UUID has a cost, though: each new key lands at a random place in the primary key index, so inserts touch pages all over the index, and pages split and stay part-empty. One million rows inserted into otherwise identical tables:

```sql
CREATE TABLE events_big  (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, payload text);
CREATE TABLE events_uuid (id uuid DEFAULT gen_random_uuid() PRIMARY KEY, payload text);
INSERT INTO events_big  (payload) SELECT 'x' FROM generate_series(1, 1000000);
INSERT INTO events_uuid (payload) SELECT 'x' FROM generate_series(1, 1000000);

CREATE EXTENSION IF NOT EXISTS pgstattuple;
SELECT 'events_big_pkey' AS index_name, pg_size_pretty(pg_relation_size('events_big_pkey')) AS size,
       avg_leaf_density FROM pgstatindex('events_big_pkey')
UNION ALL
SELECT 'events_uuid_pkey', pg_size_pretty(pg_relation_size('events_uuid_pkey')),
       avg_leaf_density FROM pgstatindex('events_uuid_pkey');
```

```
    index_name    | size  | avg_leaf_density
------------------+-------+------------------
 events_big_pkey  | 21 MB |            90.06
 events_uuid_pkey | 38 MB |            71.95
```

The UUID index is almost twice the size, partly because the key is 16 bytes instead of 8 and partly because its pages are 72% full instead of 90%. On a test server the UUID insert also took more than twice as long. Once the index is larger than memory, random inserts also mean random reads.

PostgreSQL 18 added `uuidv7()`, which generates time-ordered UUIDs built from a millisecond Unix timestamp plus random bits, so new keys go to the end of the index, as with a sequence. If you need UUIDs on PostgreSQL 18 and later, declare the key as `id uuid DEFAULT uuidv7() PRIMARY KEY`. Note that `uuid_extract_timestamp()` reads the creation time back out of such a key.

## Normalize first, denormalize with evidence

Start normalized: each fact stored once, linked by keys. Rows stay narrow, updates stay cheap, and the planner joins a handful of well-indexed tables well. Denormalize only when a measured query needs it, and prefer mechanisms that keep the copy correct for you, such as a generated column or a materialized view. A redundant column that application code must keep in step will eventually drift.

## Column order and alignment padding

Each row has a header of about 23 bytes, and fixed-width columns are aligned to their type's boundary, so an 8-byte `bigint` after a 1-byte `boolean` starts after 7 bytes of padding. Putting wide fixed-width columns first and narrow ones after them removes most of it:

```sql
CREATE TABLE padded (a boolean, b bigint, c boolean, d bigint, e boolean, f bigint);
CREATE TABLE packed (b bigint, d bigint, f bigint, a boolean, c boolean, e boolean);
INSERT INTO padded SELECT true, g, true, g, true, g FROM generate_series(1, 1000000) g;
INSERT INTO packed SELECT g, g, g, true, true, true FROM generate_series(1, 1000000) g;
SELECT pg_size_pretty(pg_relation_size('padded')) AS padded,
       pg_size_pretty(pg_relation_size('packed')) AS packed;
```

```
 padded | packed
--------+--------
 73 MB  | 57 MB
```

This is a worst case built for the demo; on real tables the saving is usually much smaller. It is worth a thought when a large table is created, since reordering later means rebuilding it, and is otherwise optional.

## Wide rows and TOAST

When a row is wider than about 2 kB (`TOAST_TUPLE_THRESHOLD`), PostgreSQL compresses large values and, if needed, moves them out of line into the table's TOAST table. The default strategy for most variable-length types, `EXTENDED`, allows both. Queries that filter on small columns then work on a much smaller main table, and large values are fetched only when selected. An `UPDATE` that does not change a toasted value does not copy it.

The compression method is set per column with `COMPRESSION`, or by `default_toast_compression`. PostgreSQL 19 changed that default from `pglz` to `lz4`, where the server was built with lz4 support. The method is chosen when a value is written, so existing values are not recompressed.

```sql
ALTER TABLE events_big ALTER COLUMN payload SET COMPRESSION lz4;   -- needs a server built with lz4
```

Keep hot, frequently filtered tables narrow. A large value that is read rarely belongs in a column TOAST can move out of line, or in a separate table with a one-to-one key.

## Constraints help the data and the planner

The constraints chapter's tip is that in most designs the majority of columns should be `NOT NULL`. That keeps data honest, and it gives the planner facts it can use: PostgreSQL 19 turns `NOT IN (subquery)` and more `LEFT JOIN` forms into anti joins when it can prove NULLs are absent ([Part 2](/blog/postgres-sql-tuning-explain/)). `CHECK` constraints catch bad values at the door. A primary key creates a unique B-tree index automatically.

A foreign key does not create an index on the referencing column. Deleting or updating a parent row then scans the child table once per parent row:

```sql
CREATE TABLE orders_fk (
    order_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE order_lines (
    line_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id bigint  NOT NULL REFERENCES orders_fk (order_id) ON DELETE CASCADE,
    sku      text    NOT NULL,
    qty      integer NOT NULL CHECK (qty > 0)
);
INSERT INTO orders_fk (created_at) SELECT now() FROM generate_series(1, 100000);
INSERT INTO order_lines (order_id, sku, qty)
SELECT (g % 100000) + 1, 'SKU-' || (g % 500), 1 FROM generate_series(1, 1000000) g;
ANALYZE orders_fk, order_lines;

BEGIN;
EXPLAIN (ANALYZE, COSTS OFF) DELETE FROM orders_fk WHERE order_id BETWEEN 1 AND 100;
ROLLBACK;
```

```
 Trigger for constraint order_lines_order_id_fkey: time=5503.323 calls=100
 Execution Time: 5503.669 ms
```

After `CREATE INDEX order_lines_order_id_ix ON order_lines (order_id);` the same delete reports:

```
 Trigger for constraint order_lines_order_id_fkey: time=1.989 calls=100
 Execution Time: 2.132 ms
```

[Part 4](/blog/postgres-when-to-index/) covers when that index can be skipped.

## Partitioning: when it helps and when it hurts

Declarative partitioning splits one logical table into partitions by range, list or hash. The benefits the docs list: queries that touch one partition read less and keep smaller indexes in memory, bulk deletes become dropping a partition with none of the VACUUM work of a mass `DELETE`, and old partitions can move to cheaper storage. Their rule of thumb is that this pays off only when the table would otherwise be very large, roughly larger than the server's memory.

```sql
CREATE TABLE measurements (
    sensor_id integer          NOT NULL,
    taken_at  timestamptz      NOT NULL,
    reading   double precision NOT NULL,
    PRIMARY KEY (sensor_id, taken_at)
) PARTITION BY RANGE (taken_at);

CREATE TABLE measurements_2026_10 PARTITION OF measurements FOR VALUES FROM ('2026-10-01') TO ('2026-11-01');
CREATE TABLE measurements_2026_11 PARTITION OF measurements FOR VALUES FROM ('2026-11-01') TO ('2026-12-01');
CREATE TABLE measurements_2026_12 PARTITION OF measurements FOR VALUES FROM ('2026-12-01') TO ('2027-01-01');

INSERT INTO measurements
SELECT g % 100, timestamptz '2026-10-01' + g * interval '30 seconds', random()
FROM   generate_series(0, 260000) AS g;
ANALYZE measurements;

EXPLAIN (COSTS OFF)
SELECT avg(reading) FROM measurements
WHERE  taken_at >= '2026-12-01' AND taken_at < '2026-12-08';
```

```
 Aggregate
   ->  Seq Scan on measurements_2026_12 measurements
         Filter: ((taken_at >= '2026-12-01 00:00:00+00'::timestamp with time zone) AND ...)
```

That is **partition pruning**: the planner proved the other partitions could not match. A query without the partition key, such as `WHERE sensor_id = 42`, gets an `Append` over every partition instead. Retention becomes a metadata operation:

```sql
ALTER TABLE measurements DETACH PARTITION measurements_2026_10;   -- or DETACH ... CONCURRENTLY
DROP TABLE measurements_2026_10;
```

The costs are real. A primary key or unique constraint must include every partition key column; `PRIMARY KEY (id)` alone fails with "unique constraint on partitioned table must include all partitioning columns". The planner handles up to a few thousand partitions fairly well when queries prune to a few, but planning time and memory grow with the partitions left after pruning, and each session loads metadata for every partition it touches. Partition by the column most queries filter on and retention removes by, usually a date, and never assume more partitions are better.

## Generated columns

A generated column computes its value from other columns of the same row, so a derived value cannot drift from its inputs. Since PostgreSQL 18, generated columns are virtual by default (computed when read); `STORED` computes on write and takes space like a normal column, and is the only form before 18:

```sql
CREATE TABLE invoices (
    invoice_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    net        numeric(12,2) NOT NULL CHECK (net >= 0),
    tax_rate   numeric(5,4)  NOT NULL CHECK (tax_rate BETWEEN 0 AND 1),
    gross      numeric(12,2) GENERATED ALWAYS AS (round(net * (1 + tax_rate), 2)) STORED
);
```

The expression may use only immutable functions and only the current row.

## JSONB or columns

Use `jsonb` rather than `json` for stored documents: the docs say it is significantly faster to process and supports indexing. But a key inside a document is not a column. The planner has no statistics for it unless you add an expression index or expression statistics ([Part 3](/blog/postgres-planner-statistics/)), and an update rewrites and locks the whole row. With 99% of 200,000 documents closed:

```sql
CREATE TABLE docs (
    id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    status text  NOT NULL,
    body   jsonb NOT NULL
);
INSERT INTO docs (status, body)
SELECT s, jsonb_build_object('status', s, 'customer_id', g % 5000)
FROM  (SELECT g, CASE WHEN g % 100 = 0 THEN 'open' ELSE 'closed' END AS s
       FROM generate_series(1, 200000) AS g) AS x;
ANALYZE docs;
SET max_parallel_workers_per_gather = 0;   -- simpler plans for the demo

EXPLAIN SELECT count(*) FROM docs WHERE body->>'status' = 'closed';   -- rows=1000
EXPLAIN SELECT count(*) FROM docs WHERE status = 'closed';            -- rows close to 198000
```

The JSON predicate gets a default estimate, wrong by a factor of about 200; the column gets the right one. Keep attributes you filter, join or sort on as columns, and use `jsonb` for the parts that really vary.

## Materialized views

A materialized view stores the result of a query, which is the schema-level answer to a dashboard that aggregates the same large table all day. `REFRESH MATERIALIZED VIEW` rebuilds it and blocks readers while it runs. `CONCURRENTLY` keeps it readable, but only if the view has a unique index on plain columns covering all rows:

```sql
CREATE MATERIALIZED VIEW sales_by_sku AS
SELECT sku, sum(qty) AS units, count(*) AS lines
FROM   order_lines
GROUP  BY sku;

CREATE UNIQUE INDEX sales_by_sku_uix ON sales_by_sku (sku);
REFRESH MATERIALIZED VIEW CONCURRENTLY sales_by_sku;
```

Without the index the refresh fails with "cannot refresh materialized view concurrently". The docs note that a plain refresh is usually faster when many rows change, and `CONCURRENTLY` may be faster when few do.

## Summary

- Choose the smallest exact type: `integer` or `bigint`, `numeric` for money, `text`, `timestamptz`. Never store numbers or dates as text.
- Use `bigint` identity keys, or `uuidv7()` on PostgreSQL 18 and later if you need UUIDs. Random UUIDs make the primary key index larger and inserts slower.
- Normalize first; denormalize with generated columns or materialized views, on evidence.
- Keep hot tables narrow and let TOAST hold large values. Column order is a small, optional saving.
- Declare `NOT NULL`, `CHECK` and foreign keys, and index foreign keys whose parents see deletes or key updates.
- Partition very large tables by the column queries filter on and retention removes by. Too many partitions or queries without the key make it slower.
- Promote JSON keys you filter on to columns; the planner cannot estimate inside a document.

Next, Part 7 covers the server settings that matter: memory, checkpoints and connections.

Sources: [Numeric types](https://www.postgresql.org/docs/current/datatype-numeric.html) · [Character types](https://www.postgresql.org/docs/current/datatype-character.html) · [Date/time types](https://www.postgresql.org/docs/current/datatype-datetime.html) · [Identity columns](https://www.postgresql.org/docs/current/ddl-identity-columns.html) · [UUID functions](https://www.postgresql.org/docs/current/functions-uuid.html) · [Database page layout](https://www.postgresql.org/docs/current/storage-page-layout.html) · [TOAST](https://www.postgresql.org/docs/current/storage-toast.html) · [Client connection defaults](https://www.postgresql.org/docs/current/runtime-config-client.html) · [Constraints](https://www.postgresql.org/docs/current/ddl-constraints.html) · [Table partitioning](https://www.postgresql.org/docs/current/ddl-partitioning.html) · [Generated columns](https://www.postgresql.org/docs/current/ddl-generated-columns.html) · [JSON types](https://www.postgresql.org/docs/current/datatype-json.html) · [REFRESH MATERIALIZED VIEW](https://www.postgresql.org/docs/current/sql-refreshmaterializedview.html) · [Release 19](https://www.postgresql.org/docs/current/release-19.html) · [Release 18](https://www.postgresql.org/docs/current/release-18.html)