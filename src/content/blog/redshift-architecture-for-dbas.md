---
title: 'Amazon Redshift architecture for DBAs: nodes, slices, columns, and what is not PostgreSQL'
description: 'Part 1 of Amazon Redshift for DBAs. How a provisioned RA3 cluster and Redshift Serverless are built, how columnar storage, 1 MB blocks, block min/max metadata and ENCODE AUTO change the cost of a query, and the PostgreSQL habits that do not carry over: no indexes, constraints that are not enforced, and a different VACUUM.'
pubDate: 2026-12-31
tags: ['redshift', 'cloud']
---

An Oracle or PostgreSQL DBA who inherits a Redshift warehouse usually opens a SQL client, sees `psql`-style prompts, `pg_` catalog tables and familiar SQL, and assumes the rest works the way it does at home. Then the questions start. Where are the indexes? Why did a load with duplicate primary keys succeed? Why does `SELECT *` on a wide table cost so much more than `SELECT` of three columns? Why is a join between two tables fast in one schema and slow in another with the same row counts?

The answers all come from the architecture. Redshift shares its SQL dialect and some catalog names with PostgreSQL, but it is a massively parallel, columnar warehouse, and almost every tuning decision you make follows from that. This series covers the design and running of one, for a DBA who knows OLTP databases well. This part sets out the architecture and the differences. Then come distribution and sort keys ([Part 2](/blog/redshift-distribution-sort-keys/)), loading and unloading ([Part 3](/blog/redshift-loading-copy-unload/)), query tuning and workload management ([Part 4](/blog/redshift-query-tuning-explain/)), and maintenance, materialized views and backups ([Part 5](/blog/redshift-maintenance-vacuum-analyze-mvs/)). The text targets RA3 provisioned clusters and Redshift Serverless as the current documentation describes them.

## Leader node, compute nodes and slices

A provisioned cluster has one leader node and one or more compute nodes. The documentation describes the split this way:

- The **leader node** "manages communications with client programs and all communication with compute nodes." It parses SQL, builds the execution plan, compiles code for it, and sends the compiled code to the compute nodes.
- The **compute nodes** run that code and "send intermediate results back to the leader node for final aggregation."
- Each compute node is divided into **slices**. Each slice gets "a portion of the node's memory and disk space", and the slices work in parallel on their share of the data.

Two consequences matter from day one. First, a query that touches only catalog data or leader-node-only functions runs on the leader alone, and Redshift implements some SQL functions only there: a query that uses one of them returns an error if it also references user tables on the compute nodes. Second, the unit of parallelism is the slice. A table's rows are spread across slices (how, is the subject of [Part 2](/blog/redshift-distribution-sort-keys/)), every slice scans its own share, and a query is only as fast as its slowest slice.

The RA3 node types and their default slice counts, from the Management Guide:

| Node type | vCPU | RAM (GiB) | Default slices per node | Managed storage limit per node | Nodes at creation |
|---|---|---|---|---|---|
| ra3.large | 2 | 16 | 2 | 8 TB (1 TB single-node) | 1, or 2 to 16 |
| ra3.xlplus | 4 | 32 | 2 | 32 TB (4 TB single-node) | 1, or 2 to 16 |
| ra3.4xlarge | 12 | 96 | 4 | 128 TB | 2 to 32 |
| ra3.16xlarge | 48 | 384 | 16 | 128 TB | 2 to 128 |

The slice count can change after an elastic resize, though the total number of slices in the cluster stays the same. AWS also offers a newer Graviton-based RG family; the docs now recommend "RG or RA3" and describe the same managed storage model for both, so everything in this series applies to it.

On a provisioned cluster you can see the slice layout yourself. `STV_SLICES` maps slices to nodes:

```sql
-- Provisioned clusters only: STV tables are not populated on Serverless
SELECT node, count(*) AS slices
FROM   stv_slices
GROUP  BY node
ORDER  BY node;
```

You should see one row per compute node, each with the default slice count for its node type. If you plan file counts for loads ([Part 3](/blog/redshift-loading-copy-unload/)), this is the number to plan around.

## Redshift managed storage

On RA3 (and RG), table data does not live on the node. It lives in Redshift Managed Storage (RMS), a separate tier backed by Amazon S3, with "high-performance SSD-based local storage as tier-1 cache." Redshift decides which blocks to keep in the local cache based on block temperature, age and workload. Storage and compute are billed and sized separately, so you size the cluster for compute and let storage grow, up to the per-node managed storage limit in the table above.

