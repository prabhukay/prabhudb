---
title: 'CockroachDB multi-region: regions, survival goals and table localities'
description: 'Part 4 of CockroachDB for DBAs: distributed SQL in practice. How to turn a database into a multi-region database, what the zone and region survival goals cost in replicas and write latency, and how REGIONAL BY TABLE, REGIONAL BY ROW and GLOBAL tables place data. With a way to choose a locality per table and the SQL to check where data really lives.'
pubDate: 2026-12-31
tags: ['cockroachdb', 'cloud', 'replication']
---

Spreading one database over several regions is a project on most platforms. With Oracle you build Data Guard standbys or GoldenGate active-active replication and then decide which site takes writes for which data; with PostgreSQL you run streaming replicas or logical replication and accept that only one site writes. Either way, the topology lives outside the database and the application has to know about it.

CockroachDB makes it part of the schema. You tell a database which regions it lives in and what failure it must survive, and you tell each table how its data relates to regions. The database places replicas and leaseholders to match. The two decisions have real costs in write latency, and choosing them per table is the job of this part. It builds on ranges and leaseholders from [Part 1](/blog/cockroachdb-architecture-ranges-raft/) and follower reads from [Part 3](/blog/cockroachdb-transactions-retries/).

## Before you start: regions come from node localities

A cluster knows its regions only from how the nodes were started. Each node needs a `--locality` flag with at least a region, and usually a zone:

```bash
cockroach start --locality=region=us-east1,zone=us-east1-b  # plus your other start flags
```

Then list what the cluster sees:

```sql
SHOW REGIONS FROM CLUSTER;
```

Region names in the SQL that follows must match these exactly. If a region is missing here, fix the node start flags first; no SQL setting can invent a region.

The docs also say plainly that most users should use these multi-region statements rather than hand-written zone configurations ([Part 1](/blog/cockroachdb-architecture-ranges-raft/) showed `CONFIGURE ZONE`). A database that already has a manual zone config blocks some of these statements until you run `ALTER DATABASE ... CONFIGURE ZONE DISCARD`.

## Making a database multi-region

The first region you add becomes the **primary region**. Then add the others:

```sql
ALTER DATABASE shop PRIMARY REGION "us-east1";
ALTER DATABASE shop ADD REGION "us-west1";
ALTER DATABASE shop ADD REGION "europe-west1";

SHOW REGIONS FROM DATABASE shop;
```

Or create it multi-region from the start:

```sql
CREATE DATABASE shop PRIMARY REGION "us-east1" REGIONS "us-west1", "europe-west1";
```

Once a database has a primary region, every existing table in it becomes `REGIONAL BY TABLE IN PRIMARY REGION`: its leaseholders and voting replicas sit in the primary region. That is a safe starting point, and it means nothing gets faster for users outside the primary region until you choose localities for the tables that matter.

To change the primary region later, use `ALTER DATABASE shop SET PRIMARY REGION "us-west1";` The new primary must already be one of the database's regions. Dropping regions has rules: you cannot drop the primary region unless it is the last one left, and you cannot drop the secondary region until you unset it.

## Survival goals: what failure must the database survive?

A survival goal is set per database. There are two:

| | `SURVIVE ZONE FAILURE` (default) | `SURVIVE REGION FAILURE` |
|---|---|---|
| Survives | Loss of one availability zone | Loss of a whole region |
| Regions needed | One or more | At least three |
| Replicas | Voting replicas in the home region | Replication factor rises from 3 to 5 on a three-region cluster, spread 2+2+1 |
| Write latency | Writes commit inside the home region | "increased by at least as much as the round-trip time to the nearest region" |
| Read latency | Unchanged | Unchanged |

```sql
ALTER DATABASE shop SURVIVE REGION FAILURE;
-- and back
ALTER DATABASE shop SURVIVE ZONE FAILURE;
```

With fewer than three regions the first statement fails with "at least 3 regions are required for surviving a region failure". With exactly three regions and region survival, you cannot drop a region.

The trade-off is the heart of multi-region design. Zone survival keeps writes fast, because a quorum can be reached inside one region, but if the home region of some data goes down, that data is unavailable until the region returns. Region survival keeps everything available through a region outage, and every write pays at least one cross-region round trip to reach quorum. Pick by asking the business what a regional cloud outage may cost, not by default.

Two related options:

- **Secondary region.** `ALTER DATABASE shop SET SECONDARY REGION "us-west1";` names the region to fail over to if the primary region fails. It must already be a non-primary region of the database. The docs advise against a secondary region on databases with `REGIONAL BY ROW` tables, as that combination is not supported.
- **`PLACEMENT RESTRICTED`.** By default, regional tables also get non-voting replicas in the other regions, which is what makes stale reads fast everywhere. `ALTER DATABASE shop PLACEMENT RESTRICTED;` removes those, keeping a regional table's replicas in its home region (useful for data domiciling). It works only with the zone survival goal, it costs you fast stale reads from other regions, and it must first be enabled with the `enable_multiregion_placement_policy` session variable or the `sql.defaults.multiregion_placement_policy.enabled` cluster setting. `GLOBAL` tables are not affected.

