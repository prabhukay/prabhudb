---
title: 'Oracle to MySQL with GoldenGate: schema, precise initial load and cutover'
description: 'Part 4 of Database migrations with Oracle GoldenGate. Move a live Oracle database to MySQL or MySQL HeatWave: converting the schema and choosing types, preparing MySQL as a GoldenGate target, an initial load as of one SCN with no gaps, what MySQL Replicat does not support, and the binary log settings you need for a way back.'
pubDate: 2026-12-21
tags: ['goldengate', 'replication', 'cloud', 'oracle', 'mysql']
---

[Part 3](/blog/goldengate-migrate-sqlserver-to-oracle/) brought a database into Oracle. This part takes one out: an **Oracle** database moves to **MySQL**, which can be MySQL Server on your own hosts or a managed service such as MySQL HeatWave on OCI, Amazon RDS for MySQL, Aurora MySQL, Azure Database for MySQL or Google Cloud SQL for MySQL. Oracle's MySQL configuration page lists all of these for capture and delivery.

As with any change of engine, GoldenGate moves and synchronizes the rows. Converting the schema, PL/SQL and SQL is a separate project, and so is checking that the application behaves the same on MySQL.

> **What was tested.** I wrote this from Oracle's GoldenGate 26ai documentation and a post by Oracle's GoldenGate A-Team, linked throughout and listed at the end. I did not run it against a real Oracle or MySQL database, so treat the commands as a starting point for a rehearsal, not a verified runbook. Where I am interpreting rather than quoting the documentation, the text says so, and the data type table is my recommendation, not a published mapping. These are independent notes, not official Oracle material.

## Use cases

| Situation | Example |
|---|---|
| Moving an application to MySQL | A web application built on standard SQL moves off Oracle to cut license costs or to standardize on MySQL. |
| Moving into a managed MySQL service | The target is MySQL HeatWave, RDS for MySQL or another service, so the team stops running database hosts. |
| Splitting a domain out of a monolith | One schema moves to MySQL for a new service while the rest stays on Oracle. |
| A long parallel run | MySQL stays current for weeks while the converted application is tested against real data. |

It is a hard fit for applications that lean on PL/SQL packages, Oracle-specific SQL or types such as `SDO_GEOMETRY`. Those have to be rewritten before the data move is the question.

## How it works

```text
Oracle ──redo──▶ Extract ──trail om──▶ distribution path ──▶ Replicat (GoldenGate for MySQL) ──▶ MySQL (InnoDB)
                (GoldenGate for Oracle,                      (GoldenGate for MySQL deployment)
                 deployment "ora")                           ("mys", near the target)
```

Extract is the same Oracle Extract as in the [GoldenGate series](/blog/goldengate-first-replication/). The trail carries the table definitions with the data, so a Replicat built for MySQL can apply Oracle changes. GoldenGate for MySQL is its own build and deployment.

## The lab in this guide

| Item | Name used here |
|---|---|
| Source | Oracle AI Database 26ai, PDB `pdbshop`, schema `shop` |
| GoldenGate for Oracle | 26ai deployment `ora` |
| GoldenGate for MySQL | 26ai deployment `mys` |
| Target | MySQL 8.4, InnoDB, database `shop` |
| Processes | Extract `exsh`, initial load Extract `ilsh`, paths `dpsh` and `dpil`, Replicats `rpsh` and `rlsh` |

## Step 1: convert the schema

Create the MySQL tables before any data arrives. Oracle's A-Team post on Oracle to MySQL instantiation names Oracle SQL Developer and SQLines as conversion tools. GoldenGate 26ai's automatic schema evolution (`DDL AUTOSCHEMA`) can also create missing tables from the definitions in the trail; it became generally available in release 23.26.4, in October 2026. Check its supported operations page for a MySQL target and review every type it picks.

Either way, decide the types yourself:

| Oracle | MySQL I would choose | Watch for |
|---|---|---|
| `NUMBER(p)` with p ≤ 9 / ≤ 18 | `INT` / `BIGINT` | Use `DECIMAL(p)` when p is larger. |
| `NUMBER(p,s)` | `DECIMAL(p,s)` | MySQL `DECIMAL` allows up to 65 digits and a scale of 30. |
| `NUMBER` with no precision | `DECIMAL(38,s)` with a scale chosen from the data, or `DOUBLE` | Look at the actual values first; there is no exact equivalent. |
| `BINARY_FLOAT`, `BINARY_DOUBLE` | `FLOAT`, `DOUBLE` | GoldenGate's float precision is about 16 significant digits. |
| `DATE` | `DATETIME` | An Oracle `DATE` has a time of day. MySQL `DATE` would drop it. |
| `TIMESTAMP(n)` | `DATETIME(6)` | MySQL keeps at most 6 fractional digits, so `TIMESTAMP(9)` loses nanoseconds. |
| `TIMESTAMP WITH TIME ZONE` | `DATETIME(6)` in UTC, plus a zone column if needed | MySQL has no type that keeps an offset. |
| `VARCHAR2(n)` | `VARCHAR(n)` in `utf8mb4` | MySQL's 65,535-byte row limit counts four bytes a character; wide tables need `TEXT`. |
| `CHAR(n)` | `CHAR(n)` | MySQL strips trailing spaces from `CHAR` values when you read them by default. |
| `CLOB` | `LONGTEXT` | Cannot be part of a key. |
| `BLOB`, `RAW` | `LONGBLOB`, `VARBINARY` | Same. |
| `JSON` | `JSON` | Oracle's MySQL page says a table whose only column is `JSON` is not supported (it describes Extract abending, so test it for apply too). |

Also plan for:

- **Dates.** MySQL `DATETIME` starts at year 1000, and GoldenGate supports timestamps from year 0001. Oracle dates before 1000 need a decision.
- **Identifiers.** Oracle names arrive in upper case. Whether MySQL treats table names case-sensitively depends on `lower_case_table_names` and the operating system, so pick a convention (usually lower case) and write the `MAP` targets in it.
- **Sequences.** MySQL has `AUTO_INCREMENT` columns, not sequences. Replicat inserts the source's key values, and you move each `AUTO_INCREMENT` past the highest value at cutover.
- **Generated columns.** Oracle's page says Replicat cannot write to a MySQL generated column, so map source data for such columns to ordinary columns, or let MySQL compute them and leave them out of the `MAP`.
- **Keys.** Every table needs a primary key or unique index. GoldenGate does not support `BLOB` or `TEXT` columns in a primary key.

## Step 2: prepare MySQL

- **InnoDB.** Oracle's page supports apply to InnoDB and warns that apply to MyISAM, which is not transactional, may cause data integrity issues.
- **Character set and collation.** Use `utf8mb4`, and do not set `collation_server` to a binary collation such as `utf8mb4_bin`: Oracle's page says binary collations are not supported for multibyte character sets. The session character set comes from `SESSIONCHARSET` on `SOURCEDB`/`TARGETDB`; set it if the defaults do not match.
- **A database for GoldenGate's tables.** For example `ggadmin`, which holds the checkpoint table. The heartbeat table needs the database to exist first, and `event_scheduler=ON`.
- **The apply user.** Oracle's page lists the Replicat privileges: `SELECT`, `CREATE`, `CREATE VIEW`, `EVENT`, `INSERT`, `UPDATE`, `DELETE`, `DROP`, `EXECUTE`, and read access to `INFORMATION_SCHEMA`. The page does not give the statements; this is how I would write them:

  ```sql
  CREATE USER 'ggapply'@'mys-host' IDENTIFIED BY '<strong password>';
  GRANT SELECT, INSERT, UPDATE, DELETE ON shop.* TO 'ggapply'@'mys-host';
  GRANT SELECT, CREATE, CREATE VIEW, EVENT, INSERT, UPDATE, DELETE, DROP, EXECUTE
    ON ggadmin.* TO 'ggapply'@'mys-host';
  ```

  Add `DROP` and `CREATE` on `shop` only if you use automatic schema evolution.

- **The connection.** Add a database connection in the `mys` deployment (host, port, database) with the credential alias `ggmys`, then create the checkpoint table:

  ```text
  DBLOGIN USERIDALIAS ggmys
  ADD CHECKPOINTTABLE ggadmin.ckpt
  ```

## Step 3: prepare Oracle and start capture

Prepare Oracle as in [GoldenGate series Part 2](/blog/goldengate-prepare-oracle-database/): archive logging, forced logging, supplemental logging, `ENABLE_GOLDENGATE_REPLICATION`, a capture user with `OGG_CAPTURE`, and the alias `ggora`. Then, on `ora`:

```text
DBLOGIN USERIDALIAS ggora DOMAIN OracleGoldenGate
ADD SCHEMATRANDATA shop
REGISTER EXTRACT exsh DATABASE
ADD EXTRACT exsh, INTEGRATED TRANLOG, BEGIN NOW
ADD EXTTRAIL om, EXTRACT exsh
```

