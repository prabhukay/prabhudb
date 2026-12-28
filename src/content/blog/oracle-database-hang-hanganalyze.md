---
title: 'Oracle database hang on a single instance: finding the blocker with HANGANALYZE'
description: 'Part 1 of Production DB troubleshooting: Oracle. A runbook for a database that has stopped responding: tell a hang from a slowdown, get in with a preliminary connection, run HANGANALYZE, read the wait chains, confirm with V$WAIT_CHAINS and ASH, and decide what to kill.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'observability']
---

The alert fires at 02:10: application timeouts, the connection pool is full, and `sqlplus / as sysdba` sits there without a prompt. Nobody changed anything. This is the incident this series is about: a production Oracle database that has stopped doing work, and you have minutes to find out why without making it worse.

This part covers a single-instance database. [Part 2](/blog/oracle-rac-instance-hang/) covers one hung instance in a RAC cluster, and [Part 3](/blog/oracle-rac-database-hang/) covers the whole RAC database hanging on every node.

## Hang or slowdown?

A slow database is still doing work: sessions finish, just late. A hung database has sessions that are not progressing at all, usually because they are all waiting, directly or indirectly, on one thing that will never finish by itself. The difference matters because the tools differ. For a slowdown, the [Oracle performance series](/series/oracle-performance/) applies. For a hang, you are looking for a **chain**: session A waits for B, B waits for C, and C is waiting for something that is not going to happen.

Three quick checks tell you which one you have:

- **Can new sessions log in?** If an ordinary login hangs but a SYSDBA login works, think archiver or process limits first ([Part 5](/blog/oracle-archiver-stuck-recovery-area-full/), [Part 9](/blog/oracle-sessions-processes-exhausted/)).
- **Is the alert log still moving?** `tail -f` on the alert log shows log switches, checkpoint messages and errors. A database whose log switches have stopped during business hours is not doing DML.
- **Is the host itself healthy?** Run `top` and `vmstat 5`. A host that is swapping or has a load average in the hundreds produces symptoms that look like a hang and are not one. So does a hung NFS mount or a storage path that has stopped responding: the Oracle processes sit in state `D` (uninterruptible sleep) in `ps`.

## Step 1: get in without making it worse

If `sqlplus / as sysdba` hangs, a normal login needs something the database cannot give right now, often a latch or mutex in the shared pool, or a free process slot. A **preliminary connection** attaches to the instance's shared memory without creating a normal session, so it works when ordinary logins do not:

```text
$ sqlplus -prelim / as sysdba
Prelim connection established
SQL>
```

In a preliminary connection you cannot run SQL queries. You can run `oradebug` and `SHUTDOWN ABORT`, which is exactly what you need.

If a normal SYSDBA login does work, open two sessions: one for queries and one for `oradebug`.

## Step 2: run HANGANALYZE

HANGANALYZE walks the wait graph of every session in the instance and writes the chains it finds to a trace file. It is a support utility rather than a documented SQL command, and Oracle Support asks for its output in almost every hang service request, so collecting it early saves a round trip later.

```text
SQL> oradebug setmypid
Statement processed.
SQL> oradebug unlimit
Statement processed.
SQL> oradebug hanganalyze 3
Hang Analysis in /u01/app/oracle/diag/rdbms/prod/PROD/trace/PROD_ora_31877.trc
```

Wait about a minute and run it again. One snapshot shows who is waiting; two snapshots a minute apart show whether anyone is moving. A session that is the final blocker in both runs, with the same wait and a growing wait time, is your suspect.

```text
SQL> oradebug hanganalyze 3
SQL> oradebug tracefile_name
```

What the level means:

| Level | What it adds | When to use it |
|---|---|---|
| 1 or 2 | Chains and summary only | Very large or very busy instances where even level 3 is slow |
| 3 | Process state for sessions in hang chains | The normal choice |
| 4 | Adds detail for the leaf (blocking) sessions | When Support asks for it |
| 5 | Adds detail for every session in each chain | When Support asks for it |
| 10 | Dumps every process | Almost never in production; slow and large |

`oradebug unlimit` removes the trace file size limit so the output is not cut short. On some older releases HANGANALYZE refuses to run from a preliminary connection because the session has no process state; if a normal SYSDBA login works, run it from there.

## Step 3: read the trace

Open the trace file and go straight to the section titled **Chains most likely to have caused the hang**. Each chain has a signature, which is the chain's wait events from the final blocker on the left to the waiting sessions on the right. A trimmed example:

```text
Chains most likely to have caused the hang:
 [a] Chain 1 Signature: 'SQL*Net message from client'<='enq: TX - row lock contention'
     Chain 1 Signature Hash: 0x38c48850
```

Read it from right to left: sessions are waiting on `enq: TX - row lock contention`, and the session at the head of the chain is waiting on `SQL*Net message from client`, which means it is idle and waiting for the application. That signature is the single most common cause of "the database is hung": a session took row locks, did not commit, and its client went quiet.

The detail for the chain names each session:

