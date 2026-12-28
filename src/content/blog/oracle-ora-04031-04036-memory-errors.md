---
title: 'ORA-04031 and ORA-04036: Oracle memory errors in production'
description: 'Part 6 of Production DB troubleshooting: Oracle. Read the ORA-04031 message to know which pool failed, find what filled it with V$SGASTAT and the resize history, fix literal SQL and pool sizing, and handle ORA-04036 when sessions push PGA memory past PGA_AGGREGATE_LIMIT.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'observability']
---

Memory errors look alarming and are often misread. The session that gets ORA-04031 is usually not the cause: it is just the one that asked for memory at the wrong moment. The cause is whatever filled the pool, and finding it takes reading the error properly and looking at how memory has moved over the last hours.

This part covers the two errors that matter most in production: **ORA-04031** (shared memory, in the SGA) and **ORA-04036** (private memory, in the PGA, past `PGA_AGGREGATE_LIMIT`).

## ORA-04031: read the message first

The error names what was requested and where:

```text
ORA-04031: unable to allocate 4160 bytes of shared memory ("shared pool","SELECT ORDER_ID, STATUS FROM...","sga heap(1,0)","kglsim object batch")
```

| Part | Example | Tells you |
|---|---|---|
| Bytes | `4160` | How big the failed request was. Small requests failing means the pool is truly full or fragmented, not that one request was huge. |
| Pool | `"shared pool"` | Which pool: `shared pool`, `large pool`, `streams pool`, `java pool`. |
| Object | `"SELECT ORDER_ID..."` | What was being loaded. Often just the victim. |
| Heap | `"sga heap(1,0)"` | The subpool. The shared pool is split into several subpools on larger systems. |
| Allocation | `"kglsim object batch"` | The internal type of memory. Support uses it to match known problems. |

When a background process hits ORA-04031, the alert log has an entry and a trace file. When a user process hits it, the alert log may show nothing at all, so application errors are sometimes the first sign. Oracle's own guidance is to treat the failing process as the victim and find the cause elsewhere.

What happens next depends on the pool. A shared pool that cannot allocate means hard parses fail, and sessions start queueing on library cache and mutex waits. On a busy system that looks exactly like a hang ([Part 1](/blog/oracle-database-hang-hanganalyze/)).

## Step 1: what is in the shared pool now?

```sql
SELECT pool, name, ROUND(bytes / 1024/1024) AS mb
FROM   v$sgastat
WHERE  pool = 'shared pool'
ORDER  BY bytes DESC
FETCH FIRST 15 ROWS ONLY;
```

Look for one component that is far larger than it should be. `free memory` near zero is expected on a healthy system, because Oracle keeps the shared pool full of reusable objects. What matters is a single component that has grown out of proportion, such as `SQLA` (SQL areas) or `KGLH0` (library cache objects) growing because of literal SQL, or an unfamiliar component growing hour after hour, which suggests a leak.

The reserved area is set aside for large allocations. If it is failing, its failure counters show it:

```sql
SELECT free_space, request_misses, request_failures, last_failure_size
FROM   v$shared_pool_reserved;
```

## Step 2: has automatic memory management been shrinking it?

With `SGA_TARGET` set, Oracle moves memory between the buffer cache and the shared pool as the workload changes. A night of batch reads can grow the buffer cache at the shared pool's expense, and the morning's OLTP load then finds a shared pool too small for its SQL.

```sql
SELECT start_time, component, oper_type, oper_mode,
       ROUND(initial_size / 1024/1024) AS from_mb,
       ROUND(final_size   / 1024/1024) AS to_mb,
       status
FROM   v$sga_resize_ops
WHERE  start_time > SYSDATE - 1
ORDER  BY start_time;
```

Many `SHRINK` operations on the shared pool before the errors started point to this. The fix is a floor: setting `SHARED_POOL_SIZE` while `SGA_TARGET` is in use makes that value the minimum the shared pool can shrink to.

```sql
ALTER SYSTEM SET shared_pool_size = 6G SCOPE = BOTH;
```

## Step 3: literal SQL, the usual cause

The most common reason for a shared pool to fill and fragment is an application that sends the same statement thousands of times with literal values instead of bind variables: `WHERE order_id = 881204`, `WHERE order_id = 881205`, and so on. Each is a separate cursor, hard parsed and cached, and none is ever reused.

Find them by grouping statements that differ only in their literals:

```sql
SELECT force_matching_signature,
       COUNT(*)              AS cursors,
       MIN(sql_id)           AS example_sql_id,
       MIN(SUBSTR(sql_text, 1, 80)) AS example_text
FROM   v$sql
WHERE  force_matching_signature <> 0
GROUP  BY force_matching_signature
HAVING COUNT(*) > 100
ORDER  BY cursors DESC
FETCH FIRST 10 ROWS ONLY;
```

A signature with thousands of cursors is the culprit. The real fix is in the application: use bind variables. As a stopgap while that happens, `CURSOR_SHARING = FORCE` makes the database replace literals with binds. It can change execution plans for statements that relied on literal values, so set it for the affected application's sessions (through a logon trigger or the service) rather than system-wide if you can.

Other causes worth checking:

- **Many child cursors for one SQL_ID.** `V$SQL_SHARED_CURSOR` says why each child could not share the existing one, such as bind length mismatches or different optimizer settings.
- **Large PL/SQL packages loaded and aged out repeatedly.** `DBMS_SHARED_POOL.KEEP` pins a package so it is not aged out.
- **A pool sized for yesterday's workload.** New applications or a new release add SQL; the pool may simply need to be bigger.
- **A bug or leak**, where one component keeps growing regardless of the workload. Collect evidence and open a service request.

## Step 4: emergency relief

If the database is unusable right now:

```sql
ALTER SYSTEM FLUSH SHARED_POOL;
```

This frees cached SQL and PL/SQL that is not currently executing, and often brings back a database stuck on ORA-04031 within seconds. It is not free: every statement must be hard parsed again, so expect a burst of CPU and library cache contention immediately afterwards. Treat it as relief while you fix the cause, not as a scheduled job. In RAC it affects only the instance where you run it.

For a proper diagnosis, Autonomous Health Framework has a ready-made collection for this error that Oracle Support's ORA-04031 troubleshooting tool can analyze:

```text
$ tfactl diagcollect -srdc ora4031
```

## ORA-04036: sessions past the PGA limit

Private memory (PGA) is per process: sort areas, hash join areas, PL/SQL collections, cursor state. `PGA_AGGREGATE_TARGET` is a target the database tries to meet for tunable work areas. `PGA_AGGREGATE_LIMIT` is a hard limit on the total. When the instance goes over it:

```text
ORA-04036: PGA memory used by the instance or PDB exceeds PGA_AGGREGATE_LIMIT
```

The database first terminates the **calls** of the sessions using the most untunable memory, then terminates those **sessions** if usage is still over the limit. SYS processes and most background processes are exempt. So ORA-04036 is the database protecting the host from running out of memory, and the sessions that got it are usually the ones causing it.

By default the limit is 200% of `PGA_AGGREGATE_TARGET` (with minimums based on `PROCESSES`), or `MEMORY_MAX_TARGET` if `MEMORY_TARGET` is used. Setting it to 0 removes the limit, which trades this error for the risk of the host swapping or the OS killing processes, a much worse outcome.

Find who is using the memory:

```sql
SELECT s.sid, s.serial#, s.username, s.program, s.sql_id,
       ROUND(p.pga_used_mem  / 1024/1024) AS pga_used_mb,
       ROUND(p.pga_alloc_mem / 1024/1024) AS pga_alloc_mb,
       ROUND(p.pga_max_mem   / 1024/1024) AS pga_max_mb
FROM   v$process p
JOIN   v$session s ON s.paddr = p.addr
ORDER  BY p.pga_alloc_mem DESC
FETCH FIRST 10 ROWS ONLY;
```

And what kind of memory it is, for the top process:

```sql
SELECT category, ROUND(allocated / 1024/1024) AS alloc_mb,
       ROUND(used / 1024/1024) AS used_mb
FROM   v$process_memory
WHERE  pid = :oracle_pid
ORDER  BY allocated DESC;
```

| Category is large | Usual cause |
|---|---|
| `PL/SQL` | A collection loaded without a limit, such as `BULK COLLECT` into an array with no `LIMIT` clause over millions of rows |
| `SQL` | Large sort or hash work areas, often from a bad plan with a huge estimate error |
| `Other` | Many open cursors, large session state, or a leak |

`V$PGASTAT` shows the instance-wide picture over time: compare `total PGA allocated` with the target and limit, and watch `over allocation count`, which counts how often the target could not be met.

The fixes follow from the cause: put a `LIMIT` on bulk collects and process in batches, fix the plan that sorts or hashes far more rows than it should, and size `PGA_AGGREGATE_TARGET` and the limit for the real workload, with the host's physical memory in mind.

A related error, **ORA-04030**, means a process could not get more memory from the operating system at all. It points at OS limits (ulimits, available memory) rather than at Oracle's own parameters.

## Summary

- Read ORA-04031 for the pool and size; the failing session is usually the victim.
- Look at `V$SGASTAT` for an outsized component and `V$SGA_RESIZE_OPS` for automatic shrinks; set `SHARED_POOL_SIZE` as a floor.
- Literal SQL is the most common cause; group `V$SQL` by `FORCE_MATCHING_SIGNATURE` to find it.
- `FLUSH SHARED_POOL` is emergency relief, not a fix.
- ORA-04036 means the PGA limit is protecting the host; find the top PGA users in `V$PROCESS` and `V$PROCESS_MEMORY`.

Next, Part 7 covers two errors that wreck long jobs: ORA-01555 "snapshot too old" and ORA-01652 "unable to extend temp segment".

Sources: [ORA-04031](https://docs.oracle.com/error-help/db/ora-04031/) · [ORA-04036](https://docs.oracle.com/error-help/db/ora-04036) · [PGA_AGGREGATE_LIMIT](https://docs.oracle.com/en/database/oracle/oracle-database/21/refrn/PGA_AGGREGATE_LIMIT.html) · [Resolving ORA-04031 with Autonomous Health Framework](https://docs.oracle.com/en/engineered-systems/health-diagnostics/autonomous-health-framework/ahfug/ora-04031.html) · [ALTER SYSTEM](https://docs.oracle.com/en/database/oracle/oracle-database/23/sqlrf/ALTER-SYSTEM.html) · [Database memory allocation](https://docs.oracle.com/en/database/oracle/oracle-database/23/tgdba/database-memory-allocation.html)
