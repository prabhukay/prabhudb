---
title: 'How CockroachDB stores your data: ranges, Raft and leaseholders'
description: 'Part 1 of CockroachDB for DBAs: distributed SQL in practice. The five layers, how tables become ranges, how Raft and the leaseholder decide where reads and writes go, and what a node failure really does. With the SQL to see where a row lives, how to change the replication factor, and the PostgreSQL differences that catch DBAs out.'
pubDate: 2026-12-31
tags: ['cockroachdb', 'cloud', 'replication']
---

A PostgreSQL or Oracle DBA carries a simple picture of where data lives: one primary instance owns the datafiles, and standbys replay its redo or WAL somewhere else. CockroachDB breaks that picture. Every node accepts SQL, every table is cut into small pieces that live on different nodes, and each piece has its own replication group and its own "primary". The client still connects to a PostgreSQL-compatible endpoint and runs ordinary SQL, so nothing forces you to learn the new picture until something goes wrong: one node runs hot, a query is slow only from one application server, or a node dies and you need to know what the cluster will do next.

This series is for DBAs who already know PostgreSQL or Oracle well. It runs in five parts: this one covers the architecture, then primary keys and hotspots ([Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/)), transactions and retries ([Part 3](/blog/cockroachdb-transactions-retries/)), multi-region ([Part 4](/blog/cockroachdb-multi-region/)) and performance troubleshooting ([Part 5](/blog/cockroachdb-performance-troubleshooting/)). The SQL follows the current stable documentation (v26.4 at the time of writing).

## Five layers, one sorted map

The docs describe CockroachDB as five layers stacked on each other. Knowing which layer owns a problem tells you where to look.

| Layer | What it does | Where you meet it as a DBA |
|---|---|---|
| SQL | Parses and plans SQL and turns it into key-value (KV) operations | `EXPLAIN`, the optimizer, statement statistics |
| Transaction | Makes changes to many KV entries atomic and isolated | Retry errors, contention, `SELECT FOR UPDATE` ([Part 3](/blog/cockroachdb-transactions-retries/)) |
| Distribution | Presents all the replicated ranges as one keyspace and routes requests | Range splits, gateway and leaseholder nodes |
| Replication | Copies each range to several nodes with the Raft consensus protocol | Replication factor, node failures, under-replication |
| Storage | Reads and writes KV data on disk with Pebble, an LSM-tree engine | Disk I/O, compactions, write stalls |

The key idea is in the second sentence of the architecture overview: CockroachDB stores all user data (tables and indexes) and almost all system data in one sorted map of key-value pairs. A table's primary index is a contiguous span of keys in that map, ordered by primary key. Each secondary index is another span, ordered by its own columns. There is no heap table and no separate index segment, as in Oracle or PostgreSQL: the primary index *is* the table.

Every value is versioned. The storage layer uses multi-version concurrency control with hybrid logical clock timestamps, and old versions are kept until they are older than the garbage collection window (the `gc.ttlseconds` zone setting). That window is what makes `AS OF SYSTEM TIME` reads possible, which [Part 3](/blog/cockroachdb-transactions-retries/) uses for read-only queries.

## Ranges: the unit of everything

The sorted keyspace is cut into contiguous chunks called **ranges**. A range is the unit of replication, rebalancing and load distribution. When a range grows past the zone's `range_max_bytes` it splits in two; small neighbouring ranges are merged. The defaults:

| Zone variable | Default | Meaning |
|---|---|---|
| `range_max_bytes` | 536870912 (512 MiB) | A range larger than this is split |
| `range_min_bytes` | 134217728 (128 MiB) | Below this, a range is a candidate to merge with its neighbour |
| `num_replicas` | 3 (5 for system ranges and for databases that survive region failure) | Copies of each range |

Ranges also split on load. The cluster setting `kv.range_split.by_load.enabled` is `true` by default, and a range becomes a candidate for a load-based split when it passes `kv.range_split.load_qps_threshold` (default 2500 queries per second) or `kv.range_split.load_cpu_threshold` (default 500ms of CPU per second). Load-based splitting is why a busy table spreads over many nodes even when it is small. It is also why it cannot help with one specific pattern, a key that always increases, which [Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/) covers in detail.

