---
title: 'How InnoDB works: clustered index, buffer pool, redo, undo and doublewrite'
description: 'Part 1 of MySQL for DBAs: InnoDB internals to replication. How InnoDB stores rows in the primary key, and why the primary key choice changes table size and insert speed. How the buffer pool, redo log, undo log and doublewrite buffer fit together, with the SQL to inspect each one on a live server.'
pubDate: 2026-12-31
tags: ['mysql', 'sql-tuning']
---

Most MySQL tuning advice makes sense only once you know what InnoDB does with a row: where it lives, what happens in memory when you change it, what gets written to disk at commit, and what an old snapshot keeps alive. A DBA who knows those few mechanisms can explain why a table with a UUID primary key is twice the size it should be, why a long-running report makes the whole server slower, and why a crash loses no committed data.

This series runs in five parts: InnoDB internals (this part), finding and tuning slow SQL ([Part 2](/blog/mysql-explain-analyze-query-tuning/)), indexing ([Part 3](/blog/mysql-indexing-innodb/)), locking and deadlocks ([Part 4](/blog/mysql-locking-deadlocks/)) and GTID replication ([Part 5](/blog/mysql-replication-gtid/)). It targets MySQL 8.4 LTS, the long-term support release most production fleets run today (9.7, released in April 2026, starts the next LTS line), and notes where 8.0 or 9.x differ when it matters. The measurements in it come from a small test VM (4 vCPUs, 16 GB of memory) running MySQL 8.0.46 with the default 128 MB buffer pool, so read them as relative numbers, not benchmarks.

## The table is the primary key

InnoDB stores every table as a B-tree ordered by its clustered index, and the leaf pages of that tree hold the full rows. There is no separate heap. The docs set out how InnoDB picks the clustered index:

1. The `PRIMARY KEY`, if you define one.
2. Otherwise, the first `UNIQUE` index whose key columns are all `NOT NULL`.
3. Otherwise, a hidden index called `GEN_CLUST_INDEX` on a 6-byte row ID that InnoDB assigns in insert order.

Every secondary index record contains the primary key columns of its row, and InnoDB uses that value to find the row in the clustered index. Two consequences follow, and both are about the primary key:

- **A long primary key makes every secondary index bigger.** The docs say it directly: "If the primary key is long, the secondary indexes use more space, so it is advantageous to have a short primary key."
- **Insert order matters.** Keys that arrive in ascending order append to the right-hand edge of the tree and fill pages. Keys that arrive in random order land in the middle of full pages, which split, and the tree ends up with half-empty pages.

You can see both on any test server. This creates a one-million-row orders table with a `BIGINT AUTO_INCREMENT` key, and a copy keyed on a 36-character string:

```sql
CREATE DATABASE lab;
USE lab;
SET SESSION cte_max_recursion_depth = 2000000;

CREATE TABLE orders_seq (
  order_id    BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  customer_id INT           NOT NULL,
  status      VARCHAR(10)   NOT NULL,
  created_at  DATETIME      NOT NULL,
  amount      DECIMAL(10,2) NOT NULL,
  note        VARCHAR(100)  NOT NULL
);

INSERT INTO orders_seq (customer_id, status, created_at, amount, note)
WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM s WHERE i < 1000000)
SELECT 1 + (i * 7919) % 100000,
       ELT(1 + i % 4, 'NEW', 'PAID', 'SHIPPED', 'CLOSED'),
       '2026-01-01' + INTERVAL (i % 525600) MINUTE,
       (i % 50000) / 100,
       REPEAT('x', 60)
FROM s;

-- Same columns, CHAR(36) key filled with random hex in random order
CREATE TABLE orders_rand LIKE orders_seq;
ALTER TABLE orders_rand MODIFY order_id CHAR(36) NOT NULL;
INSERT INTO orders_rand
WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM s WHERE i < 1000000)
SELECT INSERT(INSERT(INSERT(INSERT(MD5(i), 9, 0, '-'), 14, 0, '-'), 19, 0, '-'), 24, 0, '-'),
       1 + (i * 7919) % 100000,
       ELT(1 + i % 4, 'NEW', 'PAID', 'SHIPPED', 'CLOSED'),
       '2026-01-01' + INTERVAL (i % 525600) MINUTE,
       (i % 50000) / 100,
       REPEAT('x', 60)
FROM s;
```

