---
title: 'Zero-downtime migration with GoldenGate: a cutover runbook with a way back'
description: 'Part 5 of Oracle GoldenGate, from migration to active-active. Move a live Oracle database to a new version, platform or cloud: keep the old one serving, catch the new one up, switch over in minutes, and keep reverse replication ready in case you need to go back.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'cloud']
---

A physical migration copies the database files, so the target has the same version, platform and layout as the source. A **logical migration** copies the data and then replays the changes, so the target can be different: a newer database release, another operating system or byte order, a cloud service, a reorganized storage layout. With GoldenGate the source keeps serving the application the whole time, and the outage shrinks to the few minutes it takes to stop writes, confirm the target has every change and reconnect the application.

This part is a runbook built on the earlier parts. It assumes you have read [Part 2](/blog/goldengate-prepare-oracle-database/) (preparation) and [Part 4](/blog/goldengate-initial-load-instantiation/) (instantiation).

## The shape of the migration

```text
            weeks before                 cutover window            after
 source  ── Extract ── path ──►  target   │  stop writes          │  app on target
 (live)                           Replicat │  drain, verify        │  reverse Extract ── path ──► old source
                                           │  switch app           │  (fallback copy kept current)
```

1. **Forward replication** keeps the new database current while the old one serves users.
2. **Cutover** is a short, rehearsed window: stop writes, drain, verify, switch.
3. **Reverse replication** keeps the old database current with changes made on the new one, so going back is a reconnection, not a restore.

Oracle's Zero Downtime Migration (ZDM) tool automates this pattern for its logical online method, using Data Pump for the initial copy and GoldenGate for replication, and it can pause after replication is set up so you can validate before switching. Whether you use ZDM or run the steps yourself, it helps to know what is happening underneath.

## Phase 1: assess (do this first, not last)

- **Unsupported data types and objects.** Check every table against the supported-types list for your GoldenGate release. Decide early what happens to anything that is not supported: convert it, copy it at cutover, or leave it behind.
- **Tables without keys.** List them (Part 2 has the query). Fix them or choose `KEYCOLS` now.
- **DDL.** Agree on a DDL freeze for the migration window. ZDM excludes DDL from replication by default, and its documentation advises avoiding DDL during migration. If you must replicate DDL, read [Part 9](/blog/goldengate-ddl-replication/) first.
- **Things that are not table data.** Sequences, scheduler jobs, database links, directories, grants to roles, external tables. Write down how each one gets to the target.
- **Volume.** Measure redo generated per hour at peak. It sizes the trail storage, the network and how long the target takes to catch up after the copy.
- **The application.** Find every connection string, batch job and integration that writes to the source. The cutover only works if you can stop all of them.

## Phase 2: build forward replication

1. Prepare source and target (Part 2). On the target, also create the users and tablespaces the application needs.
2. Start the Extract and distribution path (Part 3).
3. Instantiate the target (Part 4), keeping target triggers, cascade constraints and scheduler jobs disabled so changes are not applied twice.
4. Start the Replicat and let it catch up.

Leave forward replication running for days, not hours, before the cutover. Watch lag across a full business cycle, including month-end batches if they are in the window.

## Phase 3: validate while live

- **Lag:** set up heartbeat tables ([Part 7](/blog/goldengate-lag-heartbeat-monitoring/)) so you know the real end-to-end delay.
- **Data:** compare content, not just row counts. Oracle GoldenGate Veridata can compare tables while replication runs; table-by-table hash comparisons on quiet tables are a cheaper option.
- **Application tests:** run read-only tests against the target. Do not let anything write to it yet.
- **Errors:** the Replicat report and discard file should be empty. Every apply error before cutover is a data difference after cutover.

## Phase 4: prepare the way back

Before the cutover, prepare reverse replication from the new database to the old one, but do not start it:

- Prepare the new database as a capture source (Part 2): supplemental logging, `ENABLE_GOLDENGATE_REPLICATION`, a capture user.
- Prepare the old database as an apply target: an apply user, a checkpoint table, triggers and jobs that would double-apply turned off at cutover.
- Write the Extract and Replicat parameter files and the distribution path definitions, reviewed and ready.

This is the step that turns "we can probably roll back with last night's backup" into "we can switch back in the same window, with no data lost".

## Phase 5: the cutover

Rehearse this at least once on a copy, with a stopwatch.

| Step | Action | Check |
|---|---|---|
| 1 | Stop application writes to the source: stop app servers and batch jobs, disable logins for application users | No application sessions remain |
| 2 | Note the source SCN once writes have stopped | `SELECT current_scn FROM v$database;` |
| 3 | Let Extract reach the end of the redo | `SEND EXTRACT exte, LOGEND` reports that it is at the end |
| 4 | Let the path and Replicat drain | `LAG REPLICAT repe` shows no lag; `INFO REPLICAT repe` shows it at the end of the trail |
| 5 | Stop Replicat, then the path and Extract | All forward processes stopped |
| 6 | Final checks | Row counts for key tables; checksums for the most important ones |
| 7 | Bring the target to life | Move sequences above the source's last values; enable triggers, constraints and scheduler jobs; recompile invalid objects |
| 8 | Start reverse replication | Register and add the Extract on the new database (`BEGIN NOW` is safe because nothing writes to it yet), start the path, start the Replicat on the old database |
| 9 | Connect the application to the target | Smoke tests pass; reverse Extract is capturing |

Sequences are the classic cutover bug. Replicat applies the rows, not the sequence's internal state, so a target sequence can hand out values that already exist. Before reopening, set each target sequence above the highest value used on the source, with some margin.

## Phase 6: after the switch

- Keep reverse replication running until the business is confident: through at least one full business cycle.
- If you need to go back, repeat the cutover in the other direction: stop writes on the new database, drain the reverse replication, reconnect the application to the old one.
- When you are done, stop and delete the reverse processes, unregister the Extract from the new database (`UNREGISTER EXTRACT ... DATABASE`) so the database does not keep a logmining session and its redo for nothing, and remove GoldenGate objects you no longer need.

## Mistakes that cost the most

- **Starting Extract after the copy.** The gap between the copy and the Extract start is lost. Extract always comes first.
- **Writes you forgot about.** A batch server nobody mentioned keeps writing to the old database after cutover. Disable application logins on the source, do not just ask people to stop.
- **Triggers firing on the target.** A trigger that writes an audit row on the source also fires when Replicat applies the change on the target, unless you disable it or tell it to skip Replicat sessions. Then the audit row from the source arrives as well.
- **No rehearsal.** The first cutover should not be the real one.

## Summary

- A logical migration keeps the source live, and the outage is only the cutover window.
- Assess types, keys, DDL and non-table objects before building anything.
- Validate content while replication runs, then cut over with a checklist and a stopwatch.
- Prepare reverse replication before the cutover so going back is just another switch.

Next, Part 6 looks closely at the apply side: the four kinds of Replicat and how to choose between them.

Sources: [Introduction to Zero Downtime Migration](https://docs.oracle.com/en/database/oracle/zero-downtime-migration/26.1/zdmug/introduction-to-zero-downtime-migration.html) · [Using Data Pump for automatic per-table instantiation](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/using-data-pump-automatic-table-instantiation-oracle-ma.html) · [Oracle GoldenGate Veridata](https://docs.oracle.com/en/middleware/goldengate/veridata/12.2.1.4/gvdug/intro-veridata.html)