```text
EXTRACT exsh
USERIDALIAS ggora DOMAIN OracleGoldenGate
EXTTRAIL om
GETTRUNCATES
TABLE shop.*;
```

`GETTRUNCATES` captures `TRUNCATE TABLE` so it can be applied on MySQL, where Oracle's page says truncates are supported as DML with `GETTRUNCATES` on both Extract and Replicat. Leave it out if you would rather handle truncates by hand.

```text
START EXTRACT exsh
```

Add the distribution path `dpsh` from `ora` to `mys` for trail `om`, and start it.

## Step 4: a precise initial load as of one SCN

Data Pump cannot write to MySQL, so the copy uses GoldenGate's **initial load Extract**, which reads every table as of one SCN, and a Replicat that applies the rows. This follows Oracle's precise instantiation procedure and the A-Team's Oracle to MySQL post.

1. **Check undo first.** The load is a flashback query on every table. The A-Team warns that if enough undo cannot be kept for the whole load, this method cannot be used. Raise `UNDO_RETENTION` above the load's expected run time and make sure the undo tablespace can hold it.

2. **Pick the SCN.** Note `exsh`'s registration SCN. Wait until every open transaction started after it (`START_SCN` in `GV$TRANSACTION` above the registration SCN), then take the current SCN:

   ```sql
   SELECT MIN(scn) AS instantiation_scn
     FROM (SELECT MIN(start_scn) AS scn FROM gv$transaction
           UNION ALL
           SELECT current_scn FROM gv$database);
   ```

3. **Run the initial load Extract** on `ora`:

   ```text
   ADD EXTRACT ilsh SOURCEISTABLE
   ```

   ```text
   EXTRACT ilsh
   USERIDALIAS ggora DOMAIN OracleGoldenGate
   EXTFILE il, MEGABYTES 2000, PURGE
   REPORTCOUNT EVERY 60 SECONDS, RATE
   TABLE pdbshop.shop.*, SQLPREDICATE "AS OF SCN 18104068";
   ```

   ```text
   START EXTRACT ilsh
   ```

   It stops by itself when it has read everything. For a very large table, the A-Team splits the work across several initial load Extracts with `FILTER (@RANGE(n, total))`, each with the same `SQLPREDICATE`.

4. **Send trail `il`** with a second path, `dpil`.

5. **Apply it** on `mys`:

   ```text
   ADD REPLICAT rlsh, PARALLEL, EXTTRAIL il, CHECKPOINTTABLE ggadmin.ckpt
   ```

   ```text
   REPLICAT rlsh
   USERIDALIAS ggmys
   MIN_APPLY_PARALLELISM 1
   MAX_APPLY_PARALLELISM 6
   SPLIT_TRANS_RECS 10000
   REPORTCOUNT EVERY 60 SECONDS, RATE
   MAP pdbshop.shop.*, TARGET shop.*;
   ```

   There is no `BATCHSQL` here: Oracle's page says the MySQL Replicat does not support it. `SPLIT_TRANS_RECS` commits the load, which arrives as one synthetic transaction, in pieces. The A-Team notes that without a parallel Replicat you would tune `MAXTRANSOPS` instead. When the Replicat's statistics match the counts in the `ilsh` report, stop and delete `rlsh`.

6. **Start the ongoing Replicat** after the SCN:

   ```text
   ADD REPLICAT rpsh, PARALLEL, EXTTRAIL om, CHECKPOINTTABLE ggadmin.ckpt
   ```

   ```text
   REPLICAT rpsh
   USERIDALIAS ggmys
   GETTRUNCATES
   MAP pdbshop.shop.*, TARGET shop.*;
   ```

   ```text
   START REPLICAT rpsh, AFTERCSN 18104068
   ```

The copy holds every commit up to and including the SCN, and `AFTERCSN` applies only what came after, so each change lands once. Oracle's initial load page uses `ATCSN` in its example; the difference matters only for a transaction that committed exactly at that SCN, so test the boundary in the rehearsal. Leave `HANDLECOLLISIONS` out.

Then clean up: delete `ilsh`, `dpil` and the `il` trail, and add a trail purge task on each deployment.

## Step 5: validate, switch, keep a way back

- **Lag:** heartbeat tables ([GoldenGate series Part 7](/blog/goldengate-lag-heartbeat-monitoring/)), with `event_scheduler=ON` on MySQL.
- **Content:** compare counts at a quiet moment, then compare values for important tables. Compute checksums the same way on both sides; types, string padding and number formats differ between the engines, so normalize before hashing.
- **Errors:** the Replicat report and discard file should be empty.