If you think in Oracle terms, a range is closer to a partition than to a block, but nobody declares it, it is far smaller than a typical partition, and the database moves it between nodes on its own.

## Replicas, Raft and the leaseholder

Each range is stored as several **replicas**, three by default, on different nodes. The replicas of one range form a Raft group. Raft elects a **leader**, and a write is committed only when a quorum, a majority of the replicas, has accepted it. With three replicas that is two; with five it is three.

One replica holds the **range lease** and is called the **leaseholder**. In the docs' words, it "receives and coordinates all read and write requests for the range". In the current version leases are *leader leases*: the Raft leader is always the leaseholder, except briefly during a lease transfer. (Older versions used epoch-based leases tied to node liveness; the replication layer page says those are now disabled by default.)

What that means for a request:

1. The client connects to any node. That node is the **gateway** for the session.
2. The SQL layer on the gateway plans the statement and produces KV requests.
3. The distribution layer looks up which range holds each key (through a two-level index of range locations, cached on every node) and sends the request to that range's leaseholder.
4. **A write**: the leaseholder proposes it through Raft and it commits once a majority of replicas has it.
5. **A consistent read**: the leaseholder serves it. It is usually the only replica that can serve a consistent read, so reads do not go to the "nearest" replica unless you ask for a stale read ([follower reads](/blog/cockroachdb-transactions-retries/), Part 3).

Two consequences matter in practice. First, the gateway is often not the node that does the KV work: a lookup from a session on node 1 can be served by a leaseholder on node 4, so the latency of a single-row read includes a network hop. Second, load follows leaseholders, not data. A node can hold a third of the data and serve most of the reads if it holds most of the leases for a busy table. The cluster rebalances leases on its own ("follow the workload"), using request counts per locality, leases per node and latency between localities.

## Where your row lives: SHOW RANGES and SHOW RANGE FOR ROW

A small schema to work with:

```sql
CREATE DATABASE IF NOT EXISTS shop;
USE shop;

CREATE TABLE orders (
    order_id    UUID          NOT NULL DEFAULT gen_random_uuid() PRIMARY KEY,
    customer_id INT8          NOT NULL,
    status      STRING        NOT NULL,
    created_at  TIMESTAMPTZ   NOT NULL DEFAULT now(),
    total       DECIMAL(10,2) NOT NULL
);

CREATE INDEX orders_customer_idx ON orders (customer_id, created_at);
```

List the ranges of the table, then of one index:

```sql
SHOW RANGES FROM TABLE orders;
SHOW RANGES FROM INDEX orders@orders_customer_idx;
```

By default the output has `start_key`, `end_key`, `range_id`, `replicas`, `replica_localities`, `voting_replicas`, `non_voting_replicas`, `learner_replicas` and `split_enforced_until`. The `replicas` column holds store IDs, and `replica_localities` shows where each of them lives (region and zone, if the nodes were started with `--locality`). On a new, empty table you will see one range; as it grows, more.

Add `WITH DETAILS` to get the size and the leaseholder:

```sql
SELECT range_id, lease_holder, lease_holder_locality, replicas, range_size_mb
FROM   [SHOW RANGES FROM TABLE orders WITH DETAILS]
ORDER  BY range_size_mb DESC
LIMIT  10;
```

`WITH DETAILS` adds `range_size`, `range_size_mb`, `lease_holder`, `lease_holder_locality` and `span_stats`. The docs warn that it has a "large computational overhead" because it fetches data from across the cluster, so run it on one table, not in a monitoring loop over a whole database. `WITH TABLES` and `WITH INDEXES` add the table or index each range belongs to, which helps when you start from a range ID (for example, one from a log line or the Top Ranges page) and need to know what it holds:

```sql
SELECT range_id, table_name, start_key, end_key
FROM   [SHOW RANGES FROM DATABASE shop WITH TABLES]
WHERE  range_id = 87;  -- the range ID you are chasing
```