```text
Chain 1:
-------------------------------------------------------------------------------
    Oracle session identified by:
    {
                instance: 1 (prod.prod)
                   os id: 30512
              process id: 112, oracle@dbhost1
              session id: 845
        session serial #: 20417
    }
    is waiting for 'enq: TX - row lock contention' with wait info:
    {
                      p1: 'name|mode'=0x54580006
                      p2: 'usn<<16 | slot'=0x8001e
            time in wait: 23 min 4 sec
    }
    and is blocked by
 => Oracle session identified by:
    {
                instance: 1 (prod.prod)
                   os id: 28890
              process id: 87, oracle@dbhost1 (TNS V1-V3)
              session id: 1203
        session serial #: 5511
    }
    which is waiting for 'SQL*Net message from client' with wait info:
    {
            time in wait: 24 min 40 sec
    }
```

Everything you need to act is there: the blocker's SID, serial number and OS process ID. Some signatures you will meet, and where they lead:

| Final blocker is waiting on | Usually means | Go to |
|---|---|---|
| `SQL*Net message from client` | Idle session holding locks | This part, step 5, and [Part 4](/blog/oracle-lock-contention-deadlocks/) |
| `log file switch (archiving needed)` | The archiver cannot write | [Part 5](/blog/oracle-archiver-stuck-recovery-area-full/) |
| `log file parallel write` or `db file parallel write` with huge wait times | Storage is not completing I/O | The storage team, with the evidence |
| `library cache lock`, `library cache pin`, `cursor: pin S wait on X` | DDL, statistics gathering or a recompile on an object hundreds of sessions are using | [Part 4](/blog/oracle-lock-contention-deadlocks/) and [Part 6](/blog/oracle-ora-04031-04036-memory-errors/) |
| `row cache lock` | Dictionary contention, often a sequence with a tiny cache or tablespace space management | Step 6 |
| Nothing (the blocker is on CPU) | A runaway process holding a latch or mutex | [Part 8](/blog/oracle-runaway-session-high-cpu/) |

The trace also has a section called **State of ALL nodes** with one line per session and a state such as `LEAF` (a blocker that is not waiting on another session), `NLEAF` (waiting on another session) or `IN_HANG` (part of a cycle). It is useful when the chains section is empty or confusing.

## Step 4: confirm from SQL

If you can run SQL, two views give the same picture without reading a trace.

`V$WAIT_CHAINS` exposes the hang analysis that the database's diagnostic process maintains in the background. Each row is a waiting session, its blocker, and the chain it belongs to:

```sql
SELECT chain_id, chain_is_cycle,
       instance, sid, sess_serial#, osid,
       wait_event_text, in_wait_secs,
       blocker_instance, blocker_sid, blocker_sess_serial#, blocker_osid,
       num_waiters, chain_signature
FROM   v$wait_chains
ORDER  BY chain_id, num_waiters DESC;
```

`CHAIN_IS_CYCLE = 'TRUE'` means the chain loops back on itself. If `BLOCKER_CHAIN_ID` is set, the blocker belongs to another chain, so follow that chain to its head.

`V$SESSION` gives the final blocker directly. `FINAL_BLOCKING_SESSION` is the last session in the chain, which is the one you care about; `BLOCKING_SESSION` is only the next one up.

```sql
SELECT final_blocking_instance AS inst, final_blocking_session AS blocker_sid,
       COUNT(*)                AS sessions_waiting,
       MAX(wait_time_micro) / 1e6 AS longest_wait_s
FROM   v$session
WHERE  final_blocking_session_status = 'VALID'
GROUP  BY final_blocking_instance, final_blocking_session
ORDER  BY sessions_waiting DESC;
```

Then look at the blocker itself:

```sql
SELECT s.sid, s.serial#, s.username, s.status, s.state, s.event,
       s.sql_id, s.prev_sql_id, s.last_call_et,
       s.machine, s.program, s.module, s.action, s.logon_time,
       p.spid AS os_pid
FROM   v$session s
JOIN   v$process p ON p.addr = s.paddr
WHERE  s.sid = :blocker_sid;
```

`STATUS = 'INACTIVE'` with a large `LAST_CALL_ET` confirms an idle blocker. `PREV_SQL_ID` is the last statement it ran, often the `UPDATE` that took the lock. `MACHINE`, `PROGRAM` and `MODULE` tell you which application server and which job to call about it.

## Step 5: look back with ASH

The hang may have started long before the alert. If you have the Diagnostics Pack, Active Session History shows when the chain formed and who was at its head over time:

```sql
SELECT TRUNC(sample_time, 'MI')        AS minute,
       blocking_session, blocking_session_serial#,
       event, COUNT(*)                 AS samples
FROM   v$active_session_history
WHERE  sample_time > SYSTIMESTAMP - INTERVAL '30' MINUTE
AND    blocking_session IS NOT NULL
GROUP  BY TRUNC(sample_time, 'MI'), blocking_session,
          blocking_session_serial#, event
ORDER  BY minute, samples DESC;
```

