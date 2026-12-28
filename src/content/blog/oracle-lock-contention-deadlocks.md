---
title: 'Oracle lock contention and deadlocks: TX row locks, TM locks and ORA-00060'
description: 'Part 4 of Production DB troubleshooting: Oracle. The lock problems that cause most production hangs: find the row a session is waiting for, decode the enqueue and its mode, catch unindexed foreign keys before they lock whole tables, read a deadlock trace, and fix the application pattern behind each one.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'sql-tuning']
---

Oracle never blocks readers, and writers only block writers that want the same row. That design means most lock problems in production are not the database's fault: they come from how the application uses transactions. They are still the DBA's incident, though, because the symptom is a queue of sessions and an application that has stopped.

[Part 1](/blog/oracle-database-hang-hanganalyze/) showed how to find the head of a blocking chain. This part is about what to do once the chain turns out to be a lock: which lock, on which row or table, why, and how to stop it coming back.

## The three lock waits you will see

| Wait event | What it means |
|---|---|
| `enq: TX - row lock contention` | Waiting for another transaction to commit or roll back: usually the same row, sometimes a unique key value or a bitmap index entry |
| `enq: TM - contention` | Waiting for a table-level lock. In practice, nearly always an unindexed foreign key or explicit DDL or `LOCK TABLE` |
| `enq: TX - index contention` | Waiting for another transaction's index block split to finish; a hot right-hand index, not a lock on your row |

## Step 1: who is blocked, by whom, and for how long

```sql
SELECT s.sid, s.serial#, s.username, s.event,
       ROUND(s.wait_time_micro / 1e6) AS wait_s,
       s.blocking_session, s.final_blocking_session,
       s.sql_id, s.row_wait_obj#
FROM   v$session s
WHERE  s.blocking_session_status = 'VALID'
ORDER  BY s.wait_time_micro DESC;
```

In RAC, use `GV$SESSION` and the `BLOCKING_INSTANCE` and `FINAL_BLOCKING_INSTANCE` columns; a blocker can be on another instance.

## Step 2: decode the enqueue and the mode

For enqueue waits, `P1` holds the lock type and the requested mode. Decoding it tells you whether you are looking at an ordinary row lock or something else:

```sql
SELECT sid, event,
       CHR(BITAND(p1, -16777216) / 16777215) ||
       CHR(BITAND(p1, 16711680) / 65535)    AS lock_type,
       BITAND(p1, 65535)                    AS mode_requested
FROM   v$session
WHERE  event LIKE 'enq:%'
AND    state = 'WAITING';
```

For `TX` waits:

- **Mode 6 (exclusive)** is the normal row lock: someone else changed the row and has not committed.
- **Mode 4 (share)** is different, and the row-level columns will not help. It means one of: two sessions inserting the same value into a unique or primary key, a bitmap index entry shared by many rows, or no free transaction slot (ITL) in the block because too many transactions are changing rows in the same block at once.

For `TM` waits, mode 4 or 5 requested on a child table during a parent `DELETE` or primary key `UPDATE` is the signature of an unindexed foreign key (step 4).

## Step 3: find the exact row

For an ordinary mode 6 row lock, `V$SESSION` records the object, file, block and row the waiting session wants. With them you can build the ROWID and read the row:

```sql
SELECT o.owner, o.object_name,
       DBMS_ROWID.ROWID_CREATE(1, o.data_object_id,
                               s.row_wait_file#, s.row_wait_block#,
                               s.row_wait_row#) AS locked_rowid
FROM   v$session s
JOIN   dba_objects o ON o.object_id = s.row_wait_obj#
WHERE  s.sid = :waiting_sid
AND    s.row_wait_obj# <> -1;
```

```sql
SELECT * FROM app.orders WHERE ROWID = :locked_rowid;
```

These columns are only valid while the session is waiting for another transaction and `ROW_WAIT_OBJ#` is not -1. `ROW_WAIT_FILE#` is an absolute file number; in a database where relative and absolute file numbers differ, look up the relative one in `DBA_DATA_FILES` first.

Knowing the row turns a vague "locks" complaint into something the application team can act on: "every session is waiting for order 881204, which session 1203 updated 24 minutes ago from the reconciliation job and never committed".

## Step 4: unindexed foreign keys

When you delete a parent row or update its primary key, Oracle must make sure no child row references it. If the foreign key column on the child table has an index, Oracle checks the index. If it does not, Oracle takes a table-level lock on the child table for the duration of the statement, and that lock conflicts with every other session changing the child table. On a busy order lines table, one `DELETE FROM orders` can stop every insert into `order_lines`.

This query lists foreign keys whose leading column has no index starting with it. It is deliberately simple and checks only the first column; a multi-column foreign key needs an index whose leading columns match all of its columns.

