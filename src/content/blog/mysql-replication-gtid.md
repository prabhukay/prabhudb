---
title: 'MySQL GTID replication: setup, monitoring, lag and safe recovery'
description: 'Part 5 of MySQL for DBAs: InnoDB internals to replication. Setting up a GTID replica with CHANGE REPLICATION SOURCE TO and START REPLICA, and monitoring it with SHOW REPLICA STATUS and the Performance Schema. What replication lag really measures, the multithreaded applier, safe recovery from duplicate-key and missing-row errors, and semisynchronous replication.'
pubDate: 2026-12-31
tags: ['mysql', 'sql-tuning', 'replication']
---

Replication is the part of MySQL that a DBA touches during the worst hours: a replica that stopped at 3 AM, a report that reads stale data, a failover that needs to know exactly which transactions each server has. GTIDs (global transaction identifiers) make all of that easier, because every transaction carries an ID like `db5fcd47-0565-11f2-b161-02fc00000001:42` (the source server's UUID and a sequence number) and every server records the set of IDs it has applied. A replica can reconnect to any source and ask for exactly what it is missing.

This part builds a real source and replica on one test machine (two MySQL 8.0.46 instances, ports 3306 and 3307), breaks it in the common ways, and repairs it. The commands are the ones MySQL 8.4 requires: 8.4 removed `CHANGE MASTER TO`, `START SLAVE`, `SHOW SLAVE STATUS`, `SHOW MASTER STATUS` and `RESET MASTER`, so scripts still using them fail on upgrade. The data is the `lab` schema from [Part 1](/blog/mysql-innodb-how-it-works/) through [Part 4](/blog/mysql-locking-deadlocks/).

## Prepare the source

Both servers need binary logging (on by default since 8.0), a unique `server_id`, and GTIDs. On a new server, put this in the configuration file:

```ini
[mysqld]
server_id                = 1
gtid_mode                = ON
enforce_gtid_consistency = ON
```

On a server that is already running without GTIDs, you can switch online. `gtid_mode` must move one step at a time, and the last step needs no anonymous (non-GTID) transactions still in flight. `SET PERSIST` keeps the settings across restarts:

```sql
SET PERSIST enforce_gtid_consistency = WARN;   -- run the workload for a while; check the error log for warnings
SET PERSIST enforce_gtid_consistency = ON;
SET PERSIST gtid_mode = OFF_PERMISSIVE;
SET PERSIST gtid_mode = ON_PERMISSIVE;
SHOW GLOBAL STATUS LIKE 'Ongoing_anonymous_transaction_count';   -- wait for 0
SET PERSIST gtid_mode = ON;
```

`enforce_gtid_consistency` rejects statements that cannot be logged safely as one GTID transaction, so the `WARN` step tells you whether the application issues any of them before they start failing.

Create the replication account. Since 8.4, `mysql_native_password` is disabled by default, so the account uses `caching_sha2_password`, the default plugin:

```sql
CREATE USER 'repl'@'10.0.0.%' IDENTIFIED BY 'choose-a-strong-password';
GRANT REPLICATION SLAVE ON *.* TO 'repl'@'10.0.0.%';
SHOW BINARY LOG STATUS;    -- 8.4 name; SHOW MASTER STATUS on 8.0
```

`REPLICATION SLAVE` is still the privilege's name in 8.4.

## Seed the replica and start it

The replica gets its own configuration. `super_read_only` stops anyone, including accounts with administrative privileges, from writing to it directly, which prevents most of the breakage later in this article. `skip_replica_start` keeps replication stopped after a restart until you have looked at the server:

```ini
[mysqld]
server_id                = 2
gtid_mode                = ON
enforce_gtid_consistency = ON
log_bin                  = binlog
relay_log                = relay-bin
read_only                = ON
super_read_only          = ON
skip_replica_start       = ON
```

The replica needs a consistent copy of the data plus the matching GTID set. For a small schema, `mysqldump` with `--single-transaction` and `--set-gtid-purged=ON` writes a `SET @@GLOBAL.GTID_PURGED` statement so the replica knows which transactions the copy already contains:

```bash
mysqldump --single-transaction --set-gtid-purged=ON --databases lab > lab_dump.sql
```

The 122 MB dump took one second to write and 19 seconds to load on the test machine. Turn `super_read_only` and `read_only` off for the load and back on afterwards. With `read_only` still on, the histogram statements in the dump failed with "The server is in read-only mode", so either load with both off or rebuild histograms afterwards. For large databases, the clone plugin or MySQL Shell's dump and load utilities are much faster than a logical dump.

Then point the replica at the source:

```sql
CHANGE REPLICATION SOURCE TO
  SOURCE_HOST          = '127.0.0.1',
  SOURCE_PORT          = 3306,
  SOURCE_USER          = 'repl',
  SOURCE_PASSWORD      = 'choose-a-strong-password',
  SOURCE_AUTO_POSITION = 1,
  SOURCE_SSL           = 1;
START REPLICA;
```

`SOURCE_AUTO_POSITION = 1` is what makes it GTID replication: no binary log file names or positions, the replica sends its GTID set and the source sends everything else. `SOURCE_SSL = 1` matters because of the authentication plugin. Without it, the first test attempt failed:

```
Last_IO_Errno: 2061
Last_IO_Error: Error connecting to source 'repl@127.0.0.1:3306'. This was attempt 1/86400, with a delay of 60 seconds between attempts. Message: Authentication plugin 'caching_sha2_password' reported error: Authentication requires secure connection.
```

A `caching_sha2_password` account needs either an encrypted connection (`SOURCE_SSL = 1`) or `GET_SOURCE_PUBLIC_KEY = 1` for an RSA key exchange. It can appear to work without either for a while, because the source caches successful authentications, and then fail after a restart or `FLUSH PRIVILEGES`. The `1/86400` in the message is the 8.0 retry count; in 8.4 `SOURCE_RETRY_COUNT` defaults to 10, so with the 60-second `SOURCE_CONNECT_RETRY` a replica gives up after about 10 minutes of failed reconnects. Raise it if your network can be down longer than that.

## Monitoring: SHOW REPLICA STATUS

```sql
SHOW REPLICA STATUS\G
```

The fields to read first, from the healthy test replica:

```
             Replica_IO_State: Waiting for source to send event
           Replica_IO_Running: Yes
          Replica_SQL_Running: Yes
        Seconds_Behind_Source: 0
                Last_IO_Error:
               Last_SQL_Error:
    Replica_SQL_Running_State: Replica has read all relay log; waiting for more updates
           Retrieved_Gtid_Set:
            Executed_Gtid_Set: db5fcd47-0565-11f2-b161-02fc00000001:1-2
                Auto_Position: 1
```

- `Replica_IO_Running` is the receiver thread (connecting to the source and writing the relay log); `Replica_SQL_Running` is the applier. Both must be `Yes`. `Connecting` means the receiver is retrying, and `Last_IO_Error` says why.
- `Retrieved_Gtid_Set` is what has arrived in the relay log; `Executed_Gtid_Set` is what has been applied. The difference is the backlog.
- `Seconds_Behind_Source` is covered below; do not alert on it alone.

The Performance Schema has the same information in tables you can query and join:

```sql
-- Receiver: connection state, last error, heartbeat, last transaction queued
SELECT service_state, source_uuid, last_error_number, last_error_message,
       last_heartbeat_timestamp, last_queued_transaction
FROM   performance_schema.replication_connection_status;

-- Backlog: received but not yet applied
SELECT GTID_SUBTRACT(received_transaction_set, @@GLOBAL.gtid_executed) AS not_yet_applied
FROM   performance_schema.replication_connection_status;

-- Applier workers: errors and what each is doing
SELECT worker_id, service_state, last_error_number, last_error_message,
       last_applied_transaction, applying_transaction
FROM   performance_schema.replication_applier_status_by_worker;
```

On a multithreaded replica, `Last_SQL_Error` in `SHOW REPLICA STATUS` carries the coordinator's summary; the worker that failed, with the full message, is in `replication_applier_status_by_worker`.

## What lag really measures

`Seconds_Behind_Source` is the difference between the replica's clock and the timestamp the source logged for the event the replica is currently applying, and 0 when nothing is being applied. The docs list its weaknesses: it is "useful only for fast networks" (if the receiver is behind, the applier may be idle and report 0), it depends on clock offsets staying constant, and on a multithreaded replica it may not reflect the most recently committed transaction. In 8.4 it is `NULL` when the applier is stopped, or when the relay log is exhausted and the receiver is stopped.

It also misleads on large transactions. I ran one `UPDATE orders SET amount = amount + 1` on the source, a single transaction changing one million rows. While the replica applied it, `Seconds_Behind_Source` read 37 and climbed one second per second to 58, then dropped to 0. The timestamp it uses comes from when the statement started on the source, so the long source execution is counted as lag before the replica has even received the transaction.

The Performance Schema records the original commit time on the source and the apply times on the replica for each transaction, which gives a truer number:

```sql
SELECT worker_id,
       last_applied_transaction,
       TIMESTAMPDIFF(MICROSECOND,
                     last_applied_transaction_original_commit_timestamp,
                     last_applied_transaction_end_apply_timestamp) / 1e6 AS commit_to_applied_s,
       applying_transaction,
       TIMESTAMPDIFF(MICROSECOND,
                     applying_transaction_original_commit_timestamp, NOW(6)) / 1e6 AS applying_for_s
FROM   performance_schema.replication_applier_status_by_worker;
```

For the big update it showed one worker with `commit_to_applied_s = 27.6`: the transaction became visible on the replica 27.6 seconds after it committed on the source, and the other three workers had nothing to do. Two lessons: break large batch changes into chunks of a few thousand rows, and monitor lag as "time since the newest applied transaction committed on the source" or with a heartbeat table that a job on the source updates every second, rather than `Seconds_Behind_Source` alone. Server clocks must be synchronized for any timestamp-based measure.

## The multithreaded applier

Every replica in 8.4 is multithreaded by default. `replica_parallel_workers` defaults to 4 (it was 0 before 8.0.27), and `replica_preserve_commit_order = ON` makes workers commit in the source's order, so the replica never shows a state that did not exist on the source. In 8.4 the source always tracks dependencies with write sets (`binlog_transaction_dependency_tracking` was removed), so transactions that touched different rows can be applied in parallel even if they committed in different groups on the source. On 8.0 the default was `COMMIT_ORDER`; I set `WRITESET` on the 8.0 test source to match 8.4.

To measure the effect, I stopped the applier (`STOP REPLICA SQL_THREAD`), ran 20,000 single-row updates on random `orders` rows from eight source sessions, then started the applier and timed the catch-up:

| `replica_parallel_workers` | Time to apply 20,000 transactions |
|---|---|
| 1 | 19.5 s |
| 4 | 11.2 s |

With four workers, `performance_schema.events_transactions_summary_by_thread_by_event_name` showed the transactions spread across them (5,398, 5,157, 4,889 and 4,560). More workers help only when transactions are independent and many; they do nothing for one huge transaction, as the previous section showed. Watch for workers waiting on each other in `replication_applier_status_by_worker` before raising the count.

One more replica-side cost: row-based events find rows by primary key. For a table with no primary key or usable unique index, the docs describe the replica building a hash table of the changed rows and scanning the whole table for each event. A replica that lags only on certain tables often has this problem; add primary keys ([Part 1](/blog/mysql-innodb-how-it-works/)), or have the replica generate invisible ones with `REQUIRE_TABLE_PRIMARY_KEY_CHECK = GENERATE` in `CHANGE REPLICATION SOURCE TO`.

## Errors and safe recovery

Nearly every applier error comes from data that differs between source and replica, and nearly every difference comes from a write that went to the replica directly. To show both common errors, I turned `super_read_only` off on the replica and inserted a row with id 60, then inserted id 60 on the source:

```
Last_SQL_Errno: 1062
Last_SQL_Error: Coordinator stopped because there were error(s) in the worker(s). The most recent failure being: Worker 1 failed executing transaction 'db5fcd47-0565-11f2-b161-02fc00000001:5' at source log binlog.000012, end_log_pos 463. See error log and/or performance_schema.replication_applier_status_by_worker table for more details about this failure or others, if any.
```

The worker table had the detail: `Could not execute Write_rows event on table lab.accounts; Duplicate entry '60' for key 'accounts.PRIMARY', Error_code: 1062; handler error HA_ERR_FOUND_DUPP_KEY`.

The direct write also left a trace in the GTID set. With binary logging on, the replica gave its own transaction a GTID with its own server UUID, an *errant transaction*: one that exists on the replica but not on the source. Find them by subtracting the source's `gtid_executed` from the replica's:

```sql
-- On the replica, with the source's gtid_executed pasted in
SELECT GTID_SUBTRACT(@@GLOBAL.gtid_executed,
                     'db5fcd47-0565-11f2-b161-02fc00000001:1-5') AS errant_on_replica;
```

```
+----------------------------------------+
| errant_on_replica                      |
+----------------------------------------+
| b4d030b6-0568-11f2-b768-02fc00000001:1 |
+----------------------------------------+
```

Errant transactions are dangerous at failover: if this replica becomes the source, the other replicas ask for `b4d030b6...:1`. If it is still in the new source's binary log they apply a change nobody intended to replicate, and if it has been purged they stop with an error.

The safe recovery for a duplicate key is to make the replica's data match the source and let replication apply the source's transaction:

1. Compare the row on both servers and decide which version is right. The source's committed data is normally authoritative.
2. On the replica, remove the conflicting row without writing it to the replica's binary log, so you do not create another errant GTID:

```sql
-- On the replica
SET GLOBAL super_read_only = OFF;
SET SESSION sql_log_bin = 0;
DELETE FROM lab.accounts WHERE id = 60;
SET SESSION sql_log_bin = 1;
SET GLOBAL super_read_only = ON;
START REPLICA;
```

3. Deal with the errant GTID. Here its change has been undone, so the clean fix is to commit an empty transaction with that GTID on the source, so every server's GTID set agrees:

```sql
-- On the source
SET GTID_NEXT = 'b4d030b6-0568-11f2-b768-02fc00000001:1';
BEGIN; COMMIT;
SET GTID_NEXT = 'AUTOMATIC';
```

After this, `gtid_executed` was identical on both servers and the replica held the source's row.

The second common error is a missing row. I deleted id 50 on the replica (with `sql_log_bin = 0`) and then updated it on the source:

```
Worker 1 failed executing transaction 'db5fcd47-0565-11f2-b161-02fc00000001:6' at source log binlog.000012, end_log_pos 1004; Could not execute Update_rows event on table lab.accounts; Can't find record in 'accounts', Error_code: 1032; handler error HA_ERR_KEY_NOT_FOUND
```

The tempting fix is to skip the failing transaction. With GTIDs you do that by committing an empty transaction with its GTID on the replica, after stopping both replication threads; the failing GTID is in `applying_transaction` in `replication_applier_status_by_worker`:

```sql
-- On the replica
STOP REPLICA;
SET GTID_NEXT = 'db5fcd47-0565-11f2-b161-02fc00000001:6';
BEGIN; COMMIT;
SET GTID_NEXT = 'AUTOMATIC';
START REPLICA;
```

The old `sql_replica_skip_counter` is not the tool: the docs say it cannot be used with `gtid_mode = ON`, and on the 8.0.46 test server the `SET` was accepted but `START REPLICA` stopped on the same error again.

Skipping restarted replication, and left the replica wrong. The source had id 50 with balance 550; the replica had no id 50 at all. `CHECKSUM TABLE` showed it at once:

| Server | `CHECKSUM TABLE lab.accounts` |
|---|---|
| Source | 3267286125 |
| Replica after the skip | 80574562 |
| Replica after re-inserting the row with `sql_log_bin = 0` | 3267286125 |

`CHECKSUM TABLE` reads the whole table and takes no snapshot across servers, so it only works on small or quiet tables; for production, use a tool that compares chunks of rows consistently while replication runs. The rule holds either way: a skip is a decision to accept divergence. Before skipping, the docs ask you to check whether the transaction needs to be applied on the replica and, if so, to correct and reapply it or reconcile the data by hand. After any skip, compare the affected tables, and if you cannot reconcile them, rebuild the replica from a fresh copy.

Prevention is cheaper:

- Keep `super_read_only = ON` on every replica, in the configuration file, not only at runtime.
- Write applications and admin scripts so they connect to the source by a role name that moves at failover, never to a replica by host.
- Before any failover, check every candidate with `GTID_SUBTRACT` for errant transactions.

## Semisynchronous replication

Plain replication is asynchronous: the source commits and returns to the client without waiting for any replica, so a source crash can lose transactions the replica never received. Semisynchronous replication makes the source wait, after syncing the binary log and before committing to the storage engine (the default `AFTER_SYNC` wait point), until at least one replica acknowledges that it has written the transaction to its relay log and flushed it to disk. It guarantees receipt, not that the replica has applied the transaction. In 8.4 the plugins use the new names:

```sql
-- On the source
INSTALL PLUGIN rpl_semi_sync_source SONAME 'semisync_source.so';
SET GLOBAL rpl_semi_sync_source_enabled = 1;

-- On the replica (needs super_read_only off for the INSTALL PLUGIN)
INSTALL PLUGIN rpl_semi_sync_replica SONAME 'semisync_replica.so';
SET GLOBAL rpl_semi_sync_replica_enabled = 1;
STOP REPLICA IO_THREAD; START REPLICA IO_THREAD;
```

The old `rpl_semi_sync_master` and `rpl_semi_sync_slave` plugins are deprecated, and you cannot install old and new versions on the same server. On the test servers, with the replica connected, commits returned normally and `Rpl_semi_sync_source_yes_tx` counted each one as acknowledged. With the replica's receiver stopped, the next commit took 10.02 seconds, the default `rpl_semi_sync_source_timeout` of 10,000 ms, then the source logged `Timeout waiting for reply of binlog` and `Rpl_semi_sync_source_status` went to `OFF`: it fell back to asynchronous replication, and switches back once a replica catches up. So alert on `Rpl_semi_sync_source_status`, and decide whether a 10-second stall on every replica outage is acceptable for your application before turning it on.

## Summary

- Use the 8.4 commands: `CHANGE REPLICATION SOURCE TO`, `START REPLICA`, `SHOW REPLICA STATUS`, `SHOW BINARY LOG STATUS`; the `MASTER` and `SLAVE` forms are gone.
- Seed the replica with a consistent copy and its GTID set, use `SOURCE_AUTO_POSITION = 1`, and give a `caching_sha2_password` account `SOURCE_SSL = 1` or `GET_SOURCE_PUBLIC_KEY = 1`.
- `Seconds_Behind_Source` overstated lag for one large transaction; measure lag from the Performance Schema commit and apply timestamps or a heartbeat table.
- The default 4-worker applier cut catch-up time from 19.5 to 11.2 seconds for independent transactions in the test, and does nothing for one huge transaction.
- Fix applier errors by reconciling data with `sql_log_bin = 0`, check for errant GTIDs with `GTID_SUBTRACT`, treat a skip as accepted divergence, and keep replicas `super_read_only`.

That completes the series: how InnoDB stores and protects data, how to find and fix expensive SQL, how to index, how to untangle locks, and how to keep replicas correct.

Sources: [What is new in MySQL 8.4 since 8.0](https://dev.mysql.com/doc/refman/8.4/en/mysql-nutshell.html) · [Setting up replication using GTIDs](https://dev.mysql.com/doc/refman/8.4/en/replication-gtids-howto.html) · [CHANGE REPLICATION SOURCE TO](https://dev.mysql.com/doc/refman/8.4/en/change-replication-source-to.html) · [SHOW REPLICA STATUS](https://dev.mysql.com/doc/refman/8.4/en/show-replica-status.html) · [Replication and transaction inconsistencies](https://dev.mysql.com/doc/refman/8.4/en/replication-features-transaction-inconsistencies.html) · [Replication and row searches](https://dev.mysql.com/doc/refman/8.4/en/replication-features-row-searches.html) · [Skipping transactions](https://dev.mysql.com/doc/refman/8.4/en/replication-administration-skip.html) · [Generated invisible primary keys](https://dev.mysql.com/doc/refman/8.4/en/create-table-gipks.html) · [Semisynchronous replication](https://dev.mysql.com/doc/refman/8.4/en/replication-semisync.html) · [Installing semisynchronous replication](https://dev.mysql.com/doc/refman/8.4/en/replication-semisync-installation.html) · [Replica server options and variables](https://dev.mysql.com/doc/refman/8.4/en/replication-options-replica.html)
