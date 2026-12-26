---
title: "PostgreSQL performance dos and don'ts: a checklist for developers and DBAs"
description: "Part 8 of PostgreSQL performance, from first look to schema design. The whole series as a checklist of dos and don'ts for schema design, queries, indexes, statistics and vacuum, configuration and operations, each with its reason and a link to the part that explains it, plus a routine for the first hour on an unfamiliar slow PostgreSQL database."
pubDate: 2026-12-26
tags: ['postgres', 'sql-tuning']
---

The previous seven parts went deep on one area each. This one is for the moment when there is no time to reread them: a design review, a code review, a new server, or a database someone else built that is slow today. Each item is one line, with the reason and a link to the part that explains it. The target release is PostgreSQL 19; where an item depends on a newer feature, the version is given.

The checklist is not a list of things to apply everywhere. Every item has a cost, and the method from [Part 1](/blog/postgres-tuning-101/) still applies: find where the time goes, change one thing, measure again.

## Design

- **Do** use the smallest type that fits: `integer` or `bigint`, `numeric` for money, `timestamptz` for points in time. Narrow, correct types make rows smaller and keep validation in the database. ([Part 6](/blog/postgres-design-for-performance/))
- **Don't** store numbers or dates as text. You lose validation, sort order and range estimates. ([Part 6](/blog/postgres-design-for-performance/))
- **Do** prefer `bigint` identity keys; if you need UUIDs, generate them with `uuidv7()` (PostgreSQL 18 and later), which is time-ordered, so new keys land near each other in the index. ([Part 6](/blog/postgres-design-for-performance/))
- **Do** declare `NOT NULL`, `CHECK` and foreign key constraints. They protect the data and tell the planner facts it can use. ([Part 6](/blog/postgres-design-for-performance/))
- **Don't** denormalize before you have measured a problem that normalization causes. ([Part 6](/blog/postgres-design-for-performance/))
- **Do** partition a table when you need to drop old data by partition or when most queries filter on the partition key. Dropping or detaching a partition is far faster than a bulk `DELETE` and leaves nothing to vacuum. ([Part 6](/blog/postgres-design-for-performance/))
- **Don't** partition by default or into thousands of tiny pieces. Queries that cannot be pruned scan every partition, and many partitions raise planning time and memory. ([Part 6](/blog/postgres-design-for-performance/))

## Queries

- **Do** read `EXPLAIN (ANALYZE, BUFFERS)` for any statement you tune, and compare estimated rows with actual rows. `BUFFERS` is included automatically with `ANALYZE` in PostgreSQL 18 and later. ([Part 2](/blog/postgres-sql-tuning-explain/))
- **Don't** run `EXPLAIN ANALYZE` on an `UPDATE`, `DELETE` or `INSERT` outside `BEGIN ... ROLLBACK`. It executes the statement. ([Part 2](/blog/postgres-sql-tuning-explain/))
- **Don't** wrap an indexed column in a function or cast in a `WHERE` clause unless an expression index matches it; write the predicate so the plain column is compared. ([Part 2](/blog/postgres-sql-tuning-explain/))
- **Do** use `NOT EXISTS` rather than `NOT IN (subquery)` when the subquery column can be NULL. The results differ with NULLs, and only PostgreSQL 19 turns `NOT IN` into an anti join, and only when NULLs are ruled out. ([Part 2](/blog/postgres-sql-tuning-explain/))
- **Do** page with keyset pagination (`WHERE id > $last ORDER BY id LIMIT n`) instead of a large `OFFSET`, which reads and throws away every skipped row. ([Part 2](/blog/postgres-sql-tuning-explain/))
- **Do** load `auto_explain` with a duration threshold to catch slow plans in production. Leave `auto_explain.log_analyze` off unless you can afford timing on every statement. ([Part 2](/blog/postgres-sql-tuning-explain/))

## Indexes

- **Do** index for selective predicates, join columns and `ORDER BY ... LIMIT` queries that matter. ([Part 4](/blog/postgres-when-to-index/))
- **Do** index the referencing columns of a foreign key yourself. PostgreSQL does not, and deletes or key updates on the parent then scan the child table. ([Part 4](/blog/postgres-when-to-index/))
- **Don't** add an index "just in case". Each one costs writes, WAL and space, and an index on a column you update prevents HOT updates. ([Part 4](/blog/postgres-when-to-index/))
- **Do** consider partial, expression and covering (`INCLUDE`) indexes before adding another wide multicolumn one. ([Part 4](/blog/postgres-when-to-index/))
- **Do** build indexes on busy tables with `CREATE INDEX CONCURRENTLY`, and check afterwards for `INVALID` indexes left by a failed build: they serve no queries but still slow every write. ([Part 4](/blog/postgres-when-to-index/))
- **Don't** drop an index just because `idx_scan` is zero. The counter may have been reset recently, so make sure it covers a full business cycle, month-end included. ([Part 4](/blog/postgres-when-to-index/))