```sql
SELECT c.owner, c.table_name, c.constraint_name, cc.column_name
FROM   dba_constraints c
JOIN   dba_cons_columns cc
       ON cc.owner = c.owner AND cc.constraint_name = c.constraint_name
      AND cc.position = 1
WHERE  c.constraint_type = 'R'
AND    c.owner NOT IN ('SYS', 'SYSTEM')
AND    NOT EXISTS (
         SELECT 1
         FROM   dba_ind_columns ic
         WHERE  ic.table_owner     = c.owner
         AND    ic.table_name      = c.table_name
         AND    ic.column_name     = cc.column_name
         AND    ic.column_position = 1)
ORDER  BY c.owner, c.table_name;
```

Index the foreign key column when the parent's key is ever deleted or updated while the child table is busy. A foreign key on a lookup table whose rows never change does not need one.

## Step 5: deadlocks and ORA-00060

A deadlock is a cycle: A waits for B and B waits for A. Unlike a chain, a cycle never resolves by itself, so Oracle detects it, usually within a few seconds, and breaks it by rolling back the **statement** (not the whole transaction) of one session, which gets:

```text
ORA-00060: deadlock detected while waiting for resource
```

The other session carries on. The application that got the error still holds its earlier locks; if it does not roll back or retry sensibly, it may simply block the other session again.

Oracle also writes a trace file and an alert log entry pointing to it. The trace's **deadlock graph** is the part to read:

```text
Deadlock graph:
                                          ------------Blocker(s)-----------  ------------Waiter(s)------------
Resource Name                             process session holds waits serial  process session holds waits serial
TX-0009001F-0000A2B4-00000000-00000000        41     312     X        48211      57     845           X  20417
TX-000A0015-00009C71-00000000-00000000        57     845     X        20417      41     312           X  48211
```

Two `TX` resources, each held in `X` by one session and wanted in `X` by the other: a classic application deadlock. Two sessions update the same two rows in opposite orders. Below the graph, the trace shows the SQL each session was running and the rows they wanted.

How to read the common shapes:

| Graph shows | Cause | Fix |
|---|---|---|
| `TX` resources, holds `X`, waits `X` | Rows updated in different orders by different code paths | Always lock rows in the same order (for example, by primary key) |
| `TM` resources, holds `SX`, waits `SSX` or `S` | Unindexed foreign key | Index the foreign key column (step 4) |
| `TX` with waits in `S` mode | Unique key collision, bitmap index, or ITL shortage | Avoid bitmap indexes on OLTP tables; look at concurrent inserts of the same key; raise `INITRANS` for very hot blocks |

In RAC, a deadlock across instances is detected by the global enqueue service, and the alert log refers to a global enqueue deadlock with the trace written on the instance that detected it.

## Step 6: fix the pattern, not just the incident

Killing the blocker ends today's incident. These stop the next one:

- **Keep transactions short.** Do not hold row locks across user think time, remote calls or file transfers. The idle blocker waiting on `SQL*Net message from client` is almost always a transaction that spans something outside the database.
- **Wait with a limit.** `SELECT ... FOR UPDATE WAIT 5` raises an error after five seconds instead of waiting forever, and `FOR UPDATE SKIP LOCKED` lets queue-style workers take the next free row.
- **Limit idle blockers automatically.** The `MAX_IDLE_BLOCKER_TIME` initialization parameter terminates a session that has been idle for more than the given number of minutes while holding resources other sessions need, such as a lock. It defaults to 0 (no limit), can be changed with `ALTER SYSTEM`, and does not apply to SYS sessions. Resource Manager plan directives offer the same control per consumer group. Agree the limit with the application owners first; their uncommitted work will roll back.

```sql
ALTER SYSTEM SET max_idle_blocker_time = 15 SCOPE = BOTH;
```
- **Make DDL give up.** `ALTER SESSION SET ddl_lock_timeout = 30` in the session running DDL makes it wait at most 30 seconds for a lock and then fail, instead of queueing in front of everyone.
- **Index foreign keys** on child tables whose parents change.

## Summary

- `enq: TX - row lock contention` in mode 6 is a row lock; in mode 4 it is a unique key, bitmap index or ITL problem.
- Build the locked ROWID from `ROW_WAIT_OBJ#`, `ROW_WAIT_FILE#`, `ROW_WAIT_BLOCK#` and `ROW_WAIT_ROW#` to name the exact row.
- `enq: TM - contention` during parent deletes or key updates means an unindexed foreign key.
- ORA-00060 rolls back one statement; read the deadlock graph in the trace to tell application ordering from foreign keys.
- Prevent repeats with short transactions, `FOR UPDATE WAIT`, `ddl_lock_timeout`, indexed foreign keys and an idle-blocker limit.

Next, Part 5 covers the cause of the most sudden hangs: an archiver that cannot write because the recovery area is full.

Sources: [V$SESSION](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-SESSION.html) · [Descriptions of wait events](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/descriptions-of-wait-events.html) · [ALTER SYSTEM](https://docs.oracle.com/en/database/oracle/oracle-database/23/sqlrf/ALTER-SYSTEM.html) · [Data concurrency and consistency](https://docs.oracle.com/en/database/oracle/oracle-database/19/cncpt/data-concurrency-and-consistency.html) · [MAX_IDLE_BLOCKER_TIME](https://docs.oracle.com/en/database/oracle/oracle-database/21/refrn/MAX_IDLE_BLOCKER_TIME.html)