For an OLTP DBA the closest analogy is a buffer cache in front of a much larger datafile tier, except that the cache is local SSD and you do not tune it. What you do control is how much data a query has to read in the first place, which is why the rest of this part is about columnar storage.

## Redshift Serverless: workgroups and RPUs

Redshift Serverless removes the cluster. You create a namespace (the databases, users and data) and a workgroup (the compute), and capacity is measured in Redshift Processing Units. From the Management Guide:

- One RPU "provides 16 GB of memory."
- The default **base capacity** is 128 RPUs. You can set it from 4 RPUs, then in steps of 8 from 8 to 512. In a few Regions it goes up to 1024 in steps of 32.
- **Max capacity** is the ceiling Serverless may scale to, per workgroup. Setting it below the base capacity reduces capacity immediately, which can affect running work.
- Compute is billed "in RPU hours on a per-second basis", with a 60-second minimum charge, and only while queries run. Managed storage is billed separately.
- New workgroups have an AI-driven price-performance target, set to **Balanced** by default, that lets Serverless scale capacity based on query complexity and data volume, within your Max capacity and RPU-hour limits.

There are no slices or nodes to look at on Serverless. The SYS monitoring views work on both deployment types, and `SYS_SERVERLESS_USAGE` shows what you were charged for. Each row covers a one-minute interval; `charged_seconds` holds the RPU-seconds billed (including minimum charges) and `compute_capacity` the RPUs in use:

```sql
-- Serverless only: RPU-hours charged per day
SELECT trunc(start_time)                       AS day,
       sum(charged_seconds) / 3600.0           AS rpu_hours
FROM   sys_serverless_usage
GROUP  BY 1
ORDER  BY 1;
```

Multiply `rpu_hours` by your Region's RPU-hour price to get compute cost. A day with a sudden jump is worth matching against `SYS_QUERY_HISTORY` to find the work that caused it ([Part 4](/blog/redshift-query-tuning-explain/)).

## Columnar storage and 1 MB blocks

Redshift stores each column separately, in blocks of 1 MB. The docs contrast this with the 2 KB to 32 KB blocks of a typical row store, and give the arithmetic: with 100 columns, "a query that uses five columns will only need to read about five percent of the data contained in the table."

That changes some habits:

- **`SELECT *` is expensive.** Every column you select is another set of blocks to read, decompress and move. Dashboards and extracts should name the columns they need.
- **Wide tables are fine.** A 200-column denormalized table costs nothing extra for a query that reads five of its columns. Joins to normalize it away cost more than the width does.
- **Single-row access is not what it is for.** There is no index to find one row, and the smallest unit of I/O is a 1 MB block of one column. A lookup by primary key reads at least one block per column per slice that might hold it.

### Block metadata and sort order

For each block, Redshift keeps the minimum and maximum value as metadata (other warehouses call this a zone map). When a query filters on a range, "the query processor can use the min and max values to rapidly skip over large numbers of blocks during table scans." The docs' example: five years of data sorted by date and a query for one month can skip up to 98 percent of the blocks.

This works only if the data is stored in an order that makes the min/max ranges narrow, which is what a sort key does. Unsorted data gives every block a wide min/max range and the scan reads nearly everything. In practice, the sort key plays the role an index plays in an OLTP database: it is how you avoid reading data you do not need. [Part 2](/blog/redshift-distribution-sort-keys/) covers choosing it.

## Compression encodings and ENCODE AUTO

Because each block holds values of one column and one type, Redshift can compress it with an encoding chosen for that type. Less data on disk means less I/O and more data in the local cache.

ENCODE AUTO is the default for new tables: if you do not specify an encoding on any column, Redshift manages encodings for all of them and may change them later. If you specify an encoding on even one column in `CREATE TABLE`, ENCODE AUTO is turned off for the table, and the other columns get these defaults:

| Column | Default encoding when ENCODE AUTO is off |
|---|---|
| Sort key columns | RAW (no compression) |
| BOOLEAN, REAL, DOUBLE PRECISION | RAW |
| SMALLINT, INTEGER, BIGINT, DECIMAL, DATE, TIMESTAMP, TIMESTAMPTZ | AZ64 |
| CHAR, VARCHAR | LZO |

The available encodings are RAW, AZ64, BYTEDICT, DELTA and DELTA32K, LZO, MOSTLY8/16/32, RUNLENGTH, TEXT255 and TEXT32K, and ZSTD. Unless you have measured a reason, leave encodings to ENCODE AUTO. To see what a table uses, `PG_TABLE_DEF` lists each column's encoding, distribution key flag and sort key position, but only for schemas in your `search_path`:

```sql
SET search_path TO '$user', public, sales;

SELECT "column", type, encoding, distkey, sortkey, "notnull"
FROM   pg_table_def
WHERE  schemaname = 'sales'
AND    tablename  = 'orders';
```

To put a table that has hand-set encodings back under automatic management:

```sql
ALTER TABLE sales.orders ALTER ENCODE AUTO;
```

Redshift keeps the current encodings and changes them later only if it decides another encoding would perform better.

## What is different from PostgreSQL

Redshift says it "is based on PostgreSQL", and the docs also warn: "Do not assume that the semantics of elements that Amazon Redshift and PostgreSQL have in common are identical." The differences an OLTP DBA trips over first:

| You expect (PostgreSQL / Oracle) | In Redshift |
|---|---|
| B-tree and other indexes | No indexes. Sort keys, distribution keys and block min/max metadata do that job. |
| Primary key, unique and foreign key constraints are enforced | Permitted but "informational only": not enforced, used by the planner. NOT NULL *is* enforced. Check constraints are not supported. |
| Sequences | Not supported. Use an `IDENTITY(seed, step)` column; values are unique but Redshift skips values during parallel loads, so expect gaps and no load-order guarantee. |
| Declarative partitioning, tablespaces, inheritance | Not supported for local tables. Sort keys give range pruning instead. |
| Triggers | Not supported. |
| `VACUUM` reclaims space | The default is `VACUUM FULL`, which reclaims space *and* re-sorts rows, and Redshift runs vacuum delete and sort automatically ([Part 5](/blog/redshift-maintenance-vacuum-analyze-mvs/)). |
| `ALTER TABLE ... ADD COLUMN a, ADD COLUMN b` | One `ADD COLUMN` per `ALTER TABLE` statement. |
| Trailing spaces in `VARCHAR` are significant | Ignored when string values are compared. |
| READ COMMITTED by default | Two serializable levels. SNAPSHOT isolation is the default for new provisioned clusters and Serverless workgroups; SERIALIZABLE is stricter and cancels one of two conflicting transactions with error 1023. |

Two of these deserve more than a table row.

**Constraints that lie are worse than no constraints.** The planner uses declared keys to "infer uniqueness and referential relationships", for example to remove redundant joins. It "assumes that all keys in Amazon Redshift tables are valid as loaded." The docs give the consequence: if a declared primary key is not actually unique, "a SELECT DISTINCT query might return duplicate rows." The rule is to declare primary and foreign keys when your load process guarantees them, and not to declare them when it does not. Check before you declare:

```sql
-- Does the column you want to call a primary key actually hold unique values?
SELECT order_id, count(*)
FROM   sales.orders
GROUP  BY order_id
HAVING count(*) > 1
LIMIT  20;
```

Any row returned means the key is not unique and must not be declared as one until the load is fixed.

**Isolation level.** Check what each database runs with:

```sql
SELECT db_name, isolation_level
FROM   stv_db_isolation_level;
```

Values are `Serializable` or `Snapshot Isolation`. SNAPSHOT is the default only for new clusters and workgroups, so a long-lived database can still be on SERIALIZABLE. If an ETL job hits error 1023 when two writers touch the same table, check this first.

The docs also list the `psql` tool as unsupported and the Amazon Redshift RSQL client as supported, while saying that "most existing SQL client applications will work with only minimal changes." Client compatibility is not a promise that server behaviour matches.

## A first look at a warehouse you inherit

`SVV_TABLE_INFO` is the one view to learn first. It shows only user tables and materialized views that hold at least one row, and it is visible only to superusers unless you grant SELECT on it. This query gives the shape of every table:

```sql
SELECT "schema", "table", diststyle, sortkey1, encoded,
       size        AS size_mb,
       tbl_rows,
       skew_rows,
       unsorted,
       stats_off
FROM   svv_table_info
ORDER  BY size DESC
LIMIT  30;
```

What the columns tell you:

- `diststyle`: `EVEN`, `ALL`, `KEY(column)`, or the automatic forms `AUTO(ALL)`, `AUTO(EVEN)` and `AUTO(KEY(column))`. An `AUTO(...)` value means Redshift manages the table's distribution.
- `sortkey1`: the first sort key column, or `AUTO(SORTKEY)` / `AUTO(SORTKEY(column))` when Redshift manages it. Empty means no sort key.
- `encoded`: whether any column has a compression encoding.
- `size`: size in 1 MB blocks, so it reads as megabytes.
- `tbl_rows`: total rows, *including* rows marked for deletion and not yet vacuumed. Compare it with `estimated_visible_rows` to see how many deleted rows are waiting.
- `skew_rows`: rows on the fullest slice divided by rows on the emptiest. Close to 1 is even.
- `unsorted`: percent of rows not in sort key order.
- `stats_off`: how stale statistics are, from 0 (current) to 100.

