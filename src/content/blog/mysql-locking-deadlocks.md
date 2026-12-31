---
title: 'InnoDB locking and deadlocks: gap locks, metadata locks and reading the deadlock report'
description: 'Part 4 of MySQL for DBAs: InnoDB internals to replication. Record, gap and next-key locks, why a REPEATABLE READ update locks rows it never changes, and how one ALTER TABLE can queue every query behind a metadata lock. Finding the blocker with data_locks and the sys schema, lock wait timeouts, reading the deadlock report, and the application fixes.'
pubDate: 2026-12-31
tags: ['mysql', 'sql-tuning', 'troubleshooting']
---

InnoDB readers do not block writers, and writers do not block readers, thanks to the consistent reads described in [Part 1](/blog/mysql-innodb-how-it-works/). So when an application stalls on MySQL with sessions piling up, it is almost always one of three things: writers waiting for row locks, everything waiting for a metadata lock behind a DDL statement, or a deadlock storm. Each looks the same from the application ("the database is hanging") and each has a different fix.

This part shows how to tell them apart, find the session at the head of the queue, and change the code or schema so it does not happen again. Examples run on a small test server with MySQL 8.0.46, using a five-row `accounts` table (ids 10, 20, 30, 40 and 50) and the one-million-row `orders` table from [Part 2](/blog/mysql-explain-analyze-query-tuning/). The locking behaviour shown is the same in 8.4.

```sql
CREATE TABLE accounts (
  id      INT PRIMARY KEY,
  owner   VARCHAR(20)   NOT NULL,
  balance DECIMAL(10,2) NOT NULL,
  KEY ix_owner (owner)
);
INSERT INTO accounts VALUES
  (10, 'ana', 100), (20, 'ben', 200), (30, 'cy', 300), (40, 'dee', 400), (50, 'eve', 500);
```

## Record, gap and next-key locks

InnoDB locks index records, not rows in the abstract. The lock types you will see:

| Lock | What it protects | `performance_schema.data_locks.lock_mode` |
|---|---|---|
| Record lock | One index record | `X,REC_NOT_GAP` or `S,REC_NOT_GAP` |
| Gap lock | The gap before an index record; blocks inserts into it, nothing else | `X,GAP` or `S,GAP` |
| Next-key lock | A record plus the gap before it | `X` or `S` |
| Insert intention lock | A gap an `INSERT` wants to insert into | `X,GAP,INSERT_INTENTION` |
| Intention lock (table) | Marks that the transaction holds row locks; blocks only whole-table locks | `IX` or `IS` (`lock_type = TABLE`) |

Gap locks are "purely inhibitive", in the docs' words: their only purpose is to stop other transactions inserting into the gap, and two transactions can hold gap locks on the same gap. The `supremum pseudo-record` in the lock data is the gap above the highest value in the index.

The rule that causes most surprises: a locking read, `UPDATE` or `DELETE` sets locks on every index record it scans, whether or not the `WHERE` clause ends up excluding the row, because InnoDB "only knows which index ranges were scanned". Under `REPEATABLE READ`, the default, those are next-key locks, which is what prevents phantom rows. The one exception: a search for a single row through a unique index locks only that record, with no gap.

## Why a range update locks gaps

Open a transaction that updates ids between 15 and 25 (only id 20 exists), and look at its locks:

```sql
-- Session A
START TRANSACTION;
UPDATE accounts SET balance = balance + 1 WHERE id BETWEEN 15 AND 25;

-- Session B
SELECT engine_transaction_id AS trx, index_name, lock_type, lock_mode, lock_status, lock_data
FROM   performance_schema.data_locks
WHERE  object_schema = 'lab'
ORDER  BY engine_transaction_id, index_name, lock_data;
```

```
+------+------------+-----------+-----------+-------------+-----------+
| trx  | index_name | lock_type | lock_mode | lock_status | lock_data |
+------+------------+-----------+-----------+-------------+-----------+
| 2998 | NULL       | TABLE     | IX        | GRANTED     | NULL      |
| 2998 | PRIMARY    | RECORD    | X         | GRANTED     | 20        |
| 2998 | PRIMARY    | RECORD    | X,GAP     | GRANTED     | 30        |
+------+------------+-----------+-----------+-------------+-----------+
```

