---
title: 'One RAC instance hangs, the others keep running: diagnosing an instance hang in a cluster'
description: 'Part 2 of Production DB troubleshooting: Oracle. When one instance of a RAC database stops responding: confirm it from a healthy node with the GV$ views, collect cluster-aware HANGANALYZE, check LMS and the host, understand what Blocker Resolver will do on its own, and drain or stop the sick instance safely.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'observability']
---

A RAC cluster is meant to survive the loss of an instance, and it does that well when an instance crashes. The harder case is an instance that is still alive but has stopped making progress. Its sessions hang, applications connected to it time out, and, because RAC instances share every block through Cache Fusion, sessions on the healthy instances start waiting for blocks the sick one holds.

[Part 1](/blog/oracle-database-hang-hanganalyze/) covered a hang on a single-instance database. This part assumes you have read it: the chains, HANGANALYZE levels and kill decisions all still apply. What changes in RAC is where you look from, what the cluster does on its own, and the option of taking one instance out without stopping the database.

## What it looks like

- Connections that land on one instance hang; connections to the others work.
- `srvctl status database` still shows every instance as running, because the processes are alive.
- On the healthy instances, sessions pile up on global cache events such as `gc buffer busy acquire` or `gc current request` for blocks the sick instance holds, so the whole application feels slow, not just a quarter of it.
- The sick instance's alert log goes quiet, or fills with warnings from its background processes.

## Step 1: work from a healthy instance

Do not start on the sick node. Connect to a healthy instance, where logins and queries work, and use the `GV$` views, which add an `INST_ID` column and gather rows from every instance that can answer.

First, how many sessions are waiting, on which instance, and on what:

```sql
SELECT inst_id,
       DECODE(state, 'WAITING', event, 'ON CPU') AS activity,
       COUNT(*)                                  AS sessions
FROM   gv$session
WHERE  status = 'ACTIVE' AND type = 'USER'
AND    NVL(wait_class, 'x') <> 'Idle'
GROUP  BY inst_id, DECODE(state, 'WAITING', event, 'ON CPU')
ORDER  BY sessions DESC
FETCH FIRST 20 ROWS ONLY;
```

Then where the chains end. `FINAL_BLOCKING_INSTANCE` is the important column: when most chains end on one instance, that is your sick instance even if its own sessions cannot be queried.

```sql
SELECT final_blocking_instance AS blocker_inst,
       final_blocking_session  AS blocker_sid,
       COUNT(*)                AS waiters,
       LISTAGG(DISTINCT inst_id, ',') WITHIN GROUP (ORDER BY inst_id) AS waiter_insts
FROM   gv$session
WHERE  final_blocking_session_status = 'VALID'
GROUP  BY final_blocking_instance, final_blocking_session
ORDER  BY waiters DESC;
```

`V$WAIT_CHAINS` is cluster-aware: its `INSTANCE` and `BLOCKER_INSTANCE` columns show chains that cross instances, so a query on any healthy node shows the full picture.

```sql
SELECT chain_id, instance, sid, wait_event_text, in_wait_secs,
       blocker_instance, blocker_sid, blocker_osid, num_waiters
FROM   v$wait_chains
WHERE  blocker_is_valid = 'TRUE'
ORDER  BY num_waiters DESC;
```

If `GV$` queries themselves hang, the sick instance is not answering the parallel query that gathers its rows. Query the local `V$` views on a healthy node instead; they still show local sessions waiting on the sick instance.

## Step 2: check the host and LMS before the database

A RAC instance depends on a few background processes that serve other instances, above all the **LMS** processes (Global Cache Service), which ship blocks to other instances, and **LMD** (Global Enqueue Service daemon), which handles lock requests. If they cannot get CPU, the instance stops answering the cluster even though nothing inside it is "hung" in the usual sense.

On the sick node:

```text
$ uptime
$ vmstat 5 5
$ ps -eo pid,stat,pcpu,etime,cmd | grep -E 'ora_(lms|lmd|lmon|lck|dia)' | grep -v grep
```

What to look for:

- **Load far above the core count, or swapping** (`si` and `so` non-zero in `vmstat`). Memory pressure on one node is a classic cause: a large batch or a runaway process pushes the SGA or the LMS processes into swap, and the node stops serving blocks.
- **LMS processes not on CPU when they should be, or in state `D`.** LMS normally runs at a raised scheduling priority. A host misconfiguration or a CPU-hungry process at a higher priority starves it.
- **A storage or network path that has stopped.** Server processes in state `D` across the board point below the database.

Check the cluster software too:

```text
$ crsctl check cluster -all
$ crsctl stat res -t
$ srvctl status database -db PROD -verbose
```

## Step 3: collect HANGANALYZE across the cluster

From a SYSDBA session on any instance, the `-g all` option runs the command on every instance. Each instance's diagnostic process writes its part to its own trace file.

```text
SQL> oradebug setmypid
SQL> oradebug unlimit
SQL> oradebug -g all hanganalyze 3
-- wait about a minute
SQL> oradebug -g all hanganalyze 3
```

Look for the output in the trace directory of each instance, in the diagnostic process trace files (names like `PROD1_dia0_*.trc` and `PROD1_diag_*.trc`), and read the chains as in Part 1. A cluster-wide chain shows sessions on several instances with `instance:` lines that differ; the head of the chain is what matters.