## Statistics and vacuum

- **Do** run `ANALYZE` after a bulk load or a large change, before the queries that depend on it. Autovacuum may not get there in time. ([Part 3](/blog/postgres-planner-statistics/))
- **Do** `ANALYZE` temporary tables yourself. Autovacuum cannot see them. ([Part 3](/blog/postgres-planner-statistics/))
- **Do** create extended statistics (`CREATE STATISTICS`) when the planner misestimates filters on correlated columns. ([Part 3](/blog/postgres-planner-statistics/))
- **Do** run the commands `pg_upgrade` prints at the end, so relations it did not carry statistics for get them before production load. ([Part 3](/blog/postgres-planner-statistics/))
- **Don't** disable autovacuum. Tune it per table instead, with lower scale factors for big tables. ([Part 5](/blog/postgres-vacuum-autovacuum/))
- **Don't** leave sessions idle in transaction, abandoned replication slots or forgotten prepared transactions. Each holds back the xmin horizon, so vacuum cannot remove recently dead rows and tables bloat. ([Part 5](/blog/postgres-vacuum-autovacuum/))
- **Do** watch `age(datfrozenxid)` per database. PostgreSQL 19 starts warning when wraparound is 100 million transactions away; do not wait for the warning. ([Part 5](/blog/postgres-vacuum-autovacuum/))
- **Don't** schedule `VACUUM FULL`. It locks the table for the whole rewrite. When a table really needs compacting, PostgreSQL 19's `REPACK (CONCURRENTLY)` holds the exclusive lock only for the final swap. ([Part 5](/blog/postgres-vacuum-autovacuum/))

## Configuration and connections

- **Do** set `shared_buffers` to about 25% of RAM on a dedicated server, and `effective_cache_size` to what the server really caches. The second is only a planner hint. ([Part 7](/blog/postgres-memory-checkpoints-connections/))
- **Don't** raise `work_mem` globally. It applies to every sort and hash node in every session and worker; raise it per role or transaction for the queries that spill. ([Part 7](/blog/postgres-memory-checkpoints-connections/))
- **Do** size `max_wal_size` so most checkpoints are timed, not requested, and check `pg_stat_checkpointer` (PostgreSQL 17 and later). ([Part 7](/blog/postgres-memory-checkpoints-connections/))
- **Don't** raise `max_connections` into the thousands. Each connection is a server process; put a pooler in front, and check which session features its transaction mode breaks. ([Part 7](/blog/postgres-memory-checkpoints-connections/))
- **Do** set `statement_timeout`, `lock_timeout` and `idle_in_transaction_session_timeout` per application role, not in `postgresql.conf`. ([Part 7](/blog/postgres-memory-checkpoints-connections/))
- **Do** log slow statements (`log_min_duration_statement`), lock waits and temp files. `log_lock_waits` is on by default only from PostgreSQL 19. ([Part 7](/blog/postgres-memory-checkpoints-connections/))
- **Don't** copy a tuned configuration from another server. Change one setting at a time, for a reason you can measure. ([Part 7](/blog/postgres-memory-checkpoints-connections/))

## Operations

- **Do** install `pg_stat_statements` before you need it. It must be in `shared_preload_libraries`, which takes a restart. ([Part 1](/blog/postgres-tuning-101/))
- **Do** keep a baseline: top SQL, wait events and table activity from a normal day, so "slow" has something to compare against. ([Part 1](/blog/postgres-tuning-101/))
- **Do** run schema changes with a short `lock_timeout`. A DDL statement waiting for its lock also blocks every session queued behind it. ([Part 7](/blog/postgres-memory-checkpoints-connections/))
- **Don't** judge health by the buffer cache hit ratio, and don't restart the server to make slowness go away. Both hide the evidence. ([Part 1](/blog/postgres-tuning-101/))

## The first hour on an unfamiliar slow PostgreSQL

When you are handed a database you have never seen and told it is slow, work in this order:

1. **Pin down the complaint.** Which work, how slow, since when, compared with what. Without that you cannot tell when you are done.
2. **Look at what sessions are doing now**: active sessions by wait event, the oldest open transactions, and who blocks whom.
3. **Find the SQL that used the time** in `pg_stat_statements`, ranked by `total_exec_time`.
4. **Explain the top statement** with `EXPLAIN (ANALYZE, BUFFERS)` and look for the biggest gap between estimated and actual rows.
5. **Check the tables it touches**: dead rows, and when they were last vacuumed and analyzed.
6. **Check what was changed from the defaults**, and how close each database is to wraparound.
7. **Read the server log** for checkpoints, lock waits, temp files and autovacuum lines.

