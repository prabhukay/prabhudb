---
title: 'The PostgreSQL settings that matter: memory, checkpoints and connections'
description: 'Part 7 of PostgreSQL performance, from first look to schema design. The server settings worth getting right (memory, planner costs, asynchronous I/O, checkpoints, parallel query, JIT), why connections need a pooler and timeouts, the logging that helps, and how to change a setting safely.'
pubDate: 2026-12-26
tags: ['postgres', 'sql-tuning', 'observability']
---

PostgreSQL has more than three hundred configuration parameters, and most should stay at their defaults. A small group decides how memory is used, how smoothly data reaches disk and how many sessions the server can carry. Getting those right is a one-time job. Getting them wrong, often by copying a "tuned" file from elsewhere, creates problems that look like slow SQL.

As in [Part 1](/blog/postgres-tuning-101/), change a setting because the evidence points at it. The target is PostgreSQL 19; where a setting is newer, the version is given.

## Start by looking at what you have

`pg_settings` shows each parameter's value, unit, source and **context**, which says what it takes to change it:

```sql
SELECT name, setting, unit, context, source, pending_restart
FROM   pg_settings
WHERE  name IN ('shared_buffers', 'effective_cache_size', 'work_mem',
                'hash_mem_multiplier', 'maintenance_work_mem',
                'autovacuum_work_mem', 'random_page_cost',
                'effective_io_concurrency', 'max_wal_size',
                'checkpoint_timeout', 'checkpoint_completion_target',
                'max_connections', 'jit')
ORDER  BY name;
```

Watch the `unit` column: `shared_buffers` is counted in 8 kB pages, so a setting of 16384 is 128 MB. The context values that matter most:

| context | How to change it |
|---|---|
| `postmaster` | Server restart only (`shared_buffers`, `max_connections`, `io_method`, `huge_pages`) |
| `sighup` | Edit the config, then reload; no restart (`max_wal_size`, `checkpoint_timeout`) |
| `user` | Reload for everyone, or `SET` in a session, or per role and database (`work_mem`, `random_page_cost`) |

## Memory

### shared_buffers

PostgreSQL's own page cache, allocated at server start (changing it needs a restart). The 128 MB default is sized to start anywhere, not to run production. For a dedicated server with 1 GB or more of RAM, the docs suggest starting at **25% of memory**, and say more than 40% is unlikely to work better, because PostgreSQL also relies on the OS file cache.

### effective_cache_size

This one allocates nothing. It tells the planner how much disk cache one query can expect to have, and it is used only for estimates: a higher value makes index scans more likely, a lower one sequential scans. The default is 4 GB. Set it from what the server really has: shared buffers plus the part of the OS file cache that holds PostgreSQL data, allowing for concurrent queries that share it.

### work_mem and hash_mem_multiplier

`work_mem` (default 4 MB) is not a per-session limit. It is the base limit for **each sort or hash operation** in a plan before that operation writes temporary files. One query can run several such operations, many sessions run concurrently, and each parallel worker gets its own allowance. Hash operations may use `work_mem` × `hash_mem_multiplier` (default 2.0). Total memory can be many times the setting.

You can see the setting at work in a plan. With the default 4 MB, a sort of a million rows spills:

```sql
CREATE TABLE orders AS
SELECT g AS order_id,
       (random() * 50000)::int AS customer_id,
       now() - (random() * interval '365 days') AS created_at,
       round((random() * 500)::numeric, 2) AS amount
FROM   generate_series(1, 1000000) AS g;
ANALYZE orders;

SET max_parallel_workers_per_gather = 0;   -- keep the demo plan simple
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF)
SELECT customer_id, created_at, amount
FROM   orders
ORDER  BY customer_id, created_at;
```

```
 Sort (actual time=498.862..593.652 rows=1000000 loops=1)
   Sort Key: customer_id, created_at
   Sort Method: external merge  Disk: 32312kB
   Buffers: shared hit=2080 read=4320, temp read=8073 written=8090
   I/O Timings: shared read=6.755, temp read=10.031 write=19.236
   ->  Seq Scan on orders (actual time=3.173..96.065 rows=1000000 loops=1)
 Execution Time: 655.901 ms
```

With `SET work_mem = '128MB'` the same sort reports `Sort Method: quicksort  Memory: 71452kB`. Two lessons follow. One sort node in one session took 70 MB; multiply that by every concurrent query to see how a generous global `work_mem` exhausts memory. And the in-memory run was no faster (727 ms), because the temp I/O cost only about 30 ms here (the `I/O Timings` line appears when `track_io_timing` is on). A spill is worth fixing when it costs real time, so find the statements that spill first:

```sql
-- Needs pg_stat_statements (see Part 1)
SELECT queryid, calls, round(mean_exec_time::numeric, 1) AS mean_ms,
       temp_blks_written, left(query, 60) AS query
FROM   pg_stat_statements
WHERE  temp_blks_written > 0
ORDER  BY temp_blks_written DESC
LIMIT  10;
```

