---
title: 'SQL Server to Oracle with GoldenGate: CDC capture, a precise initial load and a live cutover'
description: 'Part 3 of Database migrations with Oracle GoldenGate. Move a running Microsoft SQL Server database to Oracle: converting the schema, preparing SQL Server for GoldenGate CDC capture, the purge task that protects it, a gap-free initial load from a snapshot LSN, data type traps such as empty strings, and every documented limit in one place.'
pubDate: 2026-12-21
tags: ['goldengate', 'replication', 'cloud', 'oracle', 'sqlserver']
---

Parts [1](/blog/goldengate-migrate-onprem-to-cloud/) and [2](/blog/goldengate-migrate-cloud-to-cloud/) moved Oracle to Oracle. This part changes the engine: a **Microsoft SQL Server** database moves to **Oracle Database** while the application keeps running on SQL Server, until a short cutover.

GoldenGate moves the rows and keeps them current. It does not convert the schema, the T-SQL code or the application's SQL, so a SQL Server to Oracle migration is two projects: the conversion, which you do once with other tools, and the data movement, which this guide covers.

> **What was tested.** I wrote this from Oracle's GoldenGate 26ai documentation and posts by Oracle's GoldenGate A-Team, linked throughout and listed at the end. I did not run it against a real SQL Server or Oracle database, so treat the commands as a starting point for a rehearsal, not a verified runbook. Where I am interpreting rather than quoting the documentation, the text says so, and the data type table is my expectation, not a published mapping. These are independent notes, not official Oracle or Microsoft material.

## Use cases

| Situation | Why GoldenGate fits |
|---|---|
| Consolidating SQL Server applications onto Oracle | Each database moves with an outage of minutes, not a weekend. |
| A long parallel run | Oracle stays current for weeks while reports, tests and the converted application are checked against real data. |
| Feeding Oracle before the move is decided | The same replication can feed an Oracle reporting copy now and become the migration later. |
| Leaving a managed SQL Server service | Amazon RDS for SQL Server, Azure SQL Managed Instance and Google Cloud SQL for SQL Server can all be captured remotely. |

## How it works

```text
SQL Server ── transaction log ──▶ SQL Server CDC capture job ──▶ cdc.OracleGG_*_CT staging tables
                                                                        │
                                       GoldenGate for SQL Server: Extract (CDC Extract)
                                                                        │ trail ms
                                                                        ▼
                                       distribution path ──▶ GoldenGate for Oracle: Replicat ──▶ Oracle Database
```

GoldenGate for SQL Server does not read the transaction log itself. It relies on SQL Server's own **Change Data Capture (CDC)**: SQL Server's capture job copies changes from the log into staging tables, and GoldenGate's Extract reads those tables and writes the trail. Everything about preparing SQL Server follows from that.

GoldenGate for SQL Server is its own build, so this uses two deployments: one for SQL Server, which runs on Linux or Windows and connects remotely, and one for Oracle near the target.

## The lab in this guide

| Item | Name used here |
|---|---|
| Source | SQL Server 2022 Enterprise, database `sales`, schema `dbo` |
| GoldenGate for SQL Server | 26ai deployment `mss` on Linux |
| GoldenGate for Oracle | 26ai deployment `ora` near the target |
| Target | Oracle AI Database 26ai, PDB `pdbsales`, schema `sales` |
| Processes | CDC Extract `exms`, initial load Extract `ilms`, paths `dpms` and `dpil`, Replicats `rpms` and `rlms` |

## Step 1: check what is supported

Oracle's page for SQL Server versions says:

- **Capture** needs Enterprise Edition, or some Standard Edition versions listed in the certification matrix. **Delivery** works on Enterprise and Standard.
- **Cloud services:** Azure SQL Managed Instance, Amazon RDS for SQL Server and Google Cloud SQL for SQL Server support remote capture and delivery. **Azure SQL Database supports delivery only**, so it cannot be the source of this migration with GoldenGate.

Then read the What's Supported page for your tables. The items that most often matter:

- **No DDL and no `TRUNCATE`.** GoldenGate for SQL Server does not capture or deliver DDL, and `TRUNCATE` is not captured.
- **Computed columns are not in CDC**, persisted or not, so no data for them reaches the trail.
- **`sql_variant` is not supported for capture.**
- **CLR types** (`hierarchyid`, `geometry`, `geography`) are supported only SQL Server to SQL Server, so they cannot go to Oracle as they are.
- **Temporal tables, partition switches and asynchronous-commit Always On databases** are not supported for capture.
- **A table with a `TIMESTAMP` (rowversion) column must have a key**: a primary key, a unique constraint or `KEYCOLS`.

Every table should have a primary key or unique index. Give the ones that do not a key, or a `KEYCOLS` clause, before you build anything.

## Step 2: convert the schema

Create the Oracle schema before any data moves. Two routes:

- **Oracle SQL Developer's migration tools** list SQL Server as a supported source. They capture the SQL Server model, convert it to Oracle data types and names, and generate the DDL. Review what they produce, and convert stored procedures, functions and triggers as a separate piece of work.
- **GoldenGate 26ai automatic schema evolution (`DDL AUTOSCHEMA`)**, generally available since release 23.26.4 in October 2026, lets a Replicat create missing target tables from the table definitions in the trail. Oracle's examples use MySQL and PostgreSQL sources. Check its supported operations page for a SQL Server source and review the types it picks, because the defaults may not be the ones you want.

Whichever you use, decide these by hand, because they are where SQL Server and Oracle differ most:

| SQL Server | Oracle target I would choose | Watch for |
|---|---|---|
| `int`, `bigint`, `smallint`, `tinyint` | `NUMBER(10)`, `NUMBER(19)`, `NUMBER(5)`, `NUMBER(3)` | Range checks the application relied on. |
| `bit` | `NUMBER(1)` with a check constraint, or `BOOLEAN` on 26ai | What the application reads back. |
| `decimal(p,s)`, `money` | `NUMBER(p,s)`, `NUMBER(19,4)` | Nothing, if precision is kept. |
| `datetime`, `datetime2(n)` | `TIMESTAMP(3)`, `TIMESTAMP(n)` | `datetime` is rounded to about 3 ms in SQL Server already. |
| `datetimeoffset` | `TIMESTAMP WITH TIME ZONE` | Test that the offset survives the trip. |
| `uniqueidentifier` | `RAW(16)` or `VARCHAR2(36)` | Byte order differs from the text form; pick one and test lookups. |
| `varchar(n)`, `nvarchar(n)` | `VARCHAR2(n CHAR)`, `NVARCHAR2(n)` or `VARCHAR2` in AL32UTF8 | Byte versus character length. |
| `varchar(max)`, `nvarchar(max)`, `text` | `CLOB` | Before images are logged as NULL (see the caveats). |
| `varbinary(max)`, `image` | `BLOB` | The same. |
| `identity` columns | `NUMBER` with `GENERATED BY DEFAULT AS IDENTITY`, or a sequence | `GENERATED ALWAYS` rejects the values Replicat inserts. |

**Empty strings.** SQL Server stores `''` as an empty string; Oracle treats a zero-length `VARCHAR2` as `NULL`. A SQL Server row with `''` in a column that is `NOT NULL` on Oracle will fail to apply with `ORA-01400`. Find such columns before the copy (`WHERE col = ''`) and decide: relax the constraint, or map `''` to a placeholder with `COLMAP`.

**Names.** Unquoted Oracle names are upper case. Replicat matches columns by name, so if the conversion renamed columns, add a `COLMAP` for them.

## Step 3: prepare SQL Server

**SQL Server Agent** must run at all times and start with SQL Server, because the CDC capture job (`cdc.<db>_capture`) runs under it.

**A schema for GoldenGate's objects.** Put `GGSCHEMA ggschema` in the `mss` deployment's `GLOBALS` file, and create the schema. Oracle's page says not to use `dbo` or `cdc`:

```sql
USE sales;
CREATE SCHEMA ggschema;
```

**The Extract user.** A login mapped to `msdb` and `sales`, with the roles from Oracle's privileges page for SQL Server and Azure SQL Managed Instance:

```sql
USE msdb;
ALTER ROLE SQLAgentReaderRole ADD MEMBER gguser;
USE sales;
ALTER ROLE db_owner ADD MEMBER gguser;
```