I also built `orders_rand_sorted`, the same rows inserted in key order (`INSERT ... SELECT ... ORDER BY order_id`), and `orders_uuid`, keyed on `UUID()`, and added the same secondary index (`ALTER TABLE ... ADD INDEX ix_customer (customer_id)`) to `orders_seq` and `orders_uuid`. After `ANALYZE TABLE`, the persistent statistics in `mysql.innodb_index_stats` give each index's size in 16 KB pages:

```sql
SELECT table_name, index_name,
       stat_value                     AS pages,
       ROUND(stat_value * 16 / 1024, 1) AS mb
FROM   mysql.innodb_index_stats
WHERE  database_name = 'lab' AND stat_name = 'size'
ORDER  BY table_name, index_name;
```

Together with the load times, the results were:

| Table | Key | Load time | Primary (clustered) index | Secondary index on `customer_id` |
|---|---|---|---|---|
| `orders_seq` | `BIGINT`, ascending | 8.5 s | 111.7 MB | 19.5 MB |
| `orders_uuid` | `CHAR(36)` from `UUID()` | 11.3 s | 141.9 MB | 51.7 MB |
| `orders_rand_sorted` | `CHAR(36)`, inserted in key order | 11.9 s | 141.9 MB | |
| `orders_rand` | `CHAR(36)`, random order | 22.8 s | 228.0 MB | |

Read the table in two directions. Down the secondary index column, the same index on `customer_id` is 2.6 times larger when every entry has to carry a 36-character key instead of an 8-byte integer. Across the last two rows, the same million rows take 61% more space and twice the load time when the keys arrive in random order: page splits left the tree with many partly empty pages, and once the table outgrew the 128 MB buffer pool, each insert had to find its page and often read it from disk first.

`UUID()` landed close to the ascending case here because MySQL's `UUID()` returns a version 1 UUID whose first group comes from the low part of a timestamp, so a burst of values generated within a few seconds happens to sort in order. Over a longer period that low part wraps, and version 4 UUIDs generated by an application are random from the start. If you must use UUIDs, store them as `BINARY(16)` with `UUID_TO_BIN(uuid, 1)`, which swaps the time-low and time-high groups and, in the docs' words, "can improve indexing efficiency". The docs also note that the swap helps only with version 1 values.

What to do with this:

- Give every table an explicit, short, ever-increasing primary key, usually `BIGINT UNSIGNED AUTO_INCREMENT`. Keep the natural key as a `UNIQUE` secondary index if you need it.
- Do not leave tables without a primary key. The hidden `GEN_CLUST_INDEX` works, but you cannot use it in queries, and a replica applying row changes to such a table has no key to find each row by ([Part 5](/blog/mysql-replication-gtid/)). If applications create tables you do not control, `sql_generate_invisible_primary_key = ON` (default `OFF`) makes the server add an invisible `my_row_id BIGINT UNSIGNED AUTO_INCREMENT` primary key to any InnoDB table created without one.
- Find the tables that have none:

```sql
SELECT t.table_schema, t.table_name
FROM   information_schema.tables t
LEFT   JOIN information_schema.table_constraints c
       ON  c.table_schema = t.table_schema
       AND c.table_name   = t.table_name
       AND c.constraint_type = 'PRIMARY KEY'
WHERE  t.table_type = 'BASE TABLE'
AND    t.engine = 'InnoDB'
AND    t.table_schema NOT IN ('mysql', 'sys', 'performance_schema', 'information_schema')
AND    c.constraint_name IS NULL;
```