The first minute where samples jump is when it started. Match that to deployments, batch schedules and the alert log. After the incident, `DBA_HIST_ACTIVE_SESS_HISTORY` keeps one sample in ten for the AWR retention period, so save the evidence while `V$ACTIVE_SESSION_HISTORY` still has every second.

## Step 6: other single-instance hang patterns

Not every hang is one idle session. Patterns that come up in production:

- **DDL on a hot object.** An `ALTER TABLE`, an index rebuild without `ONLINE`, or a package recompile needs an exclusive library cache lock on an object that hundreds of sessions are executing. Every new parse queues behind it, and the DDL itself queues behind running statements. The fix is to stop the DDL and run it in a quiet window. Setting `DDL_LOCK_TIMEOUT` in the DDL session stops it from waiting forever.
- **Sequence contention.** A sequence created with `NOCACHE` or a very small cache, used by many sessions inserting at once, shows up as `row cache lock` on the sequence's dictionary entry. Raise the cache: `ALTER SEQUENCE app.order_seq CACHE 1000;`.
- **The shared pool is out of memory.** Sessions pile up on mutexes and library cache events while hard parses fail with ORA-04031. See [Part 6](/blog/oracle-ora-04031-04036-memory-errors/).
- **A background process is the blocker.** When the head of the chain is LGWR, DBWn or an ARCn process, killing user sessions will not help. Find out what the background process is waiting on. LGWR waiting on `log file switch (archiving needed)` sends you to the archiver; LGWR waiting on a slow `log file parallel write` sends you to storage.

## Step 7: decide what to do

With the final blocker identified, you have three options, from least to most disruptive.

**Ask the owner to finish.** An idle blocker belongs to a person or a job. If it is a developer who left a transaction open in a SQL tool, a commit or rollback from their side releases everything with no lost work.

**Kill the blocker.** Its uncommitted work rolls back, and a large transaction can take a while to roll back, during which its locks are still held. Check how much undo it has before you decide:

```sql
SELECT s.sid, t.used_ublk AS undo_blocks, t.used_urec AS undo_records, t.start_time
FROM   v$transaction t
JOIN   v$session s ON s.taddr = t.addr
WHERE  s.sid = :blocker_sid;
```

```sql
ALTER SYSTEM KILL SESSION '1203,5511' IMMEDIATE;
```

`IMMEDIATE` returns control at once and leaves the cleanup to the database. If you cannot run SQL at all, kill the dedicated server process from the OS with `kill -9 <os_pid>`, using the OS ID from the HANGANALYZE trace. Check with `ps -fp <os_pid>` first that it is a server process (`oracle<SID> (LOCAL=NO)` or similar) and **never** a background process such as `ora_pmon_`, `ora_lgwr_`, `ora_smon_` or `ora_dbw0_`: killing one of those terminates the instance.

**Restart the instance.** If the blocker is a background process, the chain is a cycle that the database is not resolving, or the evidence points to an internal problem, a `SHUTDOWN ABORT` from the preliminary connection and a `STARTUP` is the last resort. Before you do it, collect a system state dump so the cause can still be found afterwards:

```text
SQL> oradebug setmypid
SQL> oradebug unlimit
SQL> oradebug dump systemstate 258
SQL> oradebug tracefile_name
```

Level 258 dumps every process with short stacks and is the usual request; level 266 adds more detail but can take a long time on an instance with thousands of processes. Two dumps a minute apart are better than one.

## Before you close the incident

- Keep the HANGANALYZE and systemstate traces, the alert log for the window, and an ASH report for the half hour before the hang.
- Write down the chain signature, the blocker's program and module, and what you did. The next time the same signature appears, the runbook is already written.
- Fix the cause, not the symptom: an application that leaves transactions open, DDL during business hours, a sequence cache, or an archiving destination that fills up.

## Summary

- A hang is a chain of waits ending in a session that will not move by itself. Find the head of the chain.
- If normal logins hang, `sqlplus -prelim / as sysdba` still lets you run `oradebug` and `SHUTDOWN ABORT`.
- Run `oradebug hanganalyze 3` twice, a minute apart, and read **Chains most likely to have caused the hang** from right to left.
- Confirm with `V$WAIT_CHAINS` and `FINAL_BLOCKING_SESSION` in `V$SESSION`, and use ASH to see when it started.
- Kill a user session only after checking its undo, never kill a background process, and collect a systemstate dump before any restart.

Next, Part 2 looks at the same problem in a RAC cluster when only one instance hangs and the others keep running.

Sources: [V$WAIT_CHAINS](https://docs.oracle.com/en/database/oracle/oracle-database/18/refrn/V-WAIT_CHAINS.html) · [V$SESSION](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-SESSION.html) · [Descriptions of wait events](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/descriptions-of-wait-events.html) · [ALTER SYSTEM](https://docs.oracle.com/en/database/oracle/oracle-database/23/sqlrf/ALTER-SYSTEM.html) · [Licensing information](https://docs.oracle.com/en/database/oracle/oracle-database/26/dblic/Licensing-Information.html)