## Table localities

Each table in a multi-region database has a **locality** that says where its leaseholders and voting replicas live, and therefore which region gets fast reads and writes.

### REGIONAL BY TABLE

The whole table has one home region, the primary region unless you say otherwise:

```sql
ALTER TABLE warehouse_jobs SET LOCALITY REGIONAL BY TABLE IN "europe-west1";
ALTER TABLE orders_archive SET LOCALITY REGIONAL BY TABLE IN PRIMARY REGION;
```

Reads and writes from the home region are fast. From other regions, consistent reads and all writes go to the home region and pay the round trip, while stale reads (`AS OF SYSTEM TIME`, follower reads) can be served locally. Use it for tables used mainly from one region.

### REGIONAL BY ROW

Each row has its own home region, stored in a hidden column named `crdb_region`. A new row's region defaults to the region of the gateway node that inserted it, so users in Europe who sign up through a European endpoint get European rows.

```sql
ALTER TABLE users SET LOCALITY REGIONAL BY ROW;

-- Re-home existing rows explicitly
UPDATE users SET crdb_region = 'europe-west1' WHERE country IN ('DE', 'FR', 'IE');
UPDATE users SET crdb_region = 'us-west1'     WHERE country = 'US' AND state IN ('CA', 'OR', 'WA');
```

Under the covers, the table and every index on it are partitioned on `crdb_region`, so each region's rows have their own ranges with leaseholders in that region. A query that knows the region of a row, or a unique-key lookup, gets low latency from that row's home region. For lookups by a unique key without the region, the optimizer uses **locality optimized search**: it searches the gateway's own region first and goes to remote regions only if the row is not found there, so a user reading their own row from their home region usually pays no cross-region hop.

Practical details:

- **Uniqueness has a cost.** To enforce a `UNIQUE` constraint on a column such as `email`, an insert has to check the other regions too. The docs show `UNIQUE (crdb_region, desk_id)` as the way to scope a constraint to a region when that is enough.
- **Rows don't move by themselves.** Auto-rehoming, which moves a row's home to the region of the gateway that updates it, is off by default (session variable `enable_auto_rehoming`).
- **Changing locality is a schema change.** While an `ALTER TABLE ... SET LOCALITY` that enables or disables `REGIONAL BY ROW` is running, `ADD REGION` and `DROP REGION` on that database fail.
- **Hash-sharded indexes** cannot use `crdb_region` as a key column ([Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/)).

Use it for tables whose rows belong to a place: users, accounts, carts, orders, sessions.

### GLOBAL

A `GLOBAL` table is optimised for fast, consistent reads from every region:

```sql
CREATE TABLE postal_codes (
    id   INT PRIMARY KEY,
    code STRING
) LOCALITY GLOBAL;

ALTER TABLE product_catalog SET LOCALITY GLOBAL;
```

Reads from any region are served by a local replica and are consistent, not stale; the docs describe them as never leaving the region. The price is paid on writes: they are replicated to every region and include a "commit-wait" step, so they are slower than writes to a regional table. The docs tie global write latency to the cluster's maximum clock offset (`--max-offset`) and recommend 250ms for new clusters. Use it for read-mostly reference data that every region needs: product catalogue, currencies, feature flags, postal codes. A table referenced by foreign keys from regional tables in several regions is often a good fit.

## Latency at a glance

| Locality | Read from home region | Read from another region | Write from home region | Write from another region | Stale read elsewhere |
|---|---|---|---|---|---|
| `REGIONAL BY TABLE` | Fast | Cross-region round trip | Fast | Cross-region round trip | Fast (non-voting replicas) |
| `REGIONAL BY ROW` | Fast for that row | Cross-region for rows homed elsewhere | Fast for that row | Cross-region for rows homed elsewhere | Fast |
| `GLOBAL` | Fast, consistent | Fast, consistent | Slow (all regions, commit-wait) | Slow | Fast |

Region survival adds at least one cross-region round trip to the write columns for every locality.

## Choosing a locality for each table

Ask three questions per table:

1. **Does each row belong to a place?** If users or devices in a region read and write their own rows, use `REGIONAL BY ROW`.
2. **Is the table used mostly from one region?** Back-office tables, batch staging tables and region-specific operations fit `REGIONAL BY TABLE IN` that region.
3. **Is it read everywhere and written rarely?** Reference data belongs in `GLOBAL`.