One row changed, and the transaction holds a next-key lock on 20 (record 20 and the gap from 10 to 20) and a gap lock before 30 (the gap from 20 to 30). With Session A still open, I tried three inserts from other sessions: id 22 and id 28 waited and failed when their 4-second session lock wait timeout ran out; id 35 went straight in. Any id from 11 to 29 would have waited.

The same update with a filter on an unindexed column is far worse. `balance` has no index, so InnoDB scans the whole clustered index and locks everything it scans:

```sql
START TRANSACTION;
UPDATE accounts SET balance = balance + 1 WHERE balance = 300;
```

| Isolation level | Locks held after updating one row |
|---|---|
| `REPEATABLE READ` | Next-key locks on 10, 20, 30, 40, 50 and the supremum: the whole table and every gap |
| `READ COMMITTED` | One record lock, `X,REC_NOT_GAP` on 30 |

On the one-million-row `orders` table, an `UPDATE ... WHERE note = 'no such note'` that matched no rows at all, in an open `REPEATABLE READ` transaction, showed this in `information_schema.innodb_trx`:

```
+-----------------+------------------+-----------------------+-------------------+
| trx_rows_locked | trx_lock_structs | trx_lock_memory_bytes | trx_rows_modified |
+-----------------+------------------+-----------------------+-------------------+
|         1007195 |             7196 |                876664 |                 0 |
+-----------------+------------------+-----------------------+-------------------+
```

Zero rows modified, more than a million rows locked, and an unrelated `UPDATE orders ... WHERE order_id = 777` from another session timed out. The docs put it plainly: with no suitable index, "every row of the table becomes locked, which in turn blocks all inserts by other users to the table."

Two ways out:

- **Index the columns that `UPDATE` and `DELETE` filter on.** Then the scan, and the locks, cover only matching index ranges. This is the most common fix for lock contention in MySQL ([Part 3](/blog/mysql-indexing-innodb/)).
- **Consider `READ COMMITTED`** for workloads that do not need repeatable reads. InnoDB then releases locks on non-matching rows after evaluating the `WHERE` clause and uses gap locks only for foreign key and duplicate key checks. It needs row-based binary logging, which is the default anyway. Change it per session or per application, after checking that nothing relies on repeatable reads within a transaction.

## Finding the blocker

When sessions are waiting on row locks, `sys.innodb_lock_waits` pairs each waiter with its blocker:

```sql
SELECT wait_age, locked_index, locked_type,
       waiting_pid,  LEFT(waiting_query, 45)  AS waiting_query,
       blocking_pid, LEFT(blocking_query, 30) AS blocking_query,
       sql_kill_blocking_query, sql_kill_blocking_connection
FROM   sys.innodb_lock_waits;
```

During the insert test above it showed:

```
+----------+--------------+-------------+-------------+------------------------------------------+--------------+----------------+-------------------------+------------------------------+
| wait_age | locked_index | locked_type | waiting_pid | waiting_query                            | blocking_pid | blocking_query | sql_kill_blocking_query | sql_kill_blocking_connection |
+----------+--------------+-------------+-------------+------------------------------------------+--------------+----------------+-------------------------+------------------------------+
| 00:00:02 | PRIMARY      | RECORD      |         123 | INSERT INTO accounts VALUES (22,'gus',0) |          121 | DO SLEEP(8)    | KILL QUERY 121          | KILL 121                     |
| 00:00:02 | PRIMARY      | RECORD      |         124 | INSERT INTO accounts VALUES (28,'hal',0) |          121 | DO SLEEP(8)    | KILL QUERY 121          | KILL 121                     |
+----------+--------------+-------------+-------------+------------------------------------------+--------------+----------------+-------------------------+------------------------------+
```

Read `blocking_query` with care. It is what the blocking session is running now, not the statement that took the lock: here, session 121 took its locks with an `UPDATE` and was then sleeping inside the open transaction. In production it is often `NULL`, because the blocker is an idle connection with an uncommitted transaction. To see what that transaction did, look at its history in the Performance Schema, if the `events_statements_history` consumer is enabled (it is by default; on the test server it kept the last 10 statements per thread):

```sql
SELECT t.processlist_id, h.event_id, LEFT(h.sql_text, 80) AS sql_text
FROM   performance_schema.threads t
JOIN   performance_schema.events_statements_history h ON h.thread_id = t.thread_id
WHERE  t.processlist_id = 121
ORDER  BY h.event_id;
```

