---
title: 'Replicating DDL with GoldenGate: what to include and what to keep out'
description: 'Part 9 of Oracle GoldenGate, from migration to active-active. How Extract captures schema changes, how the DDL parameter filters them, what DDL does to apply throughput, and a release process that keeps schema changes from breaking replication.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'dataops']
---

Data changes every second; the schema changes every release. When a column is added on the source and not on the target, the next insert that uses it fails on the target, and replication stops. You have two ways to keep the schemas in step: let GoldenGate replicate the DDL, or run every schema change on both sides yourself in a controlled order. Both work. Mixing them without a plan is what breaks things.

## How DDL is captured

For an Oracle source, Extract captures DDL natively through the database's logmining server, the same way it captures DML. Oracle's documentation gives Oracle 11.2.0.4 or later as the requirement for this capture method. There is no separate trigger to install for it.

Two prerequisites from Part 2 matter here:

- **Schema-level supplemental logging** (`ADD SCHEMATRANDATA`) on the source, so that tables created by replicated DDL are logged correctly from their first row. The documentation lists it as required on source and target when you use DDL replication.
- **DDL privileges for the apply user** on the target, such as `CREATE TABLE`, `ALTER TABLE` and `DROP TABLE` for the replicated schemas.

## The DDL parameter

One `DDL` parameter per parameter file, valid in Extract and Replicat, for Oracle-to-Oracle (and MySQL-to-MySQL) replication. Scopes:

| Scope | Covers |
|---|---|
| `MAPPED` | Objects named in a `TABLE` (Extract) or `MAP` (Replicat) statement |
| `UNMAPPED` | Objects not named in any `TABLE` or `MAP` |
| `OTHER` | DDL with other scope |
| `ALL` | Everything |

A good default for an Extract is to capture DDL only for the objects you replicate:

```text
EXTRACT exte
USERIDALIAS ggeast DOMAIN OracleGoldenGate
EXTTRAIL ea
DDL INCLUDE MAPPED
TABLE hr.*;
```

Filters narrow it further. Every `EXCLUDE` needs a matching `INCLUDE`, and an `EXCLUDE` wins over an `INCLUDE` with the same criteria:

```text
-- everything mapped, except index builds (INSTR matching is case-insensitive)
DDL INCLUDE MAPPED EXCLUDE INSTR 'CREATE INDEX'

-- mapped objects, but never anything in a scratch schema
DDL INCLUDE MAPPED &
    EXCLUDE OBJNAME scratch.*

-- only ALTER TABLE on one family of tables
DDL INCLUDE MAPPED OPTYPE ALTER OBJTYPE 'TABLE' OBJNAME hr.ord*
```

On the Replicat side, with no `DDL` parameter, Replicat applies all DDL that arrives in the trail. You can filter again there, and handle DDL errors separately from DML errors:

```text
REPLICAT repe
USERIDALIAS ggwest DOMAIN OracleGoldenGate
DDL INCLUDE MAPPED
DDLOPTIONS REPORT
DDLERROR DEFAULT ABEND
SOURCECATALOG pdbeast
MAP hr.*, TARGET hr.*;
```

`DDLOPTIONS REPORT` writes DDL details into the report file, which makes reviews easy. `DDLERROR` decides what happens when a DDL statement fails on the target. Abending is the safe default: a DDL that failed leaves the schemas different, and every DML after it may fail too.

If you do not want DDL replicated at all but still want GoldenGate's view of the table structures kept current, use `DDL EXCLUDE ALL`.

## What DDL does to throughput

DDL is a barrier. Replicat has to apply everything before a DDL statement, apply the DDL, and only then continue, so parallel apply pauses for every replicated DDL. ZDM's documentation calls this out for migrations: when DDL is replicated, Replicat serializes data. A deployment script that runs hundreds of small DDL statements in the middle of the day will show up as a lag spike.

Some DDL is also expensive on the target in its own right: an index build or a table move takes as long there as it did on the source, and the changes behind it wait.

## Choosing: replicate DDL, or deploy it twice?

| Approach | Good for | Watch out for |
|---|---|---|
| Replicate DDL | Many schemas, frequent small changes, targets that should mirror the source exactly | Changes you did not mean to send (scratch tables, maintenance), DDL that fails on the target, barrier lag |
| Deploy schema changes to both sides | Migrations, targets with different storage or indexing, active-active | Order matters: additive changes on the target first, then source; removals on the source first |

For deployments to both sides, the safe order is:

1. **Additive changes on the target first** (new nullable columns, new tables), then on the source. The target is ready before any row needs it.
2. **Destructive changes on the source first** (dropping columns, tables), then on the target once Replicat has applied everything that used them.
3. **Changes to keys** need extra care: supplemental logging must match the new key before any DML uses it ([Part 2](/blog/goldengate-prepare-oracle-database/)).

## DDL in migrations and active-active

- **During a migration** ([Part 5](/blog/goldengate-zero-downtime-migration/)), freeze DDL. ZDM excludes DDL from replication by default for this reason.
- **In active-active** ([Part 10](/blog/goldengate-active-active-conflicts/)), allow DDL at one site only, and make sure it is not captured again on its way back.

## A short checklist before enabling DDL replication

- Schema-level supplemental logging on the source schemas.
- DDL privileges for the apply user, limited to the replicated schemas.
- `DDL INCLUDE MAPPED` (not `ALL`) unless you really want everything.
- Exclusions for maintenance and scratch objects.
- `DDLERROR` set deliberately, and alerts on abends.
- A rule about who may run DDL, and where.

GoldenGate 26ai's release notes also list an Automatic Schema Evolution feature that detects and propagates supported schema changes. If you are on that release, read what "supported" covers for your source and target before relying on it.

## Summary

- Extract captures Oracle DDL natively; you control scope with one `DDL` parameter.
- Start from `DDL INCLUDE MAPPED`, exclude maintenance and scratch objects, and abend on DDL errors.
- Replicated DDL is a barrier for parallel apply.
- Whether you replicate DDL or deploy it twice, order the changes so the target is never behind the rows that need it.

Next, the last part takes on the hardest topology: two databases that both accept writes, with loop prevention and conflict resolution.

Sources: [Oracle: DDL replication](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/extract-ddl-replication-oracle.html) · [DDL parameter](https://docs.oracle.com/en/middleware/goldengate/core/23/reference/ddl.html) · [Configure a Replicat parameter file](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/replicat-configure-replicat-parameter-file.html) · [GoldenGate 26ai new features](https://docs.oracle.com/en/database/goldengate/core/26/release-notes/new-features.html)