## The buffer pool

All reads and changes happen in the buffer pool, InnoDB's cache of 16 KB pages in memory. The default size is 128 MB, which is right for a laptop and wrong for almost any server. The docs suggest 50 to 75 percent of system memory, and note that on dedicated servers "up to 80% of physical memory is often assigned to the buffer pool". `innodb_buffer_pool_size` can be changed online with `SET GLOBAL`, and InnoDB resizes it in chunks.

Pages are kept in an LRU list split into a new sublist and an old sublist, with 3/8 of the pool given to the old sublist by default. A page read from disk goes in at the midpoint, the head of the old sublist, and only moves to the new sublist if it is accessed again after `innodb_old_blocks_time` has passed. This is why one large table scan does not wipe out the hot working set.

Three views answer most buffer pool questions:

```sql
-- Size, free pages, dirty pages, hit rate (per 1000), per instance
SELECT pool_id, pool_size, free_buffers, database_pages,
       modified_database_pages, hit_rate, pages_made_young, pages_not_made_young
FROM   information_schema.innodb_buffer_pool_stats;

-- Cumulative counters
SHOW GLOBAL STATUS WHERE variable_name IN
  ('Innodb_buffer_pool_read_requests', 'Innodb_buffer_pool_reads',
   'Innodb_buffer_pool_pages_dirty',   'Innodb_buffer_pool_wait_free');
```

Right after the random-key load on the test server, these showed:

```
+---------+-----------+--------------+----------------+-------------------------+----------+------------------+----------------------+
| pool_id | pool_size | free_buffers | database_pages | modified_database_pages | hit_rate | pages_made_young | pages_not_made_young |
+---------+-----------+--------------+----------------+-------------------------+----------+------------------+----------------------+
|       0 |      8192 |         1024 |           7166 |                     522 |      992 |            69196 |              2324132 |
+---------+-----------+--------------+----------------+-------------------------+----------+------------------+----------------------+
+----------------------------------+----------+
| Variable_name                    | Value    |
+----------------------------------+----------+
| Innodb_buffer_pool_pages_dirty   | 522      |
| Innodb_buffer_pool_read_requests | 21926436 |
| Innodb_buffer_pool_reads         | 100152   |
| Innodb_buffer_pool_wait_free     | 1220     |
+----------------------------------+----------+
```

`Innodb_buffer_pool_reads` counts logical reads that InnoDB could not satisfy from the pool and had to read from disk; divided by `Innodb_buffer_pool_read_requests`, it gives a miss ratio (0.46% here). The more telling number is `Innodb_buffer_pool_wait_free`: 1,220 times, a session needed a free page, found none and had to wait for one to be flushed. On a healthy server it stays at or near zero. A rising value means the pool is too small for the write workload or page cleaning cannot keep up.

To see which tables occupy the pool, `sys.innodb_buffer_stats_by_table` summarizes it per table. It reads `information_schema.INNODB_BUFFER_PAGE`, and the docs warn that querying that table "can affect performance" and should not be done on a production system unless you have judged the impact acceptable. Run it on a test copy, or on a quiet replica.

```sql
SELECT object_schema, object_name, allocated, data, pages, rows_cached
FROM   sys.innodb_buffer_stats_by_table
WHERE  object_schema = 'lab';
```

One 8.4 change matters here: on Linux, `innodb_flush_method` now defaults to `O_DIRECT` where supported, instead of `fsync` in 8.0. With `O_DIRECT`, data file reads bypass the operating system page cache, so a buffer pool miss is a real storage read. A pool that looked big enough on 8.0, because the OS cache quietly absorbed the misses, can look too small after an upgrade.

## The redo log

InnoDB does not write a changed page to its data file at commit. It writes a compact description of the change to the redo log, and the dirty page stays in the buffer pool to be flushed later. After a crash, InnoDB replays the redo log from the last checkpoint and brings every page up to date. With `innodb_flush_log_at_trx_commit = 1`, the default, the redo is flushed to disk at every commit, which is what makes a commit durable.