Then raise it where it is needed, for a reporting role or one transaction, not globally. [Part 2](/blog/postgres-sql-tuning-explain/) shows how to find the spilling node in a plan.

```sql
CREATE ROLE report_user LOGIN;
ALTER ROLE report_user SET work_mem = '64MB';

BEGIN;
SET LOCAL work_mem = '256MB';   -- this transaction only
-- run the big report here
COMMIT;
```

### maintenance_work_mem and autovacuum_work_mem

`maintenance_work_mem` (default 64 MB) is used by `VACUUM`, `CREATE INDEX` and `ALTER TABLE ADD FOREIGN KEY`. Only one such operation runs at a time in a session, so the docs say it is safe to set it much larger than `work_mem`, and larger values can speed up vacuuming and restores. The catch is autovacuum: up to `autovacuum_max_workers` workers may each allocate it. `autovacuum_work_mem` (default -1, meaning "use `maintenance_work_mem`") lets you size autovacuum separately. [Part 5](/blog/postgres-vacuum-autovacuum/) covers autovacuum itself.

## Planner costs and I/O

`random_page_cost` (default 4.0) is the planner's cost of a non-sequential page read relative to `seq_page_cost` (1.0). The docs explain that 4.0 already assumes most random reads hit cache. On solid-state storage, where random reads cost little more than sequential ones, or when the data is mostly cached, a lower value is usually more accurate; the docs say setting it equal to `seq_page_cost` makes sense when the database is entirely in RAM. Lower values make index scans look cheaper. It can also be set per tablespace. Change it, then compare plans for your top queries; never use it to force one query's plan.

`effective_io_concurrency` sets how many I/O requests one session tries to keep in flight. Its default is 16 in PostgreSQL 18 and later (it was 1 before), and `maintenance_io_concurrency` matches.

PostgreSQL 18 added **asynchronous I/O**, set by `io_method` (restart required): `worker` (the default) uses background I/O workers, `io_uring` uses Linux io_uring where the build supports it, and `sync` keeps the old behavior. In PostgreSQL 19 the fixed `io_workers` setting is gone; the pool grows and shrinks between `io_min_workers` (default 2) and `io_max_workers` (default 8). Start with the defaults.

## WAL and checkpoints

A **checkpoint** flushes every dirty page to the data files so that older WAL can be recycled. One starts every `checkpoint_timeout` (default 5 minutes) or when WAL since the last one is about to exceed `max_wal_size` (default 1 GB), whichever comes first. Both can be changed with a reload.

Checkpoints cost twice. The flush is I/O, spread over `checkpoint_completion_target` (default 0.9) of the interval; the docs advise not going higher. And with `full_page_writes` on (the default; leave it on), the first change to each page after a checkpoint writes the **whole page** to WAL, so frequent checkpoints increase WAL volume. On a write-heavy system, raise `max_wal_size` so checkpoints are triggered by time, not WAL volume. It is a soft limit, so leave disk headroom.

Check which trigger is winning. In PostgreSQL 17 and later:

```sql
SELECT num_timed, num_requested, write_time, sync_time, buffers_written
FROM   pg_stat_checkpointer;
```

`num_timed` counts checkpoints started by the timeout, `num_requested` those requested, including by WAL volume; PostgreSQL 18 adds `num_done`. On 16 and earlier the counters are `checkpoints_timed` and `checkpoints_req` in `pg_stat_bgwriter`. If requested checkpoints dominate, raise `max_wal_size`. `log_checkpoints` (on by default) logs each checkpoint with timings, and `checkpoint_warning` (30 seconds) logs a hint when WAL-triggered checkpoints come too close together.

`wal_compression` (default `off`) compresses those full-page images, trading CPU for less WAL. In PostgreSQL 19, `on` picks the best method in the build rather than always `pglz`; you can also name `lz4` or `zstd`.

## Parallel query and JIT

Parallel query is on by default: `max_parallel_workers_per_gather` is 2, drawn from `max_parallel_workers` (8), itself capped by `max_worker_processes` (8, restart required). Each worker has its own `work_mem`, so a query with 4 workers can use up to five times the resources of a serial one. Raise these for large scans on many-core analytics servers; keep the defaults or lower on busy OLTP.

**JIT** compilation is off by default in PostgreSQL 19. Earlier releases had it on, triggered when a plan's cost exceeded `jit_above_cost` (100000), and the release notes say that costing proved unreliable. On older releases, if `EXPLAIN ANALYZE` shows short queries spending time in JIT, turning it off is reasonable. On 19, enable it only for roles running long analytical queries, and measure.

## Connections

The server starts a separate **process** for each connection. `max_connections` (default 100, restart required) caps them, and some shared memory is sized from it, so raising it to thousands is not free. Hundreds of active connections also compete for the same CPU cores.

