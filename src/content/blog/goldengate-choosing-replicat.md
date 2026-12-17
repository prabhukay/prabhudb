---
title: 'Classic, coordinated, integrated or parallel: choosing a GoldenGate Replicat'
description: 'Part 6 of Oracle GoldenGate, from migration to active-active. How each Replicat type applies changes, what parallel Replicat does with dependencies and large transactions, the parameters that matter, and the few cases where the default is not the right choice.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'sql-tuning']
---

Capture is rarely the bottleneck in GoldenGate. Apply usually is. The source database wrote its changes with hundreds of sessions in parallel, and the target has to replay them while keeping every transaction intact and every dependent change in order. How Replicat does that depends on which type you create, and the type is fixed when you run `ADD REPLICAT`.

## The short answer

Oracle's documentation recommends **parallel Replicat in nonintegrated mode** unless you need a feature that only another type provides. It works for Oracle and non-Oracle targets, works out dependencies between transactions itself, and splits very large transactions into pieces it can apply in parallel.

The rest of this part explains why, and when to pick something else.

## The four types

| Type | How it applies | Created with |
|---|---|---|
| Classic (nonintegrated) | One thread, transactions in trail order | `ADD REPLICAT r1, EXTTRAIL ea` |
| Coordinated | Several threads; you decide which tables or key ranges go to which thread | `ADD REPLICAT r2, COORDINATED MAXTHREADS 8, EXTTRAIL ea, CHECKPOINTTABLE ...` |
| Integrated | Sends changes to an inbound server inside the Oracle database, which applies them with its own apply servers | `ADD REPLICAT r3, INTEGRATED, EXTTRAIL ea, CHECKPOINTTABLE ...` |
| Parallel | GoldenGate computes dependencies and applies independent batches in parallel; nonintegrated or integrated mode | `ADD REPLICAT r4, PARALLEL [, INTEGRATED], EXTTRAIL ea, CHECKPOINTTABLE ...` |

Parallel and coordinated Replicat require a checkpoint table. A coordinated Replicat's group name can have at most five characters, and its default is 25 threads (500 at most).

### Classic

Simple and predictable: one session applies everything in order. It is fine for low volume, and it is the easiest to reason about when you debug. It cannot keep up with a busy OLTP source, and it lacks most of the newer features.

### Coordinated

Coordinated Replicat is parallel, but you supply the parallelism rules. You split work by table or by key range in the `MAP` statements, and anything that touches several threads becomes a barrier where the threads synchronize. It can do well when the workload partitions cleanly. The cost is that you own correctness: if two threads apply dependent changes, nothing stops them from going out of order. It also does not compute dependencies or tune its own parallelism.

### Integrated

Integrated Replicat hands logical change records to an inbound server in the target database, which works out dependencies and applies in parallel. Some features exist only here (or in parallel Replicat running in integrated mode):

- automatic conflict detection and resolution ([Part 10](/blog/goldengate-active-active-conflicts/)),
- procedural replication,
- DML and DDL handlers in the database.

Its parallelism is tuned with inbound server parameters, for example:

```text
DBOPTIONS INTEGRATEDPARAMS(PARALLELISM 4)
```

### Parallel

Parallel Replicat moves dependency work out of the database and into GoldenGate, and adds the ability to split big transactions. Inside it:

- **Mappers** read the trail in parallel and map the records.
- The **collater** puts mapped transactions back into trail order.
- The **scheduler** works out which transactions depend on each other (they touch the same rows, or related rows through keys) and groups independent ones into batches.
- **Appliers** apply each batch on their own database connections, and record what they applied in the checkpoint table.

In **nonintegrated** mode the appliers run SQL directly; the documentation recommends this mode for the best OLTP performance. In **integrated** mode they pass changes to the inbound server, which you need for the integrated-only features above. Only Oracle targets support integrated mode.

## The parameters that matter

```text
REPLICAT repe
USERIDALIAS ggwest DOMAIN OracleGoldenGate
MAP_PARALLELISM 3
MIN_APPLY_PARALLELISM 2
MAX_APPLY_PARALLELISM 10
SPLIT_TRANS_RECS 60000
SOURCECATALOG pdbeast
MAP hr.*, TARGET hr.*;
```

| Parameter | Default | What it controls |
|---|---|---|
| `MAP_PARALLELISM` | 2 | Mapper threads reading the trail (1 to 100) |
| `APPLY_PARALLELISM` | 4 | Fixed number of applier connections to the target |
| `MIN_APPLY_PARALLELISM` / `MAX_APPLY_PARALLELISM` | none | A range for automatic tuning of appliers; do not combine with `APPLY_PARALLELISM` |
| `SPLIT_TRANS_RECS` | off | Split transactions larger than this many records into pieces applied in parallel; dependencies between pieces are still honored |
| `LOOK_AHEAD_TRANSACTIONS` | 10000 | How far ahead the scheduler looks when it builds batches |
| `CHUNK_SIZE` | release default | When a transaction counts as large; large ones are serialized, so raising it costs memory |
| `COMMIT_SERIALIZATION` | off | Commit strictly in trail order (slower; for targets that need it) |

Two things to check before tuning numbers:

- **Index foreign key columns on the target.** The appliers need it, and it is the single most common reason a parallel Replicat crawls.
- **Look at the shape of the workload.** If most of the volume is one huge nightly transaction, `SPLIT_TRANS_RECS` matters more than more appliers. If it is many small transactions on a few hot rows, they are dependent on each other and no Replicat type will apply them in parallel.

## When the default is not the right choice

- **You need automatic conflict resolution, procedural replication or in-database handlers:** use integrated, or parallel in integrated mode.
- **You map one source table to several target tables** (`ALLOWDUPTARGETMAP`): the documentation's feature table shows this only for coordinated and classic Replicat.
- **You need to spread apply across RAC nodes:** parallel and coordinated support cross-node processing.
- **Very low volume, and simplicity matters most:** classic is still fine.

## How to tell whether apply is the bottleneck

```text
LAG REPLICAT repe
STATS REPLICAT repe, TOTALSONLY *, REPORTRATE SEC
```

If Extract and the path keep up (their lag is small) but Replicat lag grows during the busy hours and recovers overnight, apply is the bottleneck. Before raising parallelism, look at the target itself: waits on index maintenance, missing foreign key indexes, triggers doing extra work, and redo or I/O limits on the target will cap every Replicat type equally.

## Summary

- Default to parallel Replicat in nonintegrated mode.
- Use integrated mode when you need conflict resolution, procedural replication or in-database handlers.
- Coordinated Replicat only when you need a feature that requires it, and accept that you own the partitioning.
- Index foreign keys on the target before tuning anything else.

Next, Part 7 is about measuring lag properly, end to end, with heartbeat tables.

Sources: [About parallel Replicat](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/replicat-parallel-replicat.html) · [Select a Replicat type](https://docs.oracle.com/en/middleware/goldengate/core/23/coredoc/replicat-select-replicat-type-your-deployment.html) · [ADD REPLICAT](https://docs.oracle.com/en/database/goldengate/core/26/gclir/add-replicat.html) · [About integrated Replicat](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/replicat-integrated-replicat.html)
