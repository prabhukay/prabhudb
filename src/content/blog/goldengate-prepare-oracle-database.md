---
title: 'Prepare an Oracle database for GoldenGate: logging, users and supplemental logging'
description: 'Part 2 of Oracle GoldenGate, from migration to active-active. The database settings capture depends on, the least-privilege users for capture and apply, and the supplemental logging mistakes that only show up weeks later as apply errors.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'oracle']
---

Most GoldenGate problems that look mysterious in week three were set up on day one. A table without supplemental logging replicates its inserts happily and then fails on its first update. A `NOLOGGING` load leaves rows on the source that never reach the target. This part covers the settings that prevent those problems, on the source and on the target.

The examples assume an Oracle multitenant database with a source PDB called `pdbeast` and a target PDB called `pdbwest`, and an application schema `hr`. Replace the names with your own.

## 1. Archive log mode

Extract reads redo, and it may need redo that has already been archived, for example after it was stopped for maintenance. The source database must run in `ARCHIVELOG` mode.

```sql
SELECT log_mode FROM v$database;   -- want ARCHIVELOG
```

Switching the mode needs a restart into `MOUNT` state, so schedule it. Keep archived logs on disk long enough for Extract to recover from its longest likely stop, and make sure your backup tool's archive log deletion policy knows that GoldenGate still needs them.

## 2. Forced logging and minimal supplemental logging

Forced logging makes every change write redo, even when a session or table asks for `NOLOGGING`. Without it, a direct-path load can put rows on the source that Extract never sees. Oracle's documentation calls it strongly recommended for all GoldenGate use.

Minimal supplemental logging is required. For GoldenGate, the documented form adds the subset needed for replication:

```sql
-- in CDB$ROOT
ALTER DATABASE FORCE LOGGING;
ALTER DATABASE ADD SUPPLEMENTAL LOG DATA SUBSET DATABASE REPLICATION;
ALTER SYSTEM SWITCH LOGFILE;

SELECT supplemental_log_data_min, force_logging FROM v$database;  -- want YES, YES
```

The documentation notes that subset database replication logging is enabled at `CDB$ROOT` and inherited by the PDBs.

## 3. Turn on GoldenGate replication

```sql
ALTER SYSTEM SET enable_goldengate_replication = TRUE SCOPE = BOTH;
```

This parameter enables the database services that integrated capture and integrated apply use. On Oracle RAC, every instance must have it set to `TRUE` if GoldenGate runs on any node. Set it on the target too if you will use integrated or parallel integrated Replicat, or if the target will ever become a source, as it does in a migration with a way back.

Integrated capture and apply also use memory from the Streams pool. Size `STREAMS_POOL_SIZE` following the guidance for your release rather than leaving it to chance, especially when several Extracts share one database.

## 4. Users: one for capture, one for apply

Give GoldenGate its own users and nothing more than it needs. In Oracle AI Database 26ai, the documented approach uses two roles:

```sql
-- Source PDB: capture user, local to the PDB (for a per-PDB Extract, see step 5)
ALTER SESSION SET CONTAINER = pdbeast;
CREATE USER ggadmin IDENTIFIED BY "<strong password>"
  DEFAULT TABLESPACE gg_data QUOTA UNLIMITED ON gg_data;
GRANT CONNECT, RESOURCE TO ggadmin;
GRANT OGG_CAPTURE TO ggadmin;

-- Target PDB: apply user
ALTER SESSION SET CONTAINER = pdbwest;
CREATE USER ggadmin IDENTIFIED BY "<strong password>"
  DEFAULT TABLESPACE gg_data QUOTA UNLIMITED ON gg_data;
GRANT CONNECT, RESOURCE TO ggadmin;
GRANT OGG_APPLY TO ggadmin;
GRANT SELECT, INSERT, UPDATE, DELETE ON hr.employees TO ggadmin;  -- repeat per replicated table
-- only if DDL will be replicated:
GRANT CREATE TABLE, ALTER TABLE, DROP TABLE TO ggadmin;
```

The documentation's own example grants `CONNECT`, `RESOURCE` and `OGG_CAPTURE` with `CONTAINER = ALL`, for a user that works across containers. A local user in the PDB is enough for the per-PDB capture described below.

Two version notes from the documentation:

- On 26ai, calling `DBMS_GOLDENGATE_AUTH.GRANT_ADMIN_PRIVILEGE` grants nothing and raises a warning. The roles replace it.
- On 21c and earlier, you create the user, grant a list of system privileges and call `DBMS_GOLDENGATE_AUTH.GRANT_ADMIN_PRIVILEGE`. Follow the user and privilege page for your database release.

Create the `gg_data` tablespace in each PDB first. Keeping GoldenGate objects such as the checkpoint and heartbeat tables in their own tablespace makes their growth easy to see.

## 5. Capture per PDB, not from the root