Enabling CDC on the database needs `sysadmin` once. Either grant it to `gguser` until `ADD TRANDATA` has run and then revoke it, or have a DBA run `EXEC sys.sp_cdc_enable_db;` in `sales` first. On **RDS for SQL Server**, a DBA runs `EXEC msdb.dbo.rds_cdc_enable_db 'sales'` instead, and the user needs `SQLAgentOperatorRole`; on **Cloud SQL**, `EXEC msdb.dbo.gcloudsql_cdc_enable_db 'sales';`.

**The connection.** Add a database connection in the `mss` deployment, either DSN-less (host, port and database) or through a DSN with Microsoft's ODBC driver. Oracle's Linux example for 23.6 and later:

```ini
[mssql_source]
Driver = Microsoft ODBC Driver for SQL Server
Server = sqlhost,1433
Database = sales
TrustServerCertificate=yes
```

`TrustServerCertificate=yes` skips certificate validation. It is fine in a lab; in production give the driver the CA certificate instead. Store the login as a credential alias, here `ggmss`, not in the DSN.

**Table-level logging.** In the Admin Client:

```text
DBLOGIN USERIDALIAS ggmss
ADD TRANDATA dbo.*
```

For each table this enables CDC with a staging table named `cdc.OracleGG_<objectid>_CT`, and creates GoldenGate's tracking table and fetch procedures in `ggschema`. The `FILEGROUP` option puts the staging tables in a filegroup of your choice.

**The Purge Change Data task, before Extract starts.** SQL Server's own CDC cleanup job does not know what Extract has read and can delete staging rows Extract still needs. If that happens, you resynchronize. Create one Purge Change Data task for the database in the `mss` Administration Service (Tasks, Purge Change Data) with the credential alias. Oracle's operations page recommends the newer default **Keep Rule** of one hour and the default frequency of every 10 minutes. Extract's default, `TRANLOGOPTIONS MANAGECDCCLEANUP`, expects this task.

Oracle's two pages read differently on SQL Server's own cleanup job: one says creating the task deletes it, the other says purging needs it enabled. Check which applies to your build in the rehearsal, by confirming that staging rows older than the Keep Rule actually disappear.

**Two tuning steps** from the same page: keep Auto Create and Auto Update Statistics on (the staging and tracking tables need them), and change the CDC capture job's polling interval from 5 seconds to 1:

```sql
EXEC sys.sp_cdc_change_job @job_type = N'capture', @pollinginterval = 1;
EXEC sys.sp_cdc_stop_job @job_type = N'capture';
EXEC sys.sp_cdc_start_job @job_type = N'capture';
```

Oracle also recommends less than 1 ms of network latency between a remote GoldenGate host and SQL Server, so keep `mss` in the same data center or availability zone.

## Step 4: prepare Oracle

As in [GoldenGate series Part 2](/blog/goldengate-prepare-oracle-database/): an apply user with `OGG_APPLY` on 26ai, a credential alias on `ora` (here `ggora`), and a checkpoint table:

```text
DBLOGIN USERIDALIAS ggora DOMAIN OracleGoldenGate
ADD CHECKPOINTTABLE ggadmin.ckpt
```

Disable foreign keys and triggers on the target tables for the initial load, so the order rows arrive in does not matter and nothing fires twice.

## Step 5: a gap-free initial load from a snapshot LSN

GoldenGate 23.8 and later have a **precise instantiation** method for SQL Server. The initial load Extract reads every table inside one snapshot and reports the log sequence number (LSN) of that snapshot; the CDC Extract then starts at exactly that LSN. Every change is in the snapshot or in the CDC trail, never both and never neither, which is the rule from [GoldenGate series Part 4](/blog/goldengate-initial-load-instantiation/).

1. **Allow snapshot isolation** for the load:

   ```sql
   SELECT snapshot_isolation_state_desc FROM sys.databases WHERE name = 'sales';
   ALTER DATABASE sales SET ALLOW_SNAPSHOT_ISOLATION ON;
   ```

2. **Add and start the initial load Extract** on `mss`:

   ```text
   ADD EXTRACT ilms, SOURCEISTABLE
   ```

   ```text
   EXTRACT ilms
   USERIDALIAS ggmss
   INITIALLOADOPTIONS USESNAPSHOT
   EXTFILE il, MEGABYTES 2000, PURGE
   TABLE dbo.*;
   ```

   ```text
   START EXTRACT ilms
   ```