If the sick instance does not respond to the cluster-wide request at all, connect to it directly with `sqlplus -prelim / as sysdba` and run `oradebug hanganalyze 3` locally, as in Part 1. Take a systemstate dump there too before you change anything:

```text
SQL> oradebug setmypid
SQL> oradebug unlimit
SQL> oradebug dump systemstate 258
```

## Step 4: know what the cluster will do on its own

RAC is not waiting passively while you diagnose. Two mechanisms act on their own.

**Blocker Resolver** (called Hang Manager before Oracle AI Database 26ai; the `DBMS_HANG_MANAGER` package is deprecated in 26ai in favor of `DBMS_BLOCKER_RESOLVER`) runs inside the database as a task of the DIA0 process. It detects sessions waiting on resources held by others, waits a threshold to confirm the delay, picks the blocker, and resolves it: first by terminating the blocking session, then its process if that fails. On RAC its resolution is on by default, and its default resolution scope (`INSTANCE`) allows it to terminate an instance in specific cases. So if you see sessions disappearing or an instance going down "by itself" during a hang, check the alert log and the DIA0 trace files before assuming a crash.

Its settings are changed only as SYS, with the one `SET` procedure:

```sql
-- Only session and process termination, never an instance
EXEC DBMS_BLOCKER_RESOLVER.SET('resolution scope', 'PROCESS');

-- Detect and resolve faster (intervals halved)
EXEC DBMS_BLOCKER_RESOLVER.SET('sensitivity', 'HIGH');
```

Change these only as a deliberate decision for the whole estate, not in the middle of an incident.

**Instance eviction.** If an instance stops responding to cluster messages or stops updating its heartbeat in the control file, the other instances remove it from the cluster. The evicted instance terminates with **ORA-29740** ("evicted by instance number ..."). Oracle's advice for that error is to read the trace files of the *surviving* instances, which say why they evicted it; LMON's trace on each survivor is the place to start. Separately, Oracle Clusterware can evict a whole node when the node misses its network or voting disk heartbeat; that leaves evidence in the Clusterware logs rather than the database alert log.

Eviction often ends the hang for the other instances: once the sick instance is gone, its locks are recovered and the survivors carry on. That is by design. Your job is to make sure the cause is understood so it does not happen again tomorrow.

## Step 5: take the sick instance out of service

If the instance will not recover and you have the evidence, you do not need to stop the whole database.

**Move the work first.** Relocate services to healthy instances so new connections go there. Existing sessions on the sick instance stay where they are.

```text
$ srvctl relocate service -db PROD -service OLTP -oldinst PROD2 -newinst PROD1
$ srvctl status service -db PROD
```

**Kill the blocker if it is a user session.** You can do it from a healthy instance by naming the instance:

```sql
ALTER SYSTEM KILL SESSION '1203,5511,@2' IMMEDIATE;
```

**Stop the instance.** If the head of the chain is a background process, the host is starved, or the instance does not respond to anything, stop that instance with `abort`. The surviving instances perform instance recovery for it and keep the database open.

```text
$ srvctl stop instance -db PROD -instance PROD2 -stopoption abort
```

Then fix the host (memory, CPU, storage path) before starting it again with `srvctl start instance`. Starting it into the same conditions brings the same hang back.

## Patterns that cause a single-instance hang in RAC

| What you find | Likely cause |
|---|---|
| Node swapping, LMS slow or in state `D` | Memory pressure on one node; huge pages misconfigured; a non-database process eating memory |
| Chains on all instances end on one session on the sick node | An ordinary blocker (idle transaction, DDL) that happens to live there; treat as in Part 1 |
| Head of chain is LGWR on the sick node waiting on writes | Storage path from that node only; compare `log file parallel write` times across nodes |
| `gc ... lost` events and retries from or to one node | Network problem on that node's private interconnect interface |
| Instance evicted with ORA-29740 | Survivors' LMON traces say why; usually a node that could not respond in time |

## Summary

- Diagnose from a healthy instance with `GV$SESSION`, `FINAL_BLOCKING_INSTANCE` and `V$WAIT_CHAINS`.
- Check the host and the LMS and LMD processes on the sick node before blaming SQL.
- Collect `oradebug -g all hanganalyze 3` twice, and a local systemstate dump on the sick instance if it does not answer.
- Blocker Resolver may kill sessions or an instance by itself; read the DIA0 traces and alert log before calling it a crash.
- Relocate services, then stop just the sick instance with `srvctl stop instance ... -stopoption abort` if it will not recover.

Next, Part 3 covers the harder case: the whole RAC database hangs on every instance at once.

Sources: [DBMS_BLOCKER_RESOLVER](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/blocker-resolver.html) · [Blocker Resolver architecture](https://docs.oracle.com/en/database/oracle/oracle-database/26/atnms/hang-manager-arch.html) · [Troubleshooting Oracle RAC](https://docs.oracle.com/en/database/oracle/oracle-database/26/racad/troubleshooting-oracle-rac.html) · [V$WAIT_CHAINS](https://docs.oracle.com/en/database/oracle/oracle-database/18/refrn/V-WAIT_CHAINS.html) · [ORA-29740](https://docs.oracle.com/en/error-help/db/ora-29740) · [Descriptions of wait events](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/descriptions-of-wait-events.html)