You need the `admin` role or the `ZONECONFIG` privilege for `SHOW RANGES`.

To find the range that holds one row, give the primary key values to `SHOW RANGE ... FOR ROW`:

```sql
SHOW RANGE FROM TABLE orders FOR ROW ('3f0c6a9e-7b1d-4c55-9a0e-2d9a1f6b8c11');

-- For an index, give the indexed column values in index order
SHOW RANGE FROM INDEX orders@orders_customer_idx FOR ROW (42, '2026-12-01 10:00:00+00');
```

It returns `start_key`, `end_key`, `range_id`, `lease_holder`, `lease_holder_locality`, `replicas` and `replica_localities`, and needs only `SELECT` on the table. The docs mark it as a preview feature, so treat the output format as something that may change.

This is the CockroachDB version of "which datafile and block is this row in". It answers questions like "why is this one customer's lookup slow from Frankfurt" (the leaseholder for that row is in another region) or "which node is doing the work for this hot row".

## The replication factor: zone configurations

How many replicas a range gets, and where they go, is set by **replication zones**. A zone config can be set on the default range, a database, a table, an index or a partition, and the most specific one wins. To see what is in force:

```sql
SHOW ZONE CONFIGURATION FROM RANGE default;
SHOW ZONE CONFIGURATION FROM TABLE orders;
```

To keep five copies of a critical table, or of a whole database:

```sql
ALTER TABLE orders CONFIGURE ZONE USING num_replicas = 5;
ALTER DATABASE shop CONFIGURE ZONE USING num_replicas = 5;
```

The cluster then adds replicas in the background; run `SHOW RANGES FROM TABLE orders` again and the `replicas` arrays grow to five entries as it catches up. Some practical points:

- **Quorum arithmetic decides what you gain.** Five replicas tolerate two simultaneous failures (three of five remain). Four replicas still tolerate only one, because a quorum of four is three, and you pay for the extra copy.
- **Each node holds at most one replica of a range.** A replication factor of five needs at least five nodes, and replicas of a range are never placed on the same node or store.
- **More replicas means more write traffic,** and on a multi-region cluster it can mean slower writes, because a quorum may have to include a distant node.
- **For multi-region clusters, don't hand-craft zone configs.** The docs say that most users should use the multi-region SQL statements instead, because manual zone configs are error-prone. [Part 4](/blog/cockroachdb-multi-region/) covers those. A database with a manual zone config also blocks some multi-region statements until you run `ALTER DATABASE ... CONFIGURE ZONE DISCARD`.

## What a node failure does

Suppose a three-node cluster with replication factor three loses one node. Every range has a replica on the dead node, and some of those replicas were leaseholders.

| Time | What happens | What clients see |
|---|---|---|
| Immediately | Ranges still have two of three replicas, a quorum, so they stay writable | Requests to ranges whose leaseholder was on the dead node stall briefly |
| Within a few seconds | Store liveness detects the failure, Raft elects a new leader among the survivors, and the new leader takes the lease | Those requests continue on the new leaseholder. Lease acquisition is lazy: it happens when a request needs the range |
| After `server.time_until_store_dead` (default `5m0s`) | The store is considered dead and the cluster starts up-replicating: it copies a snapshot of each affected range to a surviving node and brings it up to date from the Raft log | Nothing, except extra I/O and network traffic during the copy |
| If a second node fails before that | Ranges that had replicas on both failed nodes lose their quorum and become unavailable | Errors or hangs for the data in those ranges only |

Sessions connected to the dead node lose their connection, so applications need a load balancer in front of the cluster and code that reconnects. A transaction that was committing when its gateway died may end with an ambiguous result (SQLSTATE `40003`, covered in [Part 3](/blog/cockroachdb-transactions-retries/)).

Two operational rules follow from the table. First, after a failure the cluster is exposed to a second failure until up-replication finishes, so watch replication progress in the DB Console and do not take another node down for maintenance until it is done. Second, the five-minute wait is deliberate: a node that restarts quickly (a rolling upgrade, a reboot) comes back with its replicas and catches up from the Raft log, which is far cheaper than copying whole ranges. For planned work, drain the node first with `cockroach node drain`, so it hands over its leases and stops taking new SQL connections before it goes down.