The two kill columns are not equivalent. `KILL QUERY` stops the current statement but leaves the transaction open with its locks; only `KILL` (the connection) rolls back the transaction and releases them. For an idle blocker, `KILL QUERY` does nothing at all. Before killing anything, check `innodb_trx` for `trx_rows_modified`: a transaction with millions of changes takes a long time to roll back, and it keeps its locks while it does.

For a trend over time rather than a snapshot, these counters are cheap to collect:

```sql
SHOW GLOBAL STATUS LIKE 'Innodb_row_lock%';
SELECT name, count FROM information_schema.innodb_metrics
WHERE  name IN ('lock_deadlocks', 'lock_timeouts', 'lock_row_lock_waits');
```

## Lock wait timeouts

A session waits for a row lock for `innodb_lock_wait_timeout` seconds (default 50), then gets:

```
ERROR 1205 (HY000): Lock wait timeout exceeded; try restarting transaction
```

Despite the message, by default InnoDB rolls back only the statement that timed out, not the transaction. The docs also note that "locks are not released in a rollback of a single SQL statement", so the transaction keeps every lock it took before. An application that catches 1205 and carries on, or commits, can leave half a business change in the database. Either roll back and retry the whole transaction in the application, or start the server with `innodb_rollback_on_timeout = ON` (not dynamic) so a timeout rolls back the whole transaction.

Fifty seconds is long for an online request. Lower it per session for interactive work (`SET SESSION innodb_lock_wait_timeout = 5`) rather than globally, so batch jobs keep a longer wait. For queue-style workers, `SELECT ... FOR UPDATE SKIP LOCKED` takes the next unlocked row, and `NOWAIT` fails at once instead of waiting.

## Metadata locks: the ALTER TABLE pile-up

Every statement that touches a table takes a metadata lock (MDL) on it, and inside a transaction those locks are held until the transaction ends, even for a plain `SELECT`. DDL needs an exclusive metadata lock, and pending exclusive requests have priority over new shared ones. Put together, that produces the classic outage:

```sql
-- Session 1: a transaction that read the table and is still open
START TRANSACTION;
SELECT COUNT(*) FROM accounts;
-- ... application goes off and does something else ...

-- Session 2: an "instant" schema change
ALTER TABLE accounts ADD COLUMN note VARCHAR(20) NULL, ALGORITHM=INSTANT;

-- Session 3: an ordinary query
SELECT * FROM accounts WHERE id = 10;
```

```sql
SELECT id, command, time, state, LEFT(info, 60) AS info
FROM   performance_schema.processlist
WHERE  db = 'lab' AND command <> 'Sleep'
ORDER  BY time DESC;
```

```
+-----+---------+------+---------------------------------+--------------------------------------------------------------+
| id  | command | time | state                           | info                                                         |
+-----+---------+------+---------------------------------+--------------------------------------------------------------+
| 138 | Query   |    3 | User sleep                      | DO SLEEP(8)                                                  |
| 139 | Query   |    2 | Waiting for table metadata lock | ALTER TABLE accounts ADD COLUMN note VARCHAR(20) NULL, ALGOR |
| 140 | Query   |    1 | Waiting for table metadata lock | SELECT * FROM accounts WHERE id = 10                         |
+-----+---------+------+---------------------------------+--------------------------------------------------------------+
```

The `ALTER` is waiting for session 1's transaction, and the `SELECT` is waiting behind the `ALTER`. On a busy table, every new query joins the queue until the connection pool runs out. `ALGORITHM=INSTANT` does not help: the change itself is instant, but it still needs the exclusive lock to commit the new table definition. `performance_schema.metadata_locks` shows the queue:

```sql
SELECT object_name, lock_type, lock_duration, lock_status, owner_thread_id
FROM   performance_schema.metadata_locks
WHERE  object_schema = 'lab' AND object_name = 'accounts';
```

```
+-------------+-------------------+---------------+-------------+-----------------+
| object_name | lock_type         | lock_duration | lock_status | owner_thread_id |
+-------------+-------------------+---------------+-------------+-----------------+
| accounts    | SHARED_READ       | TRANSACTION   | GRANTED     |             254 |
| accounts    | SHARED_UPGRADABLE | TRANSACTION   | GRANTED     |             255 |
| accounts    | EXCLUSIVE         | TRANSACTION   | PENDING     |             255 |
| accounts    | SHARED_READ       | TRANSACTION   | PENDING     |             256 |
+-------------+-------------------+---------------+-------------+-----------------+
```