Since 8.0.30, one variable controls the size: `innodb_redo_log_capacity`. It replaces `innodb_log_file_size` and `innodb_log_files_in_group`, which are deprecated and ignored when `innodb_redo_log_capacity` is set. InnoDB keeps 32 files, each 1/32 of the capacity, in the `#innodb_redo` directory, and you can resize at runtime:

```sql
SET GLOBAL innodb_redo_log_capacity = 8589934592;   -- 8 GB, takes effect gradually
SHOW GLOBAL STATUS LIKE 'Innodb_redo_log_capacity_resized';
SHOW GLOBAL STATUS LIKE 'Innodb_redo_log_resize_status';
SELECT file_id, start_lsn, end_lsn, size_in_bytes, is_full
FROM   performance_schema.innodb_redo_log_files;
```

The default capacity is 100 MB (104857600 bytes, shown as `Innodb_redo_log_capacity_resized` on a default server), and that is too small for a busy server. The redo log is circular: InnoDB cannot reuse space until the pages whose changes it describes have been flushed and the checkpoint has moved past them. The distance between the current LSN (log sequence number, a byte position in the redo stream) and the checkpoint LSN is the checkpoint age. When the checkpoint age approaches the capacity, InnoDB has to flush dirty pages aggressively, and writes slow down to the speed of that flushing.

You can measure both from status variables. This shows how much redo one statement generated:

```sql
SELECT variable_value INTO @lsn0 FROM performance_schema.global_status
WHERE  variable_name = 'Innodb_redo_log_current_lsn';

UPDATE orders_seq SET amount = amount + 1 WHERE order_id <= 100000;

SELECT variable_value INTO @lsn1 FROM performance_schema.global_status
WHERE  variable_name = 'Innodb_redo_log_current_lsn';
SELECT ROUND((@lsn1 - @lsn0) / 1048576, 1) AS redo_mb;
```

On the test server, updating 100,000 rows generated 9.5 MB of redo. And this shows the checkpoint age against the capacity:

```sql
SELECT
  MAX(CASE WHEN variable_name = 'Innodb_redo_log_current_lsn'    THEN variable_value END)
- MAX(CASE WHEN variable_name = 'Innodb_redo_log_checkpoint_lsn' THEN variable_value END) AS checkpoint_age_bytes,
  @@innodb_redo_log_capacity AS capacity_bytes
FROM performance_schema.global_status
WHERE variable_name IN ('Innodb_redo_log_current_lsn', 'Innodb_redo_log_checkpoint_lsn');
```

During a one-million-row `UPDATE` with the default 100 MB capacity, the checkpoint age reached 84,485,225 bytes, 81% of the capacity, while a single session was writing. While loading and updating the test tables, the error log also recorded this warning five times:

```
[Warning] [MY-014084] [InnoDB] Threads are unable to reserve space in redo log which can't be reclaimed due to the 'log_checkpointer' consumer still lagging behind at LSN = 32890582. Consider increasing innodb_redo_log_capacity.
```

That warning means user threads had to wait for the checkpoint to free redo space. On a production server, the same pattern shows up as write stalls under load. Search the error log for `MY-014084` after any heavy batch.

To size it, sample `Innodb_redo_log_current_lsn` a minute apart at your busiest time, convert the difference to bytes per hour, and set the capacity to cover at least that. The docs' guidance for the older settings was the same idea: enough redo space "to handle more than an hour of write activity". With `--innodb-dedicated-server`, 8.4 sets the capacity from the CPU count instead: (logical processors / 2) GB, up to 16 GB.

## Undo logs and MVCC

Before InnoDB changes a row in place, it writes the old version to an undo log and stores two hidden fields in the row: the 6-byte ID of the last transaction that changed it (`DB_TRX_ID`) and a 7-byte roll pointer to the undo record (`DB_ROLL_PTR`). Undo serves two purposes: rolling back a transaction, and rebuilding older versions of a row for readers that need them. That second use is multi-version concurrency control (MVCC).