## PostgreSQL wire compatibility, and what differs

CockroachDB speaks version 3.0 of the PostgreSQL wire protocol, so `psql`, psycopg, JDBC and most PostgreSQL drivers connect without changes. The SQL dialect is PostgreSQL-flavoured. Compatibility at the protocol level is not the same as identical behaviour, though, and the differences below are the ones that affect DBAs and ported applications:

| Area | PostgreSQL | CockroachDB |
|---|---|---|
| Default isolation | `READ COMMITTED` | `SERIALIZABLE`; `READ COMMITTED` is available ([Part 3](/blog/cockroachdb-transactions-retries/)) |
| `INT` | 4 bytes | 8 bytes by default (`default_int_size`) |
| `SERIAL` | A sequence | By default `INT8 DEFAULT unique_rowid()`, not a sequence ([Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/)) |
| Integer division `7 / 2` | Integer result | A `DECIMAL` result; use `//` for floor division |
| `CREATE INDEX CONCURRENTLY` | Avoids blocking writes | Accepted as a no-op; every index build is online |
| DDL in a transaction | Fully transactional | Not fully atomic; with `autocommit_before_ddl` on (the default), DDL inside an explicit transaction first commits that transaction |
| Advisory locks | Session and transaction scope | Transaction-scoped only |
| Range types | Supported | Not supported |
| `pg_dump` | Full dumps | Schema-only dumps in plain format; use `BACKUP` and `RESTORE` for data |
| Internal catalogs | `pg_catalog`, `pg_stat_*` | `pg_catalog` plus `information_schema.crdb_*` views and the `crdb_internal` schema; most `crdb_internal` objects need `allow_unsafe_internals` (off by default) |

The isolation and `SERIAL` rows cause the most trouble in practice. An application written for PostgreSQL's `READ COMMITTED` will see serialization errors it never saw before, and a `SERIAL` key that was harmless on one server becomes a hotspot on a cluster. Read the compatibility page and the SQL feature support page for any feature your application depends on before a migration, not after.

## Summary

- CockroachDB stores tables and indexes in one sorted key-value map, cut into ranges (split above 512 MiB by default, and also on load).
- Each range has replicas (three by default) in a Raft group; writes commit on a majority, and the leaseholder, which is also the Raft leader, serves consistent reads.
- `SHOW RANGES ... WITH DETAILS` and `SHOW RANGE ... FOR ROW` show where data lives and which node serves it; use `DETAILS` sparingly.
- Set the replication factor with `CONFIGURE ZONE USING num_replicas`, but use multi-region SQL instead of hand-made zone configs across regions.
- A node failure moves leases within seconds and up-replicates after `server.time_until_store_dead` (5 minutes); a second failure before that can make ranges unavailable.

Next, Part 2 shows why sequential primary keys create hotspots on a cluster and how UUIDs, multi-column keys and hash-sharded indexes avoid them.

Sources: [Architecture overview](https://www.cockroachlabs.com/docs/stable/architecture/overview) · [Distribution layer](https://www.cockroachlabs.com/docs/stable/architecture/distribution-layer) · [Replication layer](https://www.cockroachlabs.com/docs/stable/architecture/replication-layer) · [Storage layer](https://www.cockroachlabs.com/docs/stable/architecture/storage-layer) · [Replication controls](https://www.cockroachlabs.com/docs/stable/configure-replication-zones) · [SHOW RANGES](https://www.cockroachlabs.com/docs/stable/show-ranges) · [SHOW RANGE ... FOR ROW](https://www.cockroachlabs.com/docs/stable/show-range-for-row) · [Cluster settings](https://www.cockroachlabs.com/docs/stable/cluster-settings) · [PostgreSQL compatibility](https://www.cockroachlabs.com/docs/stable/postgresql-compatibility) · [Online schema changes](https://www.cockroachlabs.com/docs/stable/online-schema-changes)