`sys.schema_table_lock_waits` turns this into waiter and blocker pairs with ready-made `KILL` statements. It lists every holder of a conflicting lock, so you will see the `SELECT` reported as blocked by both session 138 and the waiting `ALTER`; the root is the session that holds a granted lock and is not itself waiting, here 138.

The defence is in how you run DDL:

- Before DDL on a busy table, check `information_schema.innodb_trx` for transactions older than a few seconds and deal with them first.
- Run the DDL with a short `lock_wait_timeout` (default 31,536,000 seconds, one year): `SET SESSION lock_wait_timeout = 5;`. In the test, the `ALTER` gave up with `ERROR 1205` after five seconds, the queued `SELECT` ran at once, and you retry the DDL a little later.
- Fix idle transactions in the application: a connection that runs a `SELECT` with autocommit off and then goes back to the pool holds its metadata locks indefinitely.

## Deadlocks

A deadlock is a cycle: A waits for B while B waits for A. InnoDB detects it at once (with `innodb_deadlock_detect = ON`, the default), picks a victim, which it tries to make the smaller transaction by rows inserted, updated or deleted, and rolls back that whole transaction. The victim gets:

```
ERROR 1213 (40001): Deadlock found when trying to get lock; try restarting transaction
```

and the other transaction carries on. The textbook case, two transfers that update the same two accounts in opposite order:

```sql
-- Session A                                          -- Session B
START TRANSACTION;                                    START TRANSACTION;
UPDATE accounts SET balance = balance - 10 WHERE id = 10;
                                                      UPDATE accounts SET balance = balance - 5 WHERE id = 20;
UPDATE accounts SET balance = balance + 10 WHERE id = 20;   -- waits for B
                                                      UPDATE accounts SET balance = balance + 5 WHERE id = 10;  -- deadlock
```

`SHOW ENGINE INNODB STATUS` keeps the most recent one in its `LATEST DETECTED DEADLOCK` section. Trimmed of the hex record dumps, the real output was:

```
LATEST DETECTED DEADLOCK
------------------------
*** (1) TRANSACTION:
TRANSACTION 3019, ACTIVE 2 sec starting index read
LOCK WAIT 3 lock struct(s), heap size 1128, 2 row lock(s), undo log entries 1
MySQL thread id 144, OS thread handle 139694820087488, query id 4851 localhost root updating
UPDATE accounts SET balance = balance + 10 WHERE id = 20

*** (1) HOLDS THE LOCK(S):
RECORD LOCKS space id 16 page no 4 n bits 80 index PRIMARY of table `lab`.`accounts` trx id 3019 lock_mode X locks rec but not gap
 0: len 4; hex 8000000a; asc     ;;

*** (1) WAITING FOR THIS LOCK TO BE GRANTED:
RECORD LOCKS space id 16 page no 4 n bits 80 index PRIMARY of table `lab`.`accounts` trx id 3019 lock_mode X locks rec but not gap waiting
 0: len 4; hex 80000014; asc     ;;

*** (2) TRANSACTION:
TRANSACTION 3020, ACTIVE 2 sec starting index read
LOCK WAIT 3 lock struct(s), heap size 1128, 2 row lock(s), undo log entries 1
MySQL thread id 145, OS thread handle 139694821144256, query id 4852 localhost root updating
UPDATE accounts SET balance = balance + 5 WHERE id = 10

*** (2) HOLDS THE LOCK(S):
RECORD LOCKS space id 16 page no 4 n bits 80 index PRIMARY of table `lab`.`accounts` trx id 3020 lock_mode X locks rec but not gap
 0: len 4; hex 80000014; asc     ;;

*** (2) WAITING FOR THIS LOCK TO BE GRANTED:
RECORD LOCKS space id 16 page no 4 n bits 80 index PRIMARY of table `lab`.`accounts` trx id 3020 lock_mode X locks rec but not gap waiting
 0: len 4; hex 8000000a; asc     ;;

*** WE ROLL BACK TRANSACTION (2)
```

How to read it:

1. **The statements** under each `TRANSACTION` are the ones that were waiting when the cycle closed, not every statement in the transaction. The earlier statements that took the held locks are not shown; you find them in the application code or the statement history.
2. **The index** (`index PRIMARY of table lab.accounts`) tells you which index the locks were on. A secondary index here often means an update that went through a secondary index and then the primary key, in a different order from another code path.
3. **The lock mode**: `locks rec but not gap` is a record lock; plain `lock_mode X` is a next-key lock; `locks gap before rec` is a gap lock; `insert intention` marks a waiting insert. Gap and insert intention locks in a deadlock point to range updates or inserts under `REPEATABLE READ`.
4. **The key values**: field 0 of each record is the first index column. For an `INT`, InnoDB stores the value with the sign bit flipped, so `8000000a` is 10 and `80000014` is 20. Transaction 1 held 10 and wanted 20; transaction 2 held 20 and wanted 10.
5. **The victim**: `WE ROLL BACK TRANSACTION (2)`.

Only the latest deadlock is kept. To record every one, turn on `innodb_print_all_deadlocks`, which writes each report to the error log. On the test server, with the default `log_error_verbosity = 2`, the transaction details were written but the header line was not; with `log_error_verbosity = 3`, each report starts with a searchable note:

```
[Note] [MY-012468] [InnoDB] Transactions deadlock detected, dumping detailed information.
```

The `lock_deadlocks` counter in `information_schema.innodb_metrics` gives the rate; a steady trickle is normal on a busy OLTP system, a sudden jump after a release is not.

## Application fixes

Killing sessions ends an incident. These prevent the next one:

- **Retry deadlocks and timeouts as whole transactions.** The docs are direct: "Always be prepared to re-issue a transaction if it fails due to deadlock." Retry on 1213 always, and on 1205 after rolling back, with a small random backoff and a retry limit.
- **Touch rows in a consistent order.** Sort the keys before updating several rows, for example by primary key, so transactions queue instead of crossing.
- **Index what `UPDATE`, `DELETE` and `SELECT ... FOR UPDATE` filter on**, so they lock ranges instead of tables.
- **Keep transactions short** and never hold one open across user think time, remote calls or file transfers. Set `autocommit` back on for pooled connections that only read.
- **Use `READ COMMITTED`** where repeatable reads are not needed, to drop most gap locks.
- **Do not add `FOR UPDATE` to a read that does not need it.** A plain `SELECT` reads from the snapshot and takes no row locks.
- **Run DDL with a short `lock_wait_timeout`** after checking for long transactions.

## Summary

- Under `REPEATABLE READ`, `UPDATE`, `DELETE` and locking reads lock every index record they scan, plus gaps; an unindexed filter locked over a million rows in the test while changing none.
- `performance_schema.data_locks` and `sys.innodb_lock_waits` name the blocker; `blocking_query` is what it runs now, and only `KILL` of the connection releases its locks.
- A lock wait timeout rolls back only the statement unless `innodb_rollback_on_timeout` is on; retry the whole transaction.
- Any DDL, even `ALGORITHM=INSTANT`, waits for an exclusive metadata lock and queues every later query; check for open transactions and use a short `lock_wait_timeout`.
- Read `LATEST DETECTED DEADLOCK` for the index, lock modes and key values, enable `innodb_print_all_deadlocks` while investigating, and fix lock ordering in the code.

Next, Part 5 sets up GTID-based replication between two MySQL servers and covers monitoring, lag and recovery from common replication errors.

Sources: [InnoDB locking](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking.html) · [Locks set by different SQL statements](https://dev.mysql.com/doc/refman/8.4/en/innodb-locks-set.html) · [Transaction isolation levels](https://dev.mysql.com/doc/refman/8.4/en/innodb-transaction-isolation-levels.html) · [InnoDB error handling](https://dev.mysql.com/doc/refman/8.4/en/innodb-error-handling.html) · [sys.innodb_lock_waits](https://dev.mysql.com/doc/refman/8.4/en/sys-innodb-lock-waits.html) · [Metadata locking](https://dev.mysql.com/doc/refman/8.4/en/metadata-locking.html) · [Online DDL performance and concurrency](https://dev.mysql.com/doc/refman/8.4/en/innodb-online-ddl-performance.html) · [Deadlocks in InnoDB](https://dev.mysql.com/doc/refman/8.4/en/innodb-deadlocks.html) · [Deadlock detection](https://dev.mysql.com/doc/refman/8.4/en/innodb-deadlock-detection.html) · [How to minimize and handle deadlocks](https://dev.mysql.com/doc/refman/8.4/en/innodb-deadlocks-handling.html)