The default isolation level is `REPEATABLE READ`. In it, a plain `SELECT` is a consistent read: it sees the database as of a snapshot, and "all consistent reads within the same transaction read the snapshot established by the first such read in that transaction". It takes no locks and does not wait for writers. Under `READ COMMITTED`, each consistent read takes a fresh snapshot.

Two sessions show it. Session A opens a snapshot and reads one row twice, six seconds apart; session B updates and commits that row in between:

```sql
-- Session A
START TRANSACTION WITH CONSISTENT SNAPSHOT;
SELECT order_id, amount FROM orders_seq WHERE order_id = 42;   -- 1.42
                                                               -- Session B: UPDATE ... SET amount = 999.99 WHERE order_id = 42; (autocommit)
SELECT order_id, amount FROM orders_seq WHERE order_id = 42;   -- still 1.42
SELECT order_id, amount FROM orders_seq WHERE order_id = 42 FOR SHARE;  -- 999.99
COMMIT;
```

The second plain read still returned 1.42, rebuilt from undo. The locking read (`FOR SHARE`) returned 999.99, because locking reads and DML work on the latest committed version, not the snapshot. That difference is the root of several surprises, including the one the docs describe: a `REPEATABLE READ` transaction can `DELETE` or `UPDATE` rows committed by another transaction that its own `SELECT` cannot see. [Part 4](/blog/mysql-locking-deadlocks/) covers what locking reads lock.

The cost of MVCC is that undo cannot be discarded while any open snapshot might need it. The docs recommend committing regularly, "including transactions that issue only consistent reads", because otherwise the undo logs grow and purge (the background removal of deleted rows and old versions) falls behind. Watch two things:

```sql
-- Oldest open transactions
SELECT trx_id, trx_state, trx_started,
       TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS age_s,
       trx_isolation_level, trx_rows_locked, trx_rows_modified, trx_mysql_thread_id
FROM   information_schema.innodb_trx
ORDER  BY trx_started
LIMIT  10;

-- Undo history waiting to be purged
SELECT name, count
FROM   information_schema.innodb_metrics
WHERE  name = 'trx_rseg_history_len';
```

`trx_rseg_history_len`, also shown as "History list length" in `SHOW ENGINE INNODB STATUS`, counts committed transactions whose undo has not been purged yet. It does not count rows. A value in the low thousands that comes back down is normal. A value that climbs steadily for hours usually traces to one old transaction in `innodb_trx`, often a reporting session or an application connection that began a transaction and never committed. Find its `trx_mysql_thread_id`, find out who owns it, and end it with `KILL` if you must; its changes roll back.

Undo lives in undo tablespaces; two are created when the instance is initialized, and with `innodb_undo_log_truncate` on (the default) InnoDB truncates one that grows past `innodb_max_undo_log_size` (1 GB by default) once purge has freed it.

## The doublewrite buffer

A 16 KB page written to a file system with 4 KB blocks can be torn by a power cut: half new, half old. Redo cannot repair a torn page, because redo records describe changes to a valid page. So before InnoDB writes dirty pages to their data files, it writes them to the doublewrite buffer, in a large sequential chunk with a single `fsync()`. If a crash tears a data file page, recovery finds a good copy in the doublewrite files. The docs point out that this does not double the I/O operations, since the doublewrite writes are sequential and batched.

```sql
SHOW GLOBAL VARIABLES LIKE 'innodb_doublewrite%';
SHOW GLOBAL STATUS LIKE 'Innodb_dblwr%';
```

