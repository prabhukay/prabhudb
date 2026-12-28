---
title: 'A runaway Oracle session eating CPU: from the OS process to the SQL and the fix'
description: 'Part 8 of Production DB troubleshooting: Oracle. The host is pegged and top shows oracle processes at 100%. Map the OS process ID to its session and SQL, tell one bad statement from a whole-workload problem, check for a plan change, and stop it with CANCEL SQL, a fixed plan or Resource Manager instead of a reboot.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'sql-tuning']
---

The host monitoring alert says CPU at 100%. Response times are climbing, and `top` shows a handful of `oracle` processes, each using a full core. This is one of the most common production incidents, and one of the most fixable, because the OS gives you an exact process ID to start from.

The question to answer first is whether you have **one bad thing** (a statement, a job, a session) or **too much of everything** (a workload that has outgrown the host). The tools are the same; the fixes are very different.

## Step 1: start from the OS

```text
$ top -c -o %CPU
$ ps -eo pid,pcpu,etime,stat,cmd --sort=-pcpu | head -15
```

Note the PIDs of the busiest processes and what kind they are:

- `oracle<SID> (LOCAL=NO)`: a dedicated server process for a client session. The usual suspect.
- `ora_p0nn_<SID>`: a parallel execution server working for some query coordinator.
- `ora_j0nn_<SID>`: a scheduler job.
- `ora_<name>_<SID>` for other background processes: LMS, DBWn, LGWR and the like. High CPU here has a different meaning, covered in step 5.

Check the load average against the core count, too. Eight sessions at 100% on a 64-core host is a problem for those eight sessions' users. Sixty-four of them is a problem for everyone.

## Step 2: map the process to the session and the SQL

`V$PROCESS.SPID` is the OS process ID; `V$SESSION.PADDR` joins to `V$PROCESS.ADDR`:

```sql
SELECT p.spid AS os_pid, s.sid, s.serial#, s.username, s.status,
       s.program, s.module, s.action, s.machine,
       s.sql_id, s.sql_child_number, s.sql_exec_start,
       s.last_call_et,
       ROUND(p.cpu_used / 1e6) AS process_cpu_s
FROM   v$process p
JOIN   v$session s ON s.paddr = p.addr
WHERE  p.spid IN ('30512', '30777', '31102');
```

If the instance runs in multithreaded mode (`THREADED_EXECUTION = TRUE`), several database processes share one OS process. `SPID` is then not unique; use the thread ID from `top -H` and match it to `V$PROCESS.STID`.

For a parallel execution server, the session you care about is its coordinator:

```sql
SELECT px.sid AS px_sid, px.qcsid AS coordinator_sid, px.degree, px.req_degree
FROM   v$px_session px
WHERE  px.sid = :px_server_sid;
```

## Step 3: one statement, or everything?

Rank what is on CPU across the whole instance right now:

```sql
SELECT sql_id, COUNT(*) AS sessions_on_cpu
FROM   v$session
WHERE  status = 'ACTIVE' AND type = 'USER' AND state <> 'WAITING'
GROUP  BY sql_id
ORDER  BY sessions_on_cpu DESC
FETCH FIRST 10 ROWS ONLY;
```

Remember that a session whose `STATE` is not `WAITING` is on CPU, whatever the `EVENT` column says (it shows the last wait). With the Diagnostics Pack, ASH gives the same ranking over the last 15 minutes, which is steadier than one snapshot:

```sql
SELECT sql_id, sql_plan_hash_value, COUNT(*) AS cpu_samples
FROM   v$active_session_history
WHERE  sample_time > SYSTIMESTAMP - INTERVAL '15' MINUTE
AND    session_state = 'ON CPU'
GROUP  BY sql_id, sql_plan_hash_value
ORDER  BY cpu_samples DESC
FETCH FIRST 10 ROWS ONLY;
```

One or two SQL IDs dominating: you have a bad statement. A long flat list: the workload is spread out, and the host may simply be undersized for today's load, or something upstream (a retry storm, a new feature) is sending far more calls than usual. Compare executions per minute with yesterday's in AWR.

## Step 4: why is this statement suddenly expensive?

The most common answer by far is **a new execution plan**. Look at the statement's plans and their per-execution cost:

```sql
SELECT child_number, plan_hash_value, executions,
       ROUND(cpu_time     / NULLIF(executions, 0) / 1e3) AS cpu_ms_per_exec,
       ROUND(buffer_gets  / NULLIF(executions, 0))       AS gets_per_exec,
       ROUND(rows_processed / NULLIF(executions, 0))     AS rows_per_exec,
       last_load_time
FROM   v$sql
WHERE  sql_id = :sql_id
ORDER  BY last_load_time;
```

And what it used to do, from AWR:

```sql
SELECT snap_id, plan_hash_value,
       executions_delta AS execs,
       ROUND(cpu_time_delta / NULLIF(executions_delta, 0) / 1e3) AS cpu_ms_per_exec,
       ROUND(buffer_gets_delta / NULLIF(executions_delta, 0))    AS gets_per_exec
FROM   dba_hist_sqlstat
WHERE  sql_id = :sql_id
ORDER  BY snap_id DESC
FETCH FIRST 30 ROWS ONLY;
```

A new `PLAN_HASH_VALUE` with ten or a hundred times the buffer gets per execution is the answer. Common triggers: statistics gathered the night before, a new index, a bind value peeked at hard parse that is unrepresentative, or an upgrade. The [Oracle performance series](/series/oracle-performance/) covers how to read the plan and why the estimates went wrong.

Other causes that show up as CPU:

- **The same plan, but far more executions.** A loop in application code, a retry storm, or a cache in front of the database that stopped working.
- **Logical I/O on a hot block.** Many sessions reading the same few blocks spin on latches and mutexes; CPU is high and throughput is low.
- **Parallel query at a high degree** on a busy OLTP host.

## Step 5: stop it without a restart

From least to most disruptive:

**Cancel the statement, keep the session.** The session gets an error for that call and stays connected, which is kinder to connection pools than a kill. Passing the SQL ID makes sure you cancel the statement you meant to, not the next one the session runs:

```sql
ALTER SYSTEM CANCEL SQL '845, 20417, @1, 9xk2m4hb1wqpz';
```

**Kill the session**, if it will just resubmit, or if it is a batch job that has to stop:

```sql
ALTER SYSTEM KILL SESSION '845,20417' IMMEDIATE;
```

**Put back the good plan.** If the plan changed and the old one is still in the cursor cache or AWR, a SQL plan baseline fixes the statement for every session, without a code change. From the cursor cache:

```sql
DECLARE
  n PLS_INTEGER;
BEGIN
  n := DBMS_SPM.LOAD_PLANS_FROM_CURSOR_CACHE(
         sql_id          => '9xk2m4hb1wqpz',
         plan_hash_value => 1838229974);
  DBMS_OUTPUT.PUT_LINE(n || ' plan(s) loaded');
END;
/
```

The statement uses the baseline the next time it is hard parsed. If the cursor with the bad plan is still being reused, purge it from the shared pool so the next execution parses again, and cancel executions that are already running with the bad plan:

```sql
SELECT address || ',' || hash_value AS name FROM v$sqlarea WHERE sql_id = '9xk2m4hb1wqpz';
EXEC DBMS_SHARED_POOL.PURGE('000000085FD77CF0,808321886', 'C');
```

If the good plan is no longer in the cursor cache, `DBMS_SPM.LOAD_PLANS_FROM_AWR` loads it from the AWR history instead.

**Contain it with Resource Manager.** For workloads that will keep coming back, such as ad hoc reporting, a Resource Manager plan can cap a consumer group's CPU share or cancel calls that run past a CPU or elapsed time threshold. That turns "one report took the host down" into "one report was cancelled after 10 minutes".

**High CPU in a background process** is a different investigation. LMS near 100% on a RAC node usually reflects heavy Cache Fusion traffic, which points back at the SQL causing it ([Part 2](/blog/oracle-rac-instance-hang/)). DBWn or LGWR high on CPU is unusual and worth a service request with the evidence. Never kill a background process to "free CPU": it terminates the instance.

## After the incident

- Keep the SQL ID, both plan hash values, and an AWR or ASH report covering the incident.
- If you loaded a baseline, the root cause is still there. Fix the statistics, index or bind problem, then decide whether to keep the baseline.
- If the workload simply outgrew the host, that is a capacity conversation, and the AWR history of DB CPU per hour is the evidence to bring to it.

## Summary

- Start from `top`, map `SPID` to the session through `V$PROCESS.ADDR` and `V$SESSION.PADDR`, and identify the SQL.
- Decide whether one statement or the whole workload is the problem by ranking SQL on CPU in `V$SESSION` or ASH.
- A new plan is the usual cause; compare `V$SQL` with `DBA_HIST_SQLSTAT` per execution.
- `ALTER SYSTEM CANCEL SQL` stops the statement and keeps the session; a SQL plan baseline brings back the good plan for everyone.
- Resource Manager keeps the next runaway report from taking the host with it.

Next, Part 9 covers the incident that stops new connections: running out of sessions or processes during a connection storm.

Sources: [V$PROCESS](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-PROCESS.html) · [V$SESSION](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-SESSION.html) · [ALTER SYSTEM](https://docs.oracle.com/en/database/oracle/oracle-database/23/sqlrf/ALTER-SYSTEM.html) · [THREADED_EXECUTION](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/THREADED_EXECUTION.html) · [DBMS_SPM](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_SPM.html) · [DBMS_RESOURCE_MANAGER](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_RESOURCE_MANAGER.html) · [Licensing information](https://docs.oracle.com/en/database/oracle/oracle-database/26/dblic/Licensing-Information.html)
