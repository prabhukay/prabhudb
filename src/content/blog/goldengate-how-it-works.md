---
title: 'How Oracle GoldenGate works: Extract, trails, paths and Replicat'
description: 'Part 1 of Oracle GoldenGate, from migration to active-active. The moving parts of a GoldenGate deployment, how a committed change travels from source to target, and the checkpoints that let it restart without losing or repeating work.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'cloud', 'oracle']
---

Oracle GoldenGate is the tool many teams reach for when a database has to move without a long outage, or when two databases have to stay in step while both keep working. It reads committed changes from the source database's logs, writes them to its own files, ships those files across the network and applies them to a target. The source stays online the whole time.

This series goes from the basics to the hard parts: preparing a database, a first replication, an initial load with no gaps, a zero-downtime migration with a way back, choosing a Replicat, measuring lag, fixing apply errors, replicating DDL, and finally active-active replication with conflict handling. These are independent notes built on Oracle's public documentation, not official Oracle material. Commands follow the GoldenGate 26ai Microservices Architecture documentation. Older releases use the same ideas with some differences in syntax, so check the reference for the version you run.

## The path of one change

Follow a single `UPDATE` on the source:

1. The application commits. The change is in the database's redo log.
2. **Extract** captures it. For Oracle, Extract runs in integrated mode: the database's logmining server reads the redo and hands Extract logical change records for committed transactions.
3. Extract writes the change to a **trail**, a series of files on disk in GoldenGate's own format.
4. A **distribution path** in the Distribution Service reads the trail and sends it over the network.
5. The **Receiver Service** on the target side writes it to a trail there.
6. **Replicat** reads that trail, builds the equivalent SQL and applies it to the target, in commit order unless you tell it how to parallelize safely.

```text
 source DB redo
      │
   Extract ──► trail (ea) ──► Distribution Service ══network══► Receiver Service ──► trail (ea) ──► Replicat ──► target DB
                               (distribution path)
```

Only committed transactions reach the trail. A transaction that rolls back on the source never shows up on the target.

## The services in a deployment

GoldenGate's Microservices Architecture splits the work into services that each expose a REST API and a web interface:

| Service | What it does |
|---|---|
| Service Manager | Watches over the deployments on a host and starts and stops their services |
| Administration Service | Creates, starts, stops and monitors Extract and Replicat |
| Distribution Service | Sends trails from source to one or more targets (it replaces the old source-side data pump) |
| Receiver Service | Accepts incoming trails on the target side |
| Performance Metrics Service | Collects metrics from all the processes in one place |

You can drive all of this from the web interface, the REST API or the **Admin Client**, a command-line tool. This series uses Admin Client commands because they are easy to copy, review and keep in version control.

When the target sits behind a firewall that will not accept incoming connections, you can turn the path around: a **receiver path** is started from the target side and pulls the trail from the source's Distribution Service.

## Trails

A trail is a sequence of files named with a two-character prefix and a nine-digit sequence number, such as `ea000000012`. Each file holds change records with a header (operation type, table, commit time, position in the source log) and the column data. Trails decouple capture from apply: Extract can keep capturing while the network is down or the target is under maintenance, and Replicat catches up when it can.

That decoupling has a cost in disk space. If Replicat stops for a day, the trail files for that day have to be kept until it has applied them. Plan trail storage for the longest outage you want to survive, and purge trail files only after every reader is past them.

## Checkpoints: why restarts are safe

Every process records how far it has got:

- Extract records its read position in the source log and its write position in the trail.
- A distribution path records how far it has sent.
- Replicat records how far it has applied, both in a checkpoint file and, for most Replicat types, in a **checkpoint table** in the target database. The checkpoint table is updated in the same transaction as the applied data, so after a crash Replicat knows exactly which transactions committed on the target.

When a process restarts, it resumes from its checkpoint. Nothing is lost and nothing is applied twice, as long as nobody edits checkpoints by hand or repositions a process without understanding why.

## CSN: the position that ties it together

Every captured change carries a **commit sequence number** (CSN). For an Oracle source the CSN is the system change number (SCN) of the commit. CSNs give you one ordered clock across the whole flow, and you will use them constantly:

- to start Extract at a known point,
- to start Replicat after the point an initial copy was taken (Part 4),
- to cut over a migration cleanly (Part 5),
- to line up a trail record with what happened in the source database when you troubleshoot (Part 8).

## Topologies

The same building blocks make every shape of replication:

- **Unidirectional**: one source, one target. Reporting copies, migrations, upgrades.
- **Broadcast**: one source to several targets, with one distribution path per target.
- **Consolidation**: several sources into one target, for example regional databases into a central one.
- **Cascading**: changes pass through an intermediate database or hub on their way to the final target.
- **Bidirectional and active-active**: two or more databases that all accept writes and replicate to each other. This is the hardest shape, because of loops and conflicts, and it gets its own part at the end of the series.

Start with unidirectional replication. Every harder topology is several unidirectional flows plus rules about what each one may apply.

## What GoldenGate does not do for you

- It does not make the target identical by magic. You still need a consistent starting copy (Part 4) and a check that the two sides match.
- It does not replicate what it cannot see. A table without supplemental logging, an unsupported data type or a `NOLOGGING` operation can leave a hole (Part 2).
- It does not decide who wins when two sites change the same row. You configure that (Part 10).

## Summary

- Extract captures committed changes, trails store them, distribution paths move them and Replicat applies them.
- Checkpoints, including the checkpoint table on the target, make restarts safe.
- The CSN is the shared clock for starting, instantiating and cutting over.
- Every complex topology is built from unidirectional flows.

Next, Part 2 prepares an Oracle source and target: archive logging, forced logging, supplemental logging and the database users GoldenGate needs.

Sources: [Components of GoldenGate Microservices Architecture](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/overview-components-oracle-goldengate-microservices-architecture.html) · [About data replication components](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/overview-components-data-replication-oracle-goldengate.html)