On 8.4, `innodb_doublewrite` accepts `ON` (the same as `DETECT_AND_RECOVER`), `DETECT_ONLY`, which writes only metadata so torn pages are detected but not repaired, and `OFF`. You can switch dynamically among the enabled settings, but not between enabled and `OFF`. The files are named like `#ib_16384_0.dblwr`, with the page size in the name. The docs suggest disabling it only when you care more about performance than data integrity, "as may be the case when performing benchmarks". Leave it on in production unless your storage vendor documents atomic 16 KB writes and you have tested crash recovery on it.

## What 8.4 changed in InnoDB defaults

If you are moving from 8.0, these default changes from the 8.4 release documentation affect the topics above:

| Variable | 8.0 default | 8.4 default |
|---|---|---|
| `innodb_flush_method` (Linux) | `fsync` | `O_DIRECT` if supported |
| `innodb_log_buffer_size` | 16 MB | 64 MB |
| `innodb_io_capacity` | 200 | 10000 |
| `innodb_adaptive_hash_index` | `ON` | `OFF` |
| `innodb_change_buffering` | `all` | `none` |
| `innodb_doublewrite_pages` | `innodb_write_io_threads` (4) | 128 |
| `innodb_buffer_pool_instances` | 8 (1 if pool under 1 GB) | computed; 1 if pool is 1 GB or less |

Check what you actually run with, since your configuration file may set any of these explicitly:

```sql
SELECT variable_name, variable_value
FROM   performance_schema.global_variables
WHERE  variable_name IN ('innodb_buffer_pool_size', 'innodb_redo_log_capacity',
                         'innodb_flush_method', 'innodb_flush_log_at_trx_commit',
                         'innodb_doublewrite', 'innodb_adaptive_hash_index',
                         'innodb_change_buffering', 'innodb_io_capacity',
                         'transaction_isolation');
```

## Summary

- An InnoDB table is a B-tree ordered by its primary key, and every secondary index carries the primary key: keep it short and ascending.
- Random-order keys made the same table 61% bigger and twice as slow to load in the test; use `BIGINT AUTO_INCREMENT`, or `UUID_TO_BIN(uuid, 1)` into `BINARY(16)` if you need UUIDs.
- Size the buffer pool to most of the server's memory and watch `Innodb_buffer_pool_wait_free`; 8.4's `O_DIRECT` default makes misses real reads.
- Raise `innodb_redo_log_capacity` well above the 100 MB default, sized from the measured redo rate, and compare checkpoint age with capacity.
- Long open transactions, even read-only ones, keep undo alive; watch `innodb_trx` and the history list length.

Next, Part 2 finds the SQL that costs the most with performance_schema and the sys schema, and reads its plan with `EXPLAIN ANALYZE`.

Sources: [Clustered and secondary indexes](https://dev.mysql.com/doc/refman/8.4/en/innodb-index-types.html) · [Buffer pool](https://dev.mysql.com/doc/refman/8.4/en/innodb-buffer-pool.html) · [INNODB_BUFFER_PAGE table](https://dev.mysql.com/doc/refman/8.4/en/information-schema-innodb-buffer-page-table.html) · [Redo log](https://dev.mysql.com/doc/refman/8.4/en/innodb-redo-log.html) · [InnoDB startup configuration](https://dev.mysql.com/doc/refman/8.4/en/innodb-init-startup-configuration.html) · [Automatic configuration for a dedicated server](https://dev.mysql.com/doc/refman/8.4/en/innodb-dedicated-server.html) · [InnoDB multi-versioning](https://dev.mysql.com/doc/refman/8.4/en/innodb-multi-versioning.html) · [Consistent nonlocking reads](https://dev.mysql.com/doc/refman/8.4/en/innodb-consistent-read.html) · [Doublewrite buffer](https://dev.mysql.com/doc/refman/8.4/en/innodb-doublewrite-buffer.html) · [Miscellaneous functions](https://dev.mysql.com/doc/refman/8.4/en/miscellaneous-functions.html) · [What is new in MySQL 8.4 since 8.0](https://dev.mysql.com/doc/refman/8.4/en/mysql-nutshell.html)
