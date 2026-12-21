---
title: 'Oracle to PostgreSQL with GoldenGate: a live migration with a way back'
description: 'Part 5 of Database migrations with Oracle GoldenGate. Move a running Oracle database to PostgreSQL, on your own servers or a managed service: converting the schema and types, preparing PostgreSQL as a GoldenGate target, an initial load as of one SCN, the limits of the PostgreSQL Replicat, and the logical decoding settings you need to replicate back.'
pubDate: 2026-12-21
tags: ['goldengate', 'replication', 'cloud', 'oracle', 'postgres']
---

The last part of the series follows the same path as [Part 4](/blog/goldengate-migrate-oracle-to-mysql/), with **PostgreSQL** as the target. It is a common way out of Oracle, and GoldenGate supports a long list of PostgreSQL targets: OCI GoldenGate's supported list includes PostgreSQL 13 to 17, Amazon RDS and Aurora PostgreSQL, Azure Database for PostgreSQL, Google Cloud SQL and AlloyDB, OCI Database with PostgreSQL, and EDB Postgres Advanced Server.

The structure is the same as Part 4, so this part spends its time on what is specific to PostgreSQL: the types, the names, the connection, and what the PostgreSQL Replicat does and does not do.

> **What was tested.** I wrote this from Oracle's GoldenGate 26ai documentation, posts by Oracle's GoldenGate A-Team and a published test of automatic schema evolution, linked throughout and listed at the end. I did not run it against a real Oracle or PostgreSQL database, so treat the commands as a starting point for a rehearsal, not a verified runbook. Where I am interpreting rather than quoting the documentation, the text says so, and the data type table is my recommendation, not a published mapping. These are independent notes, not official Oracle material.

## Use cases

| Situation | Example |
|---|---|
| Leaving Oracle for PostgreSQL | An application moves to cut license costs or to standardize on open source. |
| Moving into a managed PostgreSQL service | The target is RDS, Aurora, Azure, Cloud SQL, AlloyDB or OCI Database with PostgreSQL. |
| A long coexistence | Some services read PostgreSQL while Oracle still takes the writes, until the last one moves. |
| A migration you can undo | Reverse replication keeps Oracle current after the switch, in case the application misbehaves on PostgreSQL. |

## How it works

```text
Oracle ──redo──▶ Extract ──trail op──▶ distribution path ──▶ Replicat (GoldenGate for PostgreSQL) ──▶ PostgreSQL
                (GoldenGate for Oracle, "ora")               (GoldenGate for PostgreSQL deployment "pgd")
```

The Oracle Extract is unchanged. A Replicat in a GoldenGate for PostgreSQL deployment applies the trail through GoldenGate's own ODBC driver for PostgreSQL.

## The lab in this guide

| Item | Name used here |
|---|---|
| Source | Oracle AI Database 26ai, PDB `pdbshop`, schema `shop` |
| GoldenGate for Oracle | 26ai deployment `ora` |
| GoldenGate for PostgreSQL | 26ai deployment `pgd` |
| Target | PostgreSQL 16, database `shopdb`, schema `shop` |
| Processes | Extract `exsp`, initial load Extract `ilsp`, paths `dpsp` and `dpil`, Replicats `rpsp` and `rlsp` |

## Step 1: convert the schema

PostgreSQL tables must exist before data arrives. The usual routes:

- **A conversion tool** such as the open-source Ora2Pg, which converts tables, types, constraints and much of the PL/SQL to PL/pgSQL. Review what it produces.
- **GoldenGate 26ai automatic schema evolution (`DDL AUTOSCHEMA`)**, generally available since release 23.26.4 (October 2026): the Replicat creates missing tables from the definitions in the trail. Oracle's own examples include PostgreSQL. A test of the preview by dbi services, Oracle 19c to PostgreSQL 16, found that the default mapping turned a `NUMBER` primary key into `character varying(50)`, and that a wildcard `MAP` with `OPTYPE RECREATE` failed on name case, so they recommend one explicit `MAP` per table. Use `AUTOSCHEMAOPTIONS TYPEMAP` to set the types you want, and read what it created before loading data.

Decide the types yourself either way:

| Oracle | PostgreSQL I would choose | Watch for |
|---|---|---|
| `NUMBER(p)` with p ≤ 4 / ≤ 9 / ≤ 18 | `smallint` / `integer` / `bigint` | Use `numeric(p)` above 18. |
| `NUMBER(p,s)` | `numeric(p,s)` | Nothing, if precision is kept. |
| `NUMBER` with no precision | `numeric`, or `bigint` if the data is all integers | `numeric` keys are slower than `bigint`; check the data. |
| `BINARY_FLOAT`, `BINARY_DOUBLE` | `real`, `double precision` | About 16 significant digits through GoldenGate. |
| `DATE` | `timestamp(0)` | PostgreSQL `date` has no time of day. |
| `TIMESTAMP(n)` | `timestamp(6)` | PostgreSQL stops at microseconds, so `TIMESTAMP(9)` loses nanoseconds. |
| `TIMESTAMP WITH TIME ZONE` | `timestamptz` | PostgreSQL keeps the instant, not the original offset. |
| `VARCHAR2(n)`, `NVARCHAR2(n)` | `varchar(n)` | PostgreSQL counts characters, so byte-sized Oracle columns get roomier. |
| `CLOB` | `text` | Treated as a LOB by GoldenGate (see the caveats). |
| `BLOB`, `RAW` | `bytea` | The same. |
| `JSON` | `jsonb` | Also a LOB for GoldenGate. |
| `BOOLEAN` (23ai and later) | `boolean` | |

Also plan for:

- **Names.** Oracle names arrive in upper case. Oracle's page says unquoted PostgreSQL names are lower case, and quoted ones are case-sensitive and must be written exactly in GoldenGate commands, such as `TABLE appschema."MixedCaseTable"`. Create the tables with lower-case unquoted names and write the `MAP` targets in lower case.
- **Identity columns.** Oracle's page supports `GENERATED BY DEFAULT AS IDENTITY` on target tables but not `GENERATED ALWAYS AS IDENTITY`, which must be removed or changed to `BY DEFAULT`.
- **Sequences** are supported, and you move each one past the highest replicated value at cutover.
- **Keys.** Every table needs a primary key or unique index. Oracle's page limits `char`, `varchar`, `text` and `bytea` key columns to 8,191 bytes each.

## Step 2: prepare PostgreSQL

**The apply user.** Oracle's privileges page gives the Replicat grants. It does not show `CREATE USER`, so that line is mine:

```sql
CREATE USER ggapply WITH PASSWORD '<strong password>';
GRANT CONNECT ON DATABASE shopdb TO ggapply;
GRANT USAGE ON SCHEMA shop TO ggapply;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA shop TO ggapply;

-- GoldenGate's own schema, for the checkpoint and heartbeat tables
GRANT CREATE ON DATABASE shopdb TO ggapply;
CREATE SCHEMA ggadmin AUTHORIZATION ggapply;
```

The page says a Replicat needs neither `SUPERUSER` nor `REPLICATION`. Set `GGSCHEMA ggadmin` in the `pgd` deployment's `GLOBALS` file. Tables created after the `GRANT ... ON ALL TABLES` do not inherit it, so run it again after the schema is complete, or set default privileges.

**Network.** Set `listen_addresses` and a `pg_hba.conf` entry (`hostssl`) that allow the `pgd` host. Oracle's connection page says PgBouncer and Pgpool are not supported, so point GoldenGate at PostgreSQL directly, not at a pooler. Delivery is not supported to a read replica or standby.

**The connection.** Add a database connection in `pgd`, either directly (host, port, database) or through a DSN. Oracle's `odbc.ini` example uses GoldenGate's bundled driver:

```ini
[ODBC]
IANAAppCodePage=4
InstallDir=/datadirect

[PG_tgt]
Driver=./datadirect/lib/ggpsql25.so
Description=Oracle GoldenGate PostgreSQL Wire Protocol
Database=shopdb
HostName=pghost
PortNumber=5432
EncryptionMethod=1
ValidateServerCertificate=1
TrustStore=/u01/ogg_pg/certs/root.crt
```

Point the deployment's `ODBCINI` environment variable at this file and restart it. `EncryptionMethod=1` requires SSL and fails if the server does not offer it. Managed services such as Azure Database for PostgreSQL require SSL by default. Keep the user and password out of the DSN and in a credential alias, here `ggpg`, as Oracle's page recommends.

**The checkpoint table:**

```text
DBLOGIN SOURCEDB PG_tgt USERIDALIAS ggpg
ADD CHECKPOINTTABLE ggadmin.ckpt
```

## Step 3: capture on Oracle

Exactly as in Part 4: prepare Oracle as in [GoldenGate series Part 2](/blog/goldengate-prepare-oracle-database/), then on `ora`:

```text
DBLOGIN USERIDALIAS ggora DOMAIN OracleGoldenGate
ADD SCHEMATRANDATA shop
REGISTER EXTRACT exsp DATABASE
ADD EXTRACT exsp, INTEGRATED TRANLOG, BEGIN NOW
ADD EXTTRAIL op, EXTRACT exsp
```