| Table | Access pattern | Locality |
|---|---|---|
| `users`, `accounts`, `carts` | Each user from their own region | `REGIONAL BY ROW` |
| `product_catalog`, `currencies` | Read everywhere, updated by a nightly job | `GLOBAL` |
| `eu_invoices` | Written and read by a European back office | `REGIONAL BY TABLE IN "europe-west1"` |
| `audit_log` | Written everywhere, read rarely | `REGIONAL BY ROW`, so each region writes locally |
| `orders_archive` | Reporting from one region | `REGIONAL BY TABLE IN PRIMARY REGION`, read with follower reads |

Two patterns to avoid. Don't make a frequently updated table `GLOBAL` to "make reads fast": every write pays the global cost, and on a busy table that becomes the bottleneck. And don't leave a table that every region writes as `REGIONAL BY TABLE` in the primary region just because that was the default; every remote write then crosses regions.

Reads that can be a few seconds stale don't need a locality change at all. Follower reads ([Part 3](/blog/cockroachdb-transactions-retries/)) let a report in Europe read a table homed in the US from a local replica:

```sql
SELECT count(*) FROM orders_archive AS OF SYSTEM TIME follower_read_timestamp();
```

## Checking where data really lives

After changing localities, check placement rather than trusting it. `SHOW CREATE TABLE` shows the declared locality:

```sql
SHOW CREATE TABLE users;   -- ends with LOCALITY REGIONAL BY ROW
```

`SHOW RANGES ... WITH DETAILS` shows where the leaseholders and replicas of each range ended up:

```sql
SELECT range_id, lease_holder_locality, replica_localities
FROM   [SHOW RANGES FROM TABLE users WITH DETAILS]
LIMIT  20;
```

For a `REGIONAL BY ROW` table, each region's partition should have its leaseholder in that region. For a single row, `SHOW RANGE FROM TABLE ... FOR ROW` ([Part 1](/blog/cockroachdb-architecture-ranges-raft/)) names the leaseholder's locality. After `ADD REGION` or a locality change, placement takes a while to converge as replicas move; check again rather than reading the first result as final.

When a query is slower from one region than another, `EXPLAIN ANALYZE` from that region shows a `regions` line listing every region the query touched ([Part 5](/blog/cockroachdb-performance-troubleshooting/)). A lookup that should be local but lists a remote region usually means the table's locality is wrong for that access pattern, or the query does not let the optimizer know which region a row is in.

## What a region outage looks like

Under the default zone survival goal, losing a whole region means the ranges whose voting replicas are all in that region lose their quorum. Rows homed in the failed region (its `REGIONAL BY ROW` partitions and its `REGIONAL BY TABLE` tables) become unavailable for consistent reads and writes until the region returns, while data homed in the surviving regions carries on. Under `SURVIVE REGION FAILURE`, five replicas spread across three regions keep a quorum through the loss of any one region, and leases move to surviving regions.

Test this before you need it: stop the nodes of one region in a staging cluster and watch which application paths fail, how long leases take to move, and what clients see. That test is the only reliable way to learn whether the survival goal you chose matches what the business expects.

## Summary

- Regions come from node `--locality` flags; make a database multi-region with `PRIMARY REGION` and `ADD REGION`, and avoid hand-made zone configs.
- `SURVIVE ZONE FAILURE` (default) keeps writes inside the home region; `SURVIVE REGION FAILURE` needs three regions, five replicas and a cross-region round trip on every write.
- `REGIONAL BY TABLE` homes a whole table in one region; `REGIONAL BY ROW` homes each row by `crdb_region`; `GLOBAL` gives consistent local reads everywhere and slow writes.
- Choose per table by asking where rows belong, where they are used, and how often they change; use follower reads where staleness is acceptable.
- Check placement with `SHOW RANGES ... WITH DETAILS` and the `regions` line in `EXPLAIN ANALYZE`, and test a region outage in staging.

Next, Part 5 brings it together into a top-down method for troubleshooting CockroachDB performance.

Sources: [Multi-region overview](https://www.cockroachlabs.com/docs/stable/multiregion-overview) · [Survival goals](https://www.cockroachlabs.com/docs/stable/multiregion-survival-goals) · [Table localities](https://www.cockroachlabs.com/docs/stable/table-localities) · [Regional tables](https://www.cockroachlabs.com/docs/stable/regional-tables) · [Global tables](https://www.cockroachlabs.com/docs/stable/global-tables) · [ALTER DATABASE](https://www.cockroachlabs.com/docs/stable/alter-database) · [ALTER TABLE](https://www.cockroachlabs.com/docs/stable/alter-table) · [CREATE TABLE](https://www.cockroachlabs.com/docs/stable/create-table) · [Replication controls](https://www.cockroachlabs.com/docs/stable/configure-replication-zones) · [Follower reads](https://www.cockroachlabs.com/docs/stable/follower-reads) · [Session variables](https://www.cockroachlabs.com/docs/stable/session-variables)
