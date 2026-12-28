---
title: 'The whole RAC database hangs: finding a shared cause across every instance'
description: 'Part 3 of Production DB troubleshooting: Oracle. When every instance of a RAC database stops at once, the cause is usually something they share: the recovery area, ASM, the interconnect, storage, or a global lock. A runbook to collect cluster-wide evidence, find the shared cause and decide between fixing it live and restarting the database.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'observability']
---

When one instance of a RAC database hangs, the cluster can work around it ([Part 2](/blog/oracle-rac-instance-hang/)). When every instance hangs at the same moment, RAC's redundancy does not help, because the instances are all stuck on the same thing. That is also the most useful clue you have: **a simultaneous hang on every instance almost always has a shared cause.** Your job is to find what the instances share that has stopped working.

This part builds on [Part 1](/blog/oracle-database-hang-hanganalyze/) (single-instance hang, HANGANALYZE, reading chains) and Part 2 (the `GV$` views, LMS, Blocker Resolver and eviction).

## What the instances share

Before running anything, keep this list in mind. Nearly every cluster-wide hang is one of these:

| Shared component | How it hangs every instance |
|---|---|
| Archive destination or fast recovery area | All instances archive to it. When it is full, every LGWR stops at the next log switch. |
| ASM disk group or ASM instances | Every instance writes data, redo and archives through ASM. A full disk group or a hung ASM instance stops them all. |
| Storage | Shared disks that stop completing I/O hang every writer on every node. |
| Private interconnect | Cache Fusion and global locks travel over it. Lost packets or a failed switch stall block transfers everywhere. |
| Global locks on a hot object | A dictionary lock, a sequence or DDL on an object used on every instance queues sessions cluster-wide. |
| Clusterware and voting disks | If the nodes cannot agree on membership, the cluster freezes database activity until it is resolved. |

## Step 1: one fast picture of the whole cluster

From any instance where you can log in, group the active sessions by instance and event:

```sql
SELECT inst_id,
       DECODE(state, 'WAITING', event, 'ON CPU') AS activity,
       COUNT(*)                                  AS sessions
FROM   gv$session
WHERE  status = 'ACTIVE' AND type = 'USER'
AND    NVL(wait_class, 'x') <> 'Idle'
GROUP  BY inst_id, DECODE(state, 'WAITING', event, 'ON CPU')
ORDER  BY sessions DESC
FETCH FIRST 25 ROWS ONLY;
```

If the same event dominates on every instance, it points straight at the shared component:

| Dominant event on every instance | Look at |
|---|---|
| `log file switch (archiving needed)` | Archive destination or recovery area (step 3) |
| `log file switch (checkpoint incomplete)`, `free buffer waits` with long `db file parallel write` | Storage write throughput |
| `log file sync` with very long `log file parallel write` | Storage or ASM for the redo disk group |
| `gc ... lost`, `gc current request` or `gc cr request` lasting seconds | Interconnect (step 4) |
| `enq: ...` or `row cache lock` with one final blocker | A global lock (step 5) |
| `library cache lock` across instances | DDL or a recompile on a shared object (step 5) |

If you cannot log in anywhere, use `sqlplus -prelim / as sysdba` on each node and go to step 2.

## Step 2: collect cluster-wide evidence first

A cluster-wide hang often ends in a full restart, and a restart destroys the evidence. Spend two minutes on collection before anything else. From one instance:

```text
SQL> oradebug setmypid
SQL> oradebug unlimit
SQL> oradebug -g all hanganalyze 3
-- wait about a minute
SQL> oradebug -g all hanganalyze 3
SQL> oradebug -g all dump systemstate 258
```

The output lands in the diagnostic process trace files on each instance. If one instance does not respond to `-g all`, connect to it directly with a preliminary connection and run the local versions from Part 1.

At the same time, save the alert log of every instance and the Clusterware alert log for the last hour. If Autonomous Health Framework is installed, `tfactl diagcollect` gathers database, ASM, Clusterware and OS logs from every node in one run, which is what Oracle Support will ask for.

Read the chains in the HANGANALYZE output the same way as in Part 1, but note the `instance:` line of each session. A cluster-wide hang typically shows long chains whose head is a **background process** (LGWR, an ARCn process, LMS, LMD) or one session that every instance waits for.

## Step 3: the archiver and the recovery area

This is the most common cluster-wide hang, because in RAC every instance archives to the same shared location, usually the fast recovery area in an ASM disk group. When it fills, all instances stop at their next log switch within minutes of each other.

```sql
SELECT name, space_limit/1024/1024/1024 AS limit_gb,
       space_used/1024/1024/1024 AS used_gb,
       space_reclaimable/1024/1024/1024 AS reclaimable_gb
FROM   v$recovery_file_dest;

SELECT inst_id, dest_id, status, error
FROM   gv$archive_dest
WHERE  status <> 'INACTIVE';
```

Ordinary users trying to connect see ORA-00257 ("Archiver error. Connect AS SYSDBA only until resolved"). The fix is the same as for a single instance, except that a parameter change must apply to every instance (`SID='*'`). [Part 5](/blog/oracle-archiver-stuck-recovery-area-full/) has the full runbook.

## Step 4: ASM, storage and the interconnect

**ASM.** Check free space and the state of the disk groups from any node:

```text
$ asmcmd lsdg
$ asmcmd lsop
```