Oracle's current guidance is to run one Extract per PDB, connected directly to that PDB, rather than one Extract at `CDB$ROOT` as a common `C##` user. A per-PDB Extract:

- connects with a normal SQL\*Net connection string to the PDB,
- uses two-part names (`hr.employees`) instead of three-part names (`pdbeast.hr.employees`),
- keeps one application's capture independent from another's.

Root-level capture still exists for downstream mining setups, but start new work per PDB.

## 6. Store the credentials once

GoldenGate processes log in through a credential alias, so passwords stay out of parameter files. In the Admin Client, after connecting to the deployment:

```text
ALTER CREDENTIALSTORE ADD USER ggadmin@pdbeast ALIAS ggeast DOMAIN OracleGoldenGate
ALTER CREDENTIALSTORE ADD USER ggadmin@pdbwest ALIAS ggwest DOMAIN OracleGoldenGate
DBLOGIN USERIDALIAS ggeast DOMAIN OracleGoldenGate
```

The Admin Client prompts for the password. The same aliases can be created in the web interface under the database connections page.

## 7. Supplemental logging for the tables

Minimal supplemental logging is not enough to apply updates and deletes on the target. Replicat needs to find each row by its key, so the key columns must be in the redo for every change, even when the update did not touch them. That is what `ADD SCHEMATRANDATA` and `ADD TRANDATA` do.

```text
DBLOGIN USERIDALIAS ggeast DOMAIN OracleGoldenGate
ADD SCHEMATRANDATA hr
INFO SCHEMATRANDATA hr
```

Schema-level logging covers current and future tables in the schema. With no options it logs the primary key unconditionally and unique and foreign keys conditionally, which is what integrated Replicat needs. It is required on the source when you replicate DDL, because new tables then appear without anyone running a command.

Options worth knowing:

| Option | Logs | Use it when |
|---|---|---|
| *(none)* | Primary key always; unique and foreign keys when changed | Default; required for integrated Replicat |
| `ALLCOLS` | Every column, always | The target uses different columns to schedule work, you need full before images for conflict detection, or you want full rows in exception tables |
| `NOSCHEDULINGCOLS` | Primary key or a valid unique index only | Nonintegrated Replicat only |

For individual tables, `ADD TRANDATA hr.employees` works the same way. Two table-level cases need care:

- **Tables without a primary key or unique index.** GoldenGate falls back to logging all usable columns as the key. Updates then match on every column, which is slow and fragile. Add a real key if you can. If you cannot, choose a set of columns that is unique in practice, log them with `ADD TRANDATA ... COLS (...)`, declare them with `KEYCOLS` in both the Extract `TABLE` and the Replicat `MAP`, and create a unique index on them on the target.
- **Keys that change.** If a table only has table-level logging and its key columns change, run `ADD TRANDATA` on it again before any new DML.

Check what is actually in place before you trust it:

```text
INFO TRANDATA hr.*
```

If Extract meets a table without the supplemental logging it needs, it can abend, depending on the operation. Finding that in a test is much better than in production.

## 8. A pre-flight checklist

Run this on the source before you add a single Extract:

```sql
SELECT log_mode, force_logging, supplemental_log_data_min FROM v$database;

SHOW PARAMETER enable_goldengate_replication

-- tables in the schema with no primary key or unique constraint
SELECT t.owner, t.table_name
FROM   dba_tables t
WHERE  t.owner = 'HR'
AND    NOT EXISTS (SELECT 1 FROM dba_constraints c
                   WHERE c.owner = t.owner AND c.table_name = t.table_name
                   AND c.constraint_type IN ('P', 'U'));

-- tables or partitions marked NOLOGGING (forced logging overrides them, but know where they are)
SELECT owner, table_name FROM dba_tables WHERE owner = 'HR' AND logging = 'NO';
```

Then check data types against the supported-types list for your release. Anything unsupported needs a decision before the migration, not during it.

## Summary

- Source in `ARCHIVELOG`, with forced logging and minimal supplemental logging enabled.
- `ENABLE_GOLDENGATE_REPLICATION` on wherever integrated capture or apply runs.
- Separate capture and apply users, with the 26ai `OGG_CAPTURE` and `OGG_APPLY` roles or the documented privileges for older releases.
- One Extract per PDB, credentials in the credential store.
- Schema-level supplemental logging, and a plan for every table without a key.

Next, Part 3 builds a first replication from `pdbeast` to `pdbwest`: Extract, trail, distribution path and Replicat, step by step.

Sources: [Transaction log settings and requirements](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-transaction-logs-settings-and-requirements-ogg-oracle.html) · [Database connection, system and parameter settings](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-connection-system-and-parameter-settings-oracle.html) · [Database users and privileges](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-user-and-privileges-oracle.html) · [ENABLE_GOLDENGATE_REPLICATION](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/ENABLE_GOLDENGATE_REPLICATION.html)