The cutover follows [GoldenGate series Part 5](/blog/goldengate-zero-downtime-migration/). On MySQL, raise each table's `AUTO_INCREMENT` above the highest replicated key before the application connects.

The way back is MySQL to Oracle, with an Extract on `mys` and a Replicat on `ora`. Capture from MySQL needs binary log settings that a target never needed, so set them before the cutover:

```ini
log-bin=binlog
binlog-format=ROW
binlog-row-image=FULL
server-id=1
binlog_expire_logs_seconds=86400
```

On RDS and Aurora, set the same through a parameter group, keep automated backups on (otherwise the binary log reports `OFF` and Extract abends), and set retention with `CALL mysql.rds_set_configuration('binlog retention hours', 24);`.

## Caveats

**What does not cross from Oracle to MySQL**

- **No DDL.** Oracle's page says MySQL DDL replication works only between MySQL databases. Freeze Oracle DDL during the migration, or apply each change to both sides by hand with replication paused; automatic schema evolution is the other option to test.
- **No PL/SQL, no Oracle SQL.** Packages, procedures, triggers, views and the application's queries are converted separately.
- **Unsupported on the MySQL side:** spatial types, `SET`, views as targets, table renames, invisible columns, functional indexes, and the `armscii8`, `geostd8`, `keybcs2` and `utf16le` character sets.

**Data**

- **Fractional seconds stop at microseconds.** `TIMESTAMP(9)` is truncated.
- **Time zones.** `DATETIME` has no zone. Store UTC, and test a known local time end to end. OCI's Replicat page notes that GoldenGate processes default to GMT unless the Replicat sets `SETENV (TZ=...)`.
- **Empty strings.** Oracle already stores them as `NULL`, so MySQL receives `NULL`. An application that later writes `''` on MySQL will see different results from Oracle.
- **Wide rows.** Many `VARCHAR` columns in `utf8mb4` can exceed MySQL's row size limit; move the widest to `TEXT`.
- **No `BLOB` or `TEXT` in primary keys.**

**Operations**

- **No `BATCHSQL`** for the MySQL Replicat. Use parallel Replicat for throughput.
- **Undo for the initial load.** Without enough undo for the flashback query, the precise method does not work.
- **Two deployments, two builds.** GoldenGate for Oracle and GoldenGate for MySQL are separate installs and licenses.

## When another tool fits better

- **An outage of hours is acceptable.** Convert the schema, export the data to flat files and load it with MySQL's own tools.
- **The schema is small and the application is new.** Rebuild on MySQL and move the data once, without replication.
- **You need DDL to keep flowing for a long coexistence.** Test automatic schema evolution, or keep the schema frozen until the switch.

## Summary

- Convert the schema first; choose `DATETIME` for Oracle `DATE`, `DATETIME(6)` for timestamps, and `DECIMAL` for `NUMBER`.
- Use InnoDB, `utf8mb4` with a non-binary collation, and a database for GoldenGate's checkpoint and heartbeat tables.
- Copy with an initial load Extract `AS OF SCN` and a parallel Replicat without `BATCHSQL`, then start the ongoing Replicat with `AFTERCSN`.
- Expect no DDL from Oracle, and set the binary log options on MySQL before the cutover so you can replicate back.

Next, Part 5 takes the same path to PostgreSQL.

Sources: [MySQL: database configuration and supported databases](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-configuration-mysql.html) · [MySQL: supported data types, objects and operations](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-mysql-understanding-whats-supported.html) · [MySQL: database user for GoldenGate](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-database-user-oracle-goldengate-processes-mysql.html) · [MySQL: transaction log settings](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/prepare-transaction-logs-settings-and-requirements-ogg-mysql.html) · [Add a Replicat for MySQL (OCI GoldenGate)](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/replicate/add-a-replicat-for-mysql.html) · [Precise instantiation using initial load Extract](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/instantiate-add-initial-load-extract-using-admin-client.html) · [Oracle to MySQL precise instantiation (Oracle A-Team)](https://blogs.oracle.com/dataintegration/post/oracle-goldengate-oracle-to-mysql-precise-instantiation) · [Automatic schema evolution in GoldenGate 26ai](https://blogs.oracle.com/dataintegration/introducing-automatic-schema-evolution-in-oracle-goldengate-26ai-synchronizing-schema-changes-across-heterogeneous-endpoints)