A disk group at or near zero `Usable_file_MB` hangs any instance that needs to grow a file or create an archived log. A long-running rebalance (`lsop`) on a busy disk group slows everything, but does not usually hang it. Check the ASM instances' alert logs as well: an ASM instance that is itself hung stops every database instance on its node.

**Storage.** If background writers on every node are waiting on I/O, look at the OS on each node: `iostat -xm 5` shows device latency and utilization, and processes in state `D` in `ps` are waiting on I/O that is not completing. Compare across nodes: the same latency everywhere points to the shared array or SAN; one node only points to that node's paths.

**Interconnect.** Cache Fusion needs a fast, loss-free private network. Check which interfaces the instances use, and whether blocks are being lost:

```sql
SELECT inst_id, name, ip_address, is_public, source
FROM   gv$cluster_interconnects;

SELECT inst_id, name, value
FROM   gv$sysstat
WHERE  name IN ('gc blocks lost', 'gc blocks corrupt')
ORDER  BY inst_id, name;
```

Run the second query twice a minute apart. A `gc blocks lost` count that is climbing means packets are being dropped on the private network; the `gc current block lost` and `gc cr block lost` wait events confirm it at the session level. The usual causes are a network problem, mismatched MTU settings on the private interfaces, or socket buffer settings that are too small. Check the interfaces with the OS tools (`ip -s link`, `netstat -s` for UDP errors) on every node. `oradebug ipc` writes the details of the instance's private network setup to its trace file if you need to confirm what the database is actually using.

## Step 5: global locks on a hot object

Some cluster-wide hangs are ordinary blocking chains that happen to span instances. The `GV$SESSION` query from Part 2 finds the final blocker on whatever instance it lives:

```sql
SELECT final_blocking_instance AS blocker_inst,
       final_blocking_session  AS blocker_sid,
       COUNT(*)                AS waiters
FROM   gv$session
WHERE  final_blocking_session_status = 'VALID'
GROUP  BY final_blocking_instance, final_blocking_session
ORDER  BY waiters DESC;
```

Patterns that hang every instance:

- **A sequence with `ORDER` or a small cache, used on every instance.** Each `NEXTVAL` that runs out of cache needs a global lock on the sequence's dictionary row, so inserts across the cluster queue on `row cache lock` or a sequence enqueue. Use `CACHE` of at least a few hundred for busy sequences and `NOORDER` unless ordering across instances is truly required.
- **DDL or a statistics gather on a hot table during peak load.** The library cache locks are global, so sessions on all instances wait.
- **An idle blocker holding a row everyone needs**, such as a counter or control row. The fix is the same as in Part 1; kill it from any instance with `ALTER SYSTEM KILL SESSION 'sid,serial#,@inst_id' IMMEDIATE`.

## Step 6: fix live or restart?

Fix it live when the shared cause can be fixed live: free space in the recovery area or the disk group, kill the blocker, stop the DDL, repair the network path. In those cases the database resumes by itself, usually within seconds, and nothing needs to restart.

Restart when the evidence shows the cluster's own machinery is stuck: chains with a background process at the head that do not change between two HANGANALYZE runs, LMS or LMD not responding on any node, or a hang that persists after the shared cause is fixed. With the evidence collected:

```text
$ srvctl stop database -db PROD -stopoption abort
$ srvctl start database -db PROD
$ srvctl status database -db PROD -verbose
```

`abort` is the right option here: a normal or immediate shutdown has to talk to the hung processes and may itself hang. Instance recovery runs at startup.

If Clusterware itself is unhealthy (`crsctl check cluster -all` reports problems, or nodes are being evicted), the database is a symptom. Restarting it will not help until the cluster stack is fixed, and that is work for the platform team with the Clusterware logs in hand.

## After the incident

- Keep the HANGANALYZE and systemstate traces from every instance, all alert logs and the Clusterware logs.
- Record which shared component failed and why it was not caught earlier. Recovery area usage, disk group free space and lost blocks are all easy to alert on before they cause a hang.
- Check whether Blocker Resolver or eviction acted during the incident. Their messages explain sessions or instances that disappeared.

## Summary

- When every instance hangs at once, look for the shared cause: recovery area, ASM, storage, interconnect, a global lock or Clusterware.
- A single `GV$SESSION` query grouped by instance and event usually names the shared component.
- Collect `oradebug -g all hanganalyze 3` twice and `oradebug -g all dump systemstate 258` before any restart.
- Check `gc blocks lost`, `GV$CLUSTER_INTERCONNECTS`, `asmcmd lsdg` and `V$RECOVERY_FILE_DEST` in the first ten minutes.
- Fix live when the cause can be fixed live; otherwise stop the database with `abort` after collecting evidence.

Next, Part 4 goes deeper into the most common chain of all: row locks, TM locks from unindexed foreign keys, and deadlocks.

Sources: [Troubleshooting Oracle RAC](https://docs.oracle.com/en/database/oracle/oracle-database/26/racad/troubleshooting-oracle-rac.html) · [Monitoring Oracle RAC performance](https://docs.oracle.com/en/database/oracle/oracle-database/26/racad/monitoring-performance.html) · [Descriptions of wait events](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/descriptions-of-wait-events.html) · [ORA-00257](https://docs.oracle.com/error-help/db/ora-00257/) · [V$RECOVERY_AREA_USAGE](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-RECOVERY_AREA_USAGE.html) · [Components of Autonomous Health Framework](https://docs.oracle.com/en/engineered-systems/health-diagnostics/autonomous-health-framework/ahfug/components-ahf.html)