3. **Read the LSN** from its report (`VIEW REPORT ilms`). Oracle's example of the message:

   ```text
   OGG-05381 A consistent point is established in database 'sales' at LSN 0x00000488:00002a98:0002.
   OGG-05379 Create or position a Change Data Capture Extract to LSN 0x00000488:00002a98:0002.
   ```

4. **Turn snapshot isolation off again** if it was off before.

5. **Add the CDC Extract at that LSN**:

   ```text
   ADD EXTRACT exms, TRANLOG LSN 0x00000488:00002a98:0002
   ADD EXTTRAIL ms, EXTRACT exms
   ```

   ```text
   EXTRACT exms
   USERIDALIAS ggmss
   EXTTRAIL ms
   TABLE dbo.*;
   ```

6. **Create two distribution paths** from `mss` to `ora`: `dpil` for trail `il`, `dpms` for trail `ms`.

7. **Apply the initial load** with a parallel Replicat on `ora`:

   ```text
   ADD REPLICAT rlms, PARALLEL, EXTTRAIL il, CHECKPOINTTABLE ggadmin.ckpt
   ```

   ```text
   REPLICAT rlms
   USERIDALIAS ggora DOMAIN OracleGoldenGate
   BATCHSQL
   SPLIT_TRANS_RECS 10000
   MAP dbo.*, TARGET pdbsales.sales.*;
   ```

   The initial load trail has no transaction boundaries, so the Replicat treats it as one synthetic transaction; `SPLIT_TRANS_RECS` commits it in pieces. The A-Team notes this Replicat does not stop by itself: it is finished when its checkpoint reaches the end of the last trail file, or when its counts match the `ilms` report. Then stop and delete it.

8. **Start the CDC Extract and the ongoing Replicat:**

   ```text
   ADD REPLICAT rpms, PARALLEL, EXTTRAIL ms, CHECKPOINTTABLE ggadmin.ckpt
   START EXTRACT exms
   START REPLICAT rpms
   ```

   `rpms` uses the same parameters as `rlms`, apart from its name. It needs no `AFTERCSN`, because the CDC Extract already began at the snapshot's LSN.

Oracle's page shows `START EXTRACT exms` together with the CDC Replicat, after the load. The CDC staging tables hold the changes in the meantime, as long as the purge task's Keep Rule is longer than the load takes. That is my reading, not a documented rule, so for a load that runs for hours either raise the Keep Rule for the duration or start `exms` right after step 5 and let its trail wait.

Once the load is applied, enable the target's foreign keys and triggers again.

## Step 6: validate, switch, and keep a way back

- **Lag:** heartbeat tables ([GoldenGate series Part 7](/blog/goldengate-lag-heartbeat-monitoring/)) work on SQL Server too; run `ADD HEARTBEATTABLE` on both deployments.
- **Content:** compare row counts and, for important tables, checksums computed the same way on both sides. Remember that empty strings on SQL Server are `NULL` on Oracle, and that SQL Server comparisons are usually case-insensitive where Oracle's are not.
- **Errors:** an empty Replicat report and discard file. [GoldenGate series Part 8](/blog/goldengate-troubleshooting-replicat-errors/) covers the Oracle-side errors.

The cutover follows [GoldenGate series Part 5](/blog/goldengate-zero-downtime-migration/): stop writes on SQL Server, let the CDC capture job, Extract, path and Replicat drain, check, move each identity column and sequence on Oracle past the highest replicated value (for an identity column, `ALTER TABLE ... MODIFY id GENERATED BY DEFAULT AS IDENTITY (START WITH LIMIT VALUE)`), enable triggers, and connect the converted application.

The way back is Oracle to SQL Server: an Extract on `ora` and a Replicat on `mss`, which needs its own checkpoint table on SQL Server. Prepare it before the cutover. Two details from Oracle's page matter if both directions ever run at once: tables that Replicat writes to on SQL Server are recaptured by the CDC Extract unless you set up loop detection with a checkpoint table under `ADD TRANDATA` and `TRANLOGOPTIONS EXCLUDEFILTERTABLE`, and that setup needs `sysadmin`.

## Caveats

**What CDC does and does not see**