The standard answer is a **connection pooler** such as PgBouncer. Its **transaction** mode lends a server connection to a client only for one transaction, so many clients share a few dozen connections. The price is session state: PgBouncer's documentation lists `SET`/`RESET`, `LISTEN`, `WITH HOLD` cursors, SQL-level `PREPARE`, session-level advisory locks and temp tables that outlive a transaction as unsupported in that mode. Protocol-level prepared statements work only when `max_prepared_statements` is set to a non-zero value. Check your driver and framework against that list before switching.

Then put limits on what a session can hold:

```sql
CREATE ROLE app_user LOGIN;
ALTER ROLE app_user SET statement_timeout = '30s';
ALTER ROLE app_user SET lock_timeout = '5s';
ALTER ROLE app_user SET idle_in_transaction_session_timeout = '60s';
```

- `statement_timeout` cancels any statement running longer than the limit. The docs advise against setting it in `postgresql.conf`, because it would affect every session, including maintenance; set it per role.
- `lock_timeout` cancels a statement that waits too long for a single lock. It is a useful safety net for schema changes in production: a migration that cannot get its lock fails quickly instead of waiting indefinitely. If `statement_timeout` is set, keep `lock_timeout` lower, or it never fires first.
- `idle_in_transaction_session_timeout` ends sessions that open a transaction and go quiet. Such sessions hold locks and stop vacuum from removing dead rows, as [Part 5](/blog/postgres-vacuum-autovacuum/) explains.

All three default to 0, which means no limit.

## Logging that pays for itself

| Setting | Default | Suggested |
|---|---|---|
| `log_min_duration_statement` | -1 (off) | A threshold such as `500ms`, so slow statements are logged with their duration |
| `log_lock_waits` | on in PostgreSQL 19 (off before) | Logs waits longer than `deadlock_timeout` (1 s); turn it on in older releases |
| `log_temp_files` | -1 (off) | `0` or a size, to log each temp file created by a spill |
| `log_checkpoints` | on | Leave on |
| `log_autovacuum_min_duration` | 10min | Lower it (e.g. `1s`) on busy systems to see what autovacuum is doing |

In PostgreSQL 19, `log_autovacuum_min_duration` covers only autovacuum's vacuums, and the new `log_autoanalyze_min_duration` (also 10 minutes) covers its analyzes.

## Changing settings safely

`ALTER SYSTEM SET` writes to `postgresql.auto.conf`, which overrides `postgresql.conf`. `SELECT pg_reload_conf()` applies `sighup` and `user` settings without a restart; sessions pick up new values after their current command.

```sql
ALTER SYSTEM SET max_wal_size = '8GB';
SELECT pg_reload_conf();

-- Anything still waiting for a restart?
SELECT name, setting, pending_restart FROM pg_settings WHERE pending_restart;
```

`pg_file_settings` shows what the files contain, and is the place to look when a reload did not do what you expected.

On managed services (Amazon RDS and Aurora, Google Cloud SQL, Azure Database for PostgreSQL) you usually cannot use `ALTER SYSTEM`; settings live in the provider's parameter groups or flags. The same `pg_settings` query shows what is in effect.

## Summary

- Read `pg_settings` first: value, unit, source and context tell you what you have and what a change costs.
- `shared_buffers` around 25% of RAM; `effective_cache_size` is a planner hint, not memory.
- `work_mem` applies per sort or hash node, per worker; find spills with `temp_blks_written` and raise it per role or transaction.
- Lower `random_page_cost` on SSD or cached data, then compare plans.
- Size `max_wal_size` so checkpoints are timed, and check `pg_stat_checkpointer`.
- Keep connections few with a pooler, and cap sessions with `statement_timeout`, `lock_timeout` and `idle_in_transaction_session_timeout`.
- Log slow statements, lock waits and temp files.

Next, Part 8 brings the whole series together as a checklist of dos and don'ts for developers and DBAs.

Sources: [Architectural fundamentals](https://www.postgresql.org/docs/current/tutorial-arch.html) · [Resource consumption](https://www.postgresql.org/docs/current/runtime-config-resource.html) · [Write ahead log](https://www.postgresql.org/docs/current/runtime-config-wal.html) · [WAL configuration](https://www.postgresql.org/docs/current/wal-configuration.html) · [Query planning](https://www.postgresql.org/docs/current/runtime-config-query.html) · [Connections and authentication](https://www.postgresql.org/docs/current/runtime-config-connection.html) · [Client connection defaults](https://www.postgresql.org/docs/current/runtime-config-client.html) · [Error reporting and logging](https://www.postgresql.org/docs/current/runtime-config-logging.html) · [Lock management](https://www.postgresql.org/docs/current/runtime-config-locks.html) · [Setting parameters](https://www.postgresql.org/docs/current/config-setting.html) · [pg_settings](https://www.postgresql.org/docs/current/view-pg-settings.html) · [The cumulative statistics system](https://www.postgresql.org/docs/current/monitoring-stats.html) · [pg_stat_statements](https://www.postgresql.org/docs/current/pgstatstatements.html) · [Release 19](https://www.postgresql.org/docs/current/release-19.html)