On a well-kept warehouse, the biggest tables are encoded, have a sort key, low skew, a small unsorted percentage and low `stats_off`. Each exception is a lead for Parts 2 to 5.

## Dos and don'ts

- **Do** name columns in queries and extracts. Column count drives I/O.
- **Do** declare primary and foreign keys only when the load guarantees them.
- **Do** leave distribution, sort keys and encodings on AUTO for new tables until you have a measured reason to change them ([Part 2](/blog/redshift-distribution-sort-keys/)).
- **Don't** expect index-like single-row lookups. Point lookups belong in an OLTP database; use [zero-ETL or loads](/blog/redshift-loading-copy-unload/) to bring the data across.
- **Don't** port OLTP maintenance scripts. Nightly `VACUUM` of every table, `REINDEX` jobs and per-table statistics gathering usually do more harm than good here ([Part 5](/blog/redshift-maintenance-vacuum-analyze-mvs/)).
- **Don't** rely on STL, STV and SVL views if you may move to Serverless. They hold data only for provisioned clusters; the SYS views work on both.

## Summary

- A provisioned cluster is a leader node plus compute nodes divided into slices; the slice is the unit of parallel work, and a query is as fast as its slowest slice.
- RA3 keeps data in Redshift Managed Storage with a local SSD cache; Serverless replaces nodes with RPUs (16 GB each, base capacity 128 by default) billed per second while queries run.
- Columnar storage in 1 MB blocks makes column count and block skipping, not indexes, the main levers on I/O; sort order is what makes block min/max metadata useful.
- ENCODE AUTO is the default and the right starting point; specifying one column's encoding turns it off for the table.
- Primary, unique and foreign keys are not enforced but are trusted by the planner, so declare them only when they are true.

Next, Part 2 covers how rows are spread across slices and ordered on disk: distribution styles, sort keys, skew, and automatic table optimization.

Sources: [Data warehouse system architecture](https://docs.aws.amazon.com/redshift/latest/dg/c_high_level_system_architecture.html) · [Amazon Redshift provisioned clusters](https://docs.aws.amazon.com/redshift/latest/mgmt/working-with-clusters.html) · [Compute capacity for Amazon Redshift Serverless](https://docs.aws.amazon.com/redshift/latest/mgmt/serverless-capacity.html) · [Billing for on-demand compute capacity](https://docs.aws.amazon.com/redshift/latest/mgmt/serverless-billing-on-demand.html) · [Columnar storage](https://docs.aws.amazon.com/redshift/latest/dg/c_columnar_storage_disk_mem_mgmnt.html) · [Sort keys](https://docs.aws.amazon.com/redshift/latest/dg/t_Sorting_data.html) · [Compression encodings](https://docs.aws.amazon.com/redshift/latest/dg/c_Compression_encodings.html) · [ALTER TABLE](https://docs.aws.amazon.com/redshift/latest/dg/r_ALTER_TABLE.html) · [CREATE TABLE](https://docs.aws.amazon.com/redshift/latest/dg/r_CREATE_TABLE_NEW.html) · [PG_TABLE_DEF](https://docs.aws.amazon.com/redshift/latest/dg/r_PG_TABLE_DEF.html) · [STV_SLICES](https://docs.aws.amazon.com/redshift/latest/dg/r_STV_SLICES.html) · [Unsupported PostgreSQL features](https://docs.aws.amazon.com/redshift/latest/dg/c_unsupported-postgresql-features.html) · [Features that are implemented differently](https://docs.aws.amazon.com/redshift/latest/dg/c_redshift-sql-implementated-differently.html) · [Table constraints](https://docs.aws.amazon.com/redshift/latest/dg/t_Defining_constraints.html) · [Isolation levels](https://docs.aws.amazon.com/redshift/latest/dg/c_serial_isolation.html) · [STV_DB_ISOLATION_LEVEL](https://docs.aws.amazon.com/redshift/latest/dg/r_STV_DB_ISOLATION_LEVEL.html) · [System tables and views reference](https://docs.aws.amazon.com/redshift/latest/dg/cm_chap_system-tables.html) · [SVV_TABLE_INFO](https://docs.aws.amazon.com/redshift/latest/dg/r_SVV_TABLE_INFO.html)