- **No DDL and no `TRUNCATE`.** Changing a captured table means a documented 15-step procedure: quiesce the table, let Extract and Replicat finish it, stop both, `DELETE TRANDATA`, change source and target, `ADD TRANDATA`, restart. Freeze schema changes for the migration.
- **Computed columns** are not captured. Use `FETCHCOLS` if you must, knowing a fetched value may have changed since the original change, or recompute them on Oracle.
- **Large values.** `varchar(max)`, `nvarchar(max)` and `varbinary(max)` are logged as `NULL` in update before images unless the column changed, and `text`, `ntext` and `image` as `NULL` in deletes and update before images. Filtering and mapping are not supported for large objects over 4 KB. Values larger than the `max text repl size` server option need that option raised (on RDS, up to 64 MB through a parameter group).
- **`WRITETEXT` and `UPDATETEXT`** are not captured.
- **No-op updates** produce no CDC rows, so nothing reaches Oracle.
- **Column collations** that differ from the database's may write wrong characters to the CDC tables.

**Operations**

- **Keep SQL Server Agent and the capture job running.** If they stop, nothing is captured, and Extract waits.
- **The purge task is not optional.** Without it, SQL Server's cleanup can remove rows Extract still needs.
- **`EXCLUDEUSER` and `EXCLUDETRANS`** do not work with CDC capture, because user and transaction names are not in the staging tables.
- **Latency below 1 ms** between GoldenGate and SQL Server is Oracle's recommendation for remote capture.
- **Version check.** If the CDC objects' version does not match the Extract, it abends with `OGG-05337`; rerun `ADD TRANDATA` for every table, including heartbeat tables.

**Between the engines**

- **Empty strings become `NULL`** on Oracle, and can break `NOT NULL` constraints.
- **Case-insensitive collations.** Values that are duplicates in SQL Server's usual collation are distinct in Oracle. That rarely breaks the forward direction, but a reverse replication can hit duplicate keys on SQL Server.
- **Identity columns** need `GENERATED BY DEFAULT` on Oracle and a reset at cutover.
- **The code does not move.** T-SQL procedures, triggers, functions and the application's SQL need converting and testing separately.

## When another tool fits better

- **An outage of hours is acceptable.** SQL Developer's migration tools can copy the data as well as the schema, with no replication to run.
- **You only need a one-time copy into Oracle for analysis.** A bulk export and SQL*Loader or external tables are simpler.
- **The source is Azure SQL Database.** GoldenGate can deliver to it but not capture from it, so it needs another capture method.

## Summary

- GoldenGate for SQL Server reads SQL Server's CDC staging tables, so SQL Server Agent, the capture job and a Purge Change Data task are part of the setup.
- Convert the schema first, and decide types, identity columns and empty strings by hand.
- Load with `INITIALLOADOPTIONS USESNAPSHOT`, take the LSN from the report, and start the CDC Extract at that LSN.
- Freeze DDL and `TRUNCATE` for the migration, and check computed and large columns.
- Cut over with the GoldenGate series' Part 5 runbook, with a reverse path to SQL Server ready.

Next, Part 4 goes the other way out of Oracle: Oracle to MySQL.

Sources: [SQL Server supported versions](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/install-sql-server-supported-versions.html) · [SQL Server: supported data types, objects and operations](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-sql-server-understanding-whats-supported.html) · [Prepare the database for GoldenGate CDC capture](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-preparing-database-oracle-goldengate-cdc-capture.html) · [CDC capture method operational considerations](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-cdc-capture-method-operational-considerations-sqlserver.html) · [Users and privileges for SQL Server](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-users-and-privileges-oracle-goldengate-processes-sql-server.html) · [Database connections for SQL Server](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-connection-system-and-parameter-settings-sql-server.html) · [Precise instantiation for SQL Server](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/instantiate-precise-instantiation-sql-server.html) · [SQL Server to Oracle instantiation (Oracle A-Team)](https://blogs.oracle.com/dataintegration/oracle-goldengate-sql-server-to-oracle-database-instantiation) · [Automatic schema evolution in GoldenGate 26ai](https://blogs.oracle.com/dataintegration/introducing-automatic-schema-evolution-in-oracle-goldengate-26ai-synchronizing-schema-changes-across-heterogeneous-endpoints) · [SQL Developer migrations](https://www.oracle.com/database/technologies/getstarted-sql-developer-migrations.html)