Steps 2 to 6 in SQL, safe to run on a production server:

```sql
-- 2. What are sessions doing right now?
SELECT state, wait_event_type, wait_event, count(*)
FROM   pg_stat_activity
WHERE  backend_type = 'client backend' AND state <> 'idle'
GROUP  BY 1, 2, 3
ORDER  BY 4 DESC;

-- 2. Oldest open transactions, and who is blocked by whom
SELECT pid, state, now() - xact_start AS xact_age,
       pg_blocking_pids(pid) AS blocked_by, left(query, 50) AS query
FROM   pg_stat_activity
WHERE  xact_start IS NOT NULL AND pid <> pg_backend_pid()
ORDER  BY xact_start
LIMIT  10;

-- 3. Which SQL has used the most time
SELECT queryid, calls, round(total_exec_time) AS total_ms,
       round(mean_exec_time::numeric, 1) AS mean_ms,
       shared_blks_read, temp_blks_written, left(query, 50) AS query
FROM   pg_stat_statements
ORDER  BY total_exec_time DESC
LIMIT  10;

-- 5. Tables with dead rows or stale statistics
SELECT relname, n_live_tup, n_dead_tup, last_autovacuum, last_autoanalyze
FROM   pg_stat_user_tables
ORDER  BY n_dead_tup DESC
LIMIT  10;

-- 6. Settings changed from the defaults, and wraparound headroom
SELECT name, setting, unit, source
FROM   pg_settings
WHERE  source NOT IN ('default', 'override')
ORDER  BY name;

SELECT datname, age(datfrozenxid) FROM pg_database ORDER BY 2 DESC;
```

`pg_blocking_pids` briefly takes exclusive access to the lock manager's shared state, so run that query when you need it rather than in a tight monitoring loop. Most of the time, the first hour ends at step 3 or 4 with one statement and one wrong estimate. Then the rest of the series tells you what to do about it.

## Series summary

This series followed one path from complaint to design:

1. [Tuning 101](/blog/postgres-tuning-101/): what "slow" means in numbers, where the time goes, and a top-down method.
2. [SQL tuning with EXPLAIN](/blog/postgres-sql-tuning-explain/): reading plans, estimated versus actual rows, and the common rewrites.
3. [Planner statistics](/blog/postgres-planner-statistics/): what the planner knows, and how to tell it more.
4. [When to index](/blog/postgres-when-to-index/): the smallest set of indexes that serves the important queries.
5. [VACUUM and autovacuum](/blog/postgres-vacuum-autovacuum/): dead rows, bloat, the xmin horizon and wraparound.
6. [Schema design](/blog/postgres-design-for-performance/): types, keys, constraints and partitioning.
7. [Server settings](/blog/postgres-memory-checkpoints-connections/): memory, checkpoints, connections and logging.
8. Dos and don'ts: the checklist.

## Summary

- Measure first: `pg_stat_statements`, wait events and plans with actual rows tell you where the time goes.
- Most fixes are in the SQL, the statistics and the indexes, not in the configuration.
- Keep autovacuum running and the xmin horizon moving; long transactions are the usual culprit.
- Set memory, checkpoints and connections once, with a pooler and per-role timeouts.
- Design types, keys and constraints for correctness first; they are also what the planner relies on.

Sources: [Using EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html) · [auto_explain](https://www.postgresql.org/docs/current/auto-explain.html) · [Constraints](https://www.postgresql.org/docs/current/ddl-constraints.html) · [Table partitioning](https://www.postgresql.org/docs/current/ddl-partitioning.html) · [UUID functions](https://www.postgresql.org/docs/current/functions-uuid.html) · [CREATE INDEX](https://www.postgresql.org/docs/current/sql-createindex.html) · [Heap-only tuples](https://www.postgresql.org/docs/current/storage-hot.html) · [Routine vacuuming](https://www.postgresql.org/docs/current/routine-vacuuming.html) · [REPACK](https://www.postgresql.org/docs/current/sql-repack.html) · [pg_upgrade](https://www.postgresql.org/docs/current/pgupgrade.html) · [pg_stat_statements](https://www.postgresql.org/docs/current/pgstatstatements.html) · [System information functions](https://www.postgresql.org/docs/current/functions-info.html) · [Client connection defaults](https://www.postgresql.org/docs/current/runtime-config-client.html) · [Release 19](https://www.postgresql.org/docs/current/release-19.html)