```text
EXTRACT exsp
USERIDALIAS ggora DOMAIN OracleGoldenGate
EXTTRAIL op
GETTRUNCATES
TABLE shop.*;
```

Oracle's PostgreSQL page says truncates are replicated on PostgreSQL 11 and later, with `GETTRUNCATES` in both Extract and Replicat. Start `exsp` and a distribution path `dpsp` to `pgd` for trail `op`.

## Step 4: the initial load as of one SCN

The method is the one in [Part 4, Step 4](/blog/goldengate-migrate-oracle-to-mysql/#step-4-a-precise-initial-load-as-of-one-scn): check undo, wait for transactions older than the Extract's registration, pick the SCN, read every table with an initial load Extract `AS OF SCN`, apply it with a separate Replicat, then start the ongoing Replicat after the SCN.

```text
EXTRACT ilsp
USERIDALIAS ggora DOMAIN OracleGoldenGate
EXTFILE il, MEGABYTES 2000, PURGE
TABLE pdbshop.shop.*, SQLPREDICATE "AS OF SCN 20554310";
```

On `pgd`, after a second path `dpil` brings trail `il`:

```text
ADD REPLICAT rlsp, PARALLEL, EXTTRAIL il, CHECKPOINTTABLE ggadmin.ckpt
```

```text
REPLICAT rlsp
TARGETDB PG_tgt USERIDALIAS ggpg
SPLIT_TRANS_RECS 10000
REPORTCOUNT EVERY 60 SECONDS, RATE
MAP pdbshop.shop.orders,      TARGET shop.orders;
MAP pdbshop.shop.order_lines, TARGET shop.order_lines;
```

When `rlsp`'s counts match the `ilsp` report, stop and delete it, and start the ongoing Replicat:

```text
ADD REPLICAT rpsp, PARALLEL, EXTTRAIL op, CHECKPOINTTABLE ggadmin.ckpt
```

```text
REPLICAT rpsp
TARGETDB PG_tgt USERIDALIAS ggpg
GETTRUNCATES
MAP pdbshop.shop.orders,      TARGET shop.orders;
MAP pdbshop.shop.order_lines, TARGET shop.order_lines;
```

```text
START REPLICAT rpsp, AFTERCSN 20554310
```

- **Lower-case targets.** The explicit, unquoted lower-case names match tables created without quotes. A wildcard target such as `TARGET shop.*` takes the source's upper-case names; whether those then match lower-case tables is the case question dbi services ran into, so test it before relying on wildcards.
- **`AFTERCSN` versus `ATCSN`.** As in Part 4, the copy includes the SCN itself, so `AFTERCSN` applies only later commits. Oracle's example uses `ATCSN`; test the boundary, and leave `HANDLECOLLISIONS` out.
- **Disable target foreign keys and triggers** during the load, and enable them once the ongoing Replicat has caught up.

## Step 5: validate, switch, keep a way back

- **Lag:** heartbeat tables ([GoldenGate series Part 7](/blog/goldengate-lag-heartbeat-monitoring/)) in the `ggadmin` schema.
- **Content:** counts, then values for important tables, normalized the same way on both sides before hashing (trailing spaces in `CHAR`, number formats, time zones).
- **Errors:** an empty Replicat report and discard file.

The cutover follows [GoldenGate series Part 5](/blog/goldengate-zero-downtime-migration/). On PostgreSQL, move each sequence past the highest replicated value before the application connects, for example:

```sql
SELECT setval('shop.orders_order_id_seq', (SELECT max(order_id) FROM shop.orders));
```

**The way back** is PostgreSQL to Oracle: an Extract on `pgd`, a Replicat on `ora`. Capture from PostgreSQL uses logical decoding, so set it up before the cutover:

- **Logical decoding on.** `wal_level=logical` on your own server. On managed services Oracle's page names the switch: `rds.logical_replication=1` on RDS and Aurora, logical decoding set to `LOGICAL` on Azure, `cloudsql.logical_decoding=on` on Cloud SQL and `alloydb.logical_decoding=on` on AlloyDB. Most need a restart, so do it ahead of the window.
- **A capture user** with `REPLICATION`, plus `SUPERUSER` while you run `ADD TRANDATA` (Oracle's page says it can be revoked afterwards; on Azure only the admin user can run it).
- **`ADD TRANDATA shop.orders ALLCOLS`** sets the table's replica identity to `FULL`, which Oracle's page says GoldenGate needs for uncompressed records and conflict handling. Without `ALLCOLS`, tables with a primary key get `DEFAULT`.
- **Watch the replication slot.** Logical decoding keeps WAL for the slot until Extract reads it, so a stopped reverse Extract makes WAL pile up on PostgreSQL. Monitor disk and remove the Extract once the fallback window closes.

## Caveats

**What does not cross**

- **No DDL.** Oracle's page says GoldenGate for PostgreSQL replicates DML only. Freeze DDL, apply changes to both sides by hand with replication paused, or test automatic schema evolution.
- **Code.** PL/SQL, views, triggers and the application's SQL are converted separately.
- **Unsupported PostgreSQL types** for GoldenGate include domain, composite, range and geometric types, user-defined types and extensions not listed as supported. Avoid them in the converted schema, or keep them out of replicated columns.
- **No views or materialized views as targets.**

**Data**

- **Fractional seconds stop at microseconds.**
- **Old and odd dates.** Oracle's page does not support PostgreSQL timestamps older than 1883-11-18 12:00:00, dates with BC or AD tags, years with more than four digits, or `infinity`. Oracle dates outside that range need a decision before the copy.
- **`NaN` is not supported as input for `decimal`.**
- **LOB-like columns.** `text`, `json`, `xml`, `bytea` and long `char`/`varchar` are treated as LOBs: their before images are never logged with `GETUPDATEBEFORES`, and with `NOCOMPRESSUPDATES` they appear in the after image only if they changed. That matters for conflict detection in a two-way setup, not for a one-way migration.
- **Empty strings** arrive as `NULL`, because Oracle stored them that way.

**Operations**

- **No connection poolers** between GoldenGate and PostgreSQL.
- **Case.** Every `MAP`, `TABLE` and command has to name tables the way PostgreSQL stores them.
- **Undo** on Oracle for the flashback query of the initial load.
- **Two builds, two licenses**: GoldenGate for Oracle and GoldenGate for PostgreSQL.

## When another tool fits better

- **An outage of hours is acceptable.** Ora2Pg can also copy the data, with no replication.
- **You are moving into a managed PostgreSQL service and want its native tooling.** Cloud providers have their own migration services; compare them on the points that matter here: initial load consistency, a way back, and support for your types.
- **The application needs months of coexistence with schema changes.** Plan around the lack of DDL replication, or test automatic schema evolution on your own tables first.

## Series summary

| Part | Move | The one thing that differs most |
|---|---|---|
| [1](/blog/goldengate-migrate-onprem-to-cloud/) | On premises to Autonomous AI Database | The network and Autonomous's rules for Replicat. |
| [2](/blog/goldengate-migrate-cloud-to-cloud/) | Amazon RDS for Oracle to OCI | A managed source and where Extract runs. |
| [3](/blog/goldengate-migrate-sqlserver-to-oracle/) | SQL Server to Oracle | CDC capture, the purge task and a snapshot LSN. |
| [4](/blog/goldengate-migrate-oracle-to-mysql/) | Oracle to MySQL | Types, no `BATCHSQL`, and binary logs for the way back. |
| 5 | Oracle to PostgreSQL | Names, types, and logical decoding for the way back. |

Every one of them rests on the same rule from [GoldenGate series Part 4](/blog/goldengate-initial-load-instantiation/): capture starts before the copy, and every change is in the copy or in the trail, never both and never neither.

Sources: [PostgreSQL: supported data types, objects and operations](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-postgresql-understanding-whats-supported.html) · [PostgreSQL: users and privileges](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-user-and-privileges-postgresql.html) · [PostgreSQL: database connection](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-connection-system-and-parameter-settings-postgresql.html) · [PostgreSQL: database configuration](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-configuration.html) · [PostgreSQL: table-level supplemental logging](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-enabling-table-level-supplemental-logging-postgresql.html) · [Add a Replicat for PostgreSQL (OCI GoldenGate)](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/replicate/add-a-replicat-for-postgresql.html) · [OCI GoldenGate: what's supported](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/whats-supported.html) · [Precise instantiation using initial load Extract](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/instantiate-add-initial-load-extract-using-admin-client.html) · [Automatic schema evolution in GoldenGate 26ai](https://blogs.oracle.com/dataintegration/introducing-automatic-schema-evolution-in-oracle-goldengate-26ai-synchronizing-schema-changes-across-heterogeneous-endpoints) · [Automatic schema evolution test, Oracle to PostgreSQL (dbi services)](https://www.dbi-services.com/blog/goldengate-26ai-automatic-schema-evolution-creating-missing-tables-during-an-initial-load/)
