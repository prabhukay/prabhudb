---
title: 'PostgreSQL 19 in plain English: the changes worth knowing'
description: 'What PostgreSQL 19 changes for the people who build on it and run it: REPACK for bloat without downtime, plan advice to pin a good query plan, WAIT FOR LSN for read-your-writes on replicas, logical replication without a restart, sequence replication, smarter autovacuum, self-sizing I/O workers and faster foreign keys. Plus the upgrade notes that can bite.'
pubDate: 2027-01-12
tags: ['postgres']
draft: false
---

Every PostgreSQL major release has a long list of changes, and most of them matter to a handful of people. PostgreSQL 19, [released on November 19, 2026](https://www.postgresql.org/about/news/3449/), has a shorter list that matters to almost everyone: the team whose biggest table is bloated and can't go offline, the developer whose app reads from a replica and sometimes doesn't see its own write, the on-call engineer whose query plan flipped overnight.

This post covers what problem each change solves, who should care, and a small example using the syntax in the [official documentation](https://www.postgresql.org/docs/19/release-19.html), then the upgrade notes most likely to catch you out.

## REPACK: reclaim bloat without taking the table offline

**The problem.** PostgreSQL never overwrites a row in place. An `UPDATE` writes a new version and leaves the old one behind as a "dead" row, and a `DELETE` leaves a dead row too. Regular `VACUUM` marks that space as reusable, but it doesn't give it back to the operating system. A table that once held a lot of churn can stay much larger than its live data, which means more blocks to read for every scan. (The [VACUUM and autovacuum post](/blog/postgres-vacuum-autovacuum/) explains this in detail.)

Until now, shrinking such a table meant `VACUUM FULL` or `CLUSTER`, which block reads and writes while they run. On a big table that's an outage.

**What changed.** The new [`REPACK`](https://www.postgresql.org/docs/19/sql-repack.html) command rewrites a table into a fresh file, so unused space goes back to the operating system, and can optionally reorder rows to follow an index. The release notes say it replaces `VACUUM FULL` and `CLUSTER`, which "did similar things, but with confusing names"; both old commands still work. The headline is `REPACK (CONCURRENTLY)`: most of the work runs under a lock that still allows reads and writes, and the exclusive lock is taken only for the final swap of files, which the docs say is usually brief. Changes made while the copy runs are captured through logical decoding and applied before the swap.

```sql
-- Rewrite a table (takes an exclusive lock for the whole run)
REPACK employees;

-- Rewrite it while the application keeps reading and writing,
-- ordering rows by the table's configured clustering index
REPACK (CONCURRENTLY) employees USING INDEX;
```

**Who should care.** Anyone with a large, update-heavy table and no maintenance window.

**The fine print.** The concurrent form needs the table to have a primary key or an index-based replica identity, and it doesn't work on partitioned, unlogged or system tables, or inside a transaction block. You need free disk space at least equal to the table plus its indexes. And the docs warn that it is "not MVCC-safe": a transaction whose snapshot was taken before the repack started will see the table as empty once the repack commits. Run it when no long-running reports are reading that table. Progress shows in `pg_stat_progress_repack`.

## pg_plan_advice and pg_stash_advice: pin a plan that works

**The problem.** PostgreSQL's planner picks a plan for each query from statistics about the data. Usually it picks well. Sometimes the statistics shift, the plan flips from a fast one to a slow one, and the usual fixes are rewriting the query or nudging settings that affect every query.

**What changed.** Two new extensions. [`pg_plan_advice`](https://www.postgresql.org/docs/19/pgplanadvice.html) lets you describe planner decisions (join order, join method, scan method, parallelism) in a small "plan advice" language, and apply that advice to steer the planner. [`pg_stash_advice`](https://www.postgresql.org/docs/19/pgstashadvice.html) stores advice keyed by query identifier and applies it automatically whenever that query is planned. The [release announcement](https://www.postgresql.org/about/news/3449/) sums up the point: you can "fix a slow plan without changing your application."

A useful first step is asking PostgreSQL to describe the plan it chose, in advice form:

```sql
LOAD 'pg_plan_advice';
EXPLAIN (PLAN_ADVICE) SELECT ...;
--  Generated Plan Advice:
--    JOIN_ORDER(f d)
--    HASH_JOIN(d)
--    SEQ_SCAN(f d)
--    NO_GATHER(f d)
```

To steer a session, set the advice string. This one tells the planner to start from table `f` and join to `d`:

```sql
SET pg_plan_advice.advice = 'JOIN_ORDER(f d)';
```

With `pg_stash_advice` you do the same for one query everywhere, without touching the application. You find the query identifier with `EXPLAIN (VERBOSE)`, create a stash with `pg_create_advice_stash()`, add an entry with `pg_set_stashed_advice(stash_name, query_id, advice_string)`, and point sessions at the stash with the `pg_stash_advice.stash_name` setting. The docs suggest loading the module through `shared_preload_libraries`.

**Who should care.** DBAs and on-call engineers who have been burned by plan regressions.

**The fine print.** The docs are blunt: "since the planner often makes good decisions, overriding its judgment can easily backfire." Advice only constrains the planner; it "can never force the choice of a plan which the planner refused to consider in the first place." Advice costs some planning time even when it changes nothing, and the docs warn that other users may be able to read stashed advice. Use it as a scalpel, not a policy.

## WAIT FOR LSN: read your own writes on a replica

**The problem.** Many applications send writes to the primary and reads to a standby to spread the load. Replication to a standby is usually asynchronous, so there is a short lag. A user saves a profile change, the next page reads from the standby, and the old value comes back.

**What changed.** The new [`WAIT`](https://www.postgresql.org/docs/19/sql-wait.html) command lets a session on a standby wait until the standby has caught up to a given point in the write-ahead log (WAL), identified by a log sequence number (LSN). The application records the LSN after its write on the primary and passes it along with the next read.

```sql
-- On the primary, right after the write commits
SELECT pg_current_wal_insert_lsn();   -- e.g. 0/0306EE20

-- On the standby, before the read
WAIT FOR LSN '0/0306EE20' WITH (TIMEOUT '100ms', NO_THROW);
--  status: success | timeout | not in recovery
```

By default it waits for the WAL to be replayed, which is what read-your-writes needs. Without a timeout it waits forever, so set one. `NO_THROW` returns a timeout as a status your code can handle (retry, or read from the primary) instead of an error.

**Who should care.** Application developers using read replicas, and whoever owns the connection pooler.

**The fine print.** `WAIT` must be a top-level command, not inside a function or `DO` block, and should run before anything else in the transaction takes a lock or a snapshot.

## Logical replication without a restart

**The problem.** Logical replication streams row changes to another database, and it is a common route for upgrades and migrations with little downtime. It used to require `wal_level = logical`, and `wal_level` can only change at server start. The default is `replica`, so turning on logical replication meant a restart first, often a scheduling problem.

**What changed.** When `wal_level` is `replica`, PostgreSQL 19 raises the effective level to `logical` automatically when you create the first logical replication slot, and drops it back when the last one is dropped or invalidated ([configuration docs](https://www.postgresql.org/docs/19/runtime-config-wal.html)). A new read-only setting shows what is actually in force:

```sql
SHOW effective_wal_level;
```

**Who should care.** Anyone planning a migration, a change-data-capture feed or a future major upgrade through logical replication.

## Sequences finally travel with logical replication

**The problem.** Logical replication copied table rows but not sequence values, the counters behind `serial` and identity columns. After cutting over to a subscriber, its sequences could hand out IDs that already existed unless someone reset them by hand.

**What changed.** A publication can now include sequences, and the subscriber can copy their values ([docs](https://www.postgresql.org/docs/19/logical-replication-sequences.html)):

```sql
-- On the publisher
CREATE PUBLICATION pub1 FOR ALL SEQUENCES;

-- On the subscriber, to bring all sequence values up to date
ALTER SUBSCRIPTION sub1 REFRESH SEQUENCES;
```

**The fine print.** This is a synchronization you trigger, not a continuous stream. Subscriber values copy at subscription creation and on `REFRESH`, and the docs say they "will become out of sync as the publisher advances them." Run a refresh as part of your cutover steps. The publisher must also be on PostgreSQL 19 or later.

## Autovacuum: parallel index work and a smarter queue

**The problem.** Autovacuum is the background process that cleans dead rows and keeps statistics fresh. On a big table with many indexes, one autovacuum worker processes the indexes one after another. And when several tables need attention, autovacuum used to work through them in catalog order, so a table close to transaction ID wraparound could wait behind tables that only needed routine cleanup.

**What changed.** Two things. First, autovacuum can now use [parallel workers for index vacuuming](https://www.postgresql.org/docs/19/runtime-config-vacuum.html), as manual `VACUUM (PARALLEL ...)` already could. It is off by default (`autovacuum_max_parallel_workers = 0`), so you turn it on:

```ini
# postgresql.conf
autovacuum_max_parallel_workers = 2
```

A per-table storage parameter, `autovacuum_parallel_workers`, can lower it for individual tables. Only indexes larger than `min_parallel_index_scan_size` take part, with one worker per index, so a table needs at least two indexes to benefit.

Second, autovacuum now [ranks tables by a score](https://www.postgresql.org/docs/19/routine-vacuuming.html). Each table gets the highest of five component scores (transaction ID age, multixact age, dead rows, inserted rows, rows changed since the last analyze), each multiplied by a weight that defaults to `1.0`. Wraparound risk climbs steeply, so the tables that most need attention go first. You can see the current scores:

```sql
SELECT * FROM pg_stat_autovacuum_scores;
```

Setting all five `autovacuum_*_score_weight` settings to `0.0` brings back the old order.

**Who should care.** Anyone running tables in the hundreds of gigabytes, or anyone who has ever had a wraparound scare.

## I/O workers that size themselves

PostgreSQL 18 [added an asynchronous I/O subsystem](https://www.postgresql.org/docs/18/release-18.html) that lets a backend queue several reads at once. Its default method, `io_method = worker`, hands that I/O to a pool of background worker processes, and until now one setting, `io_workers`, set the size of the pool. In 19 that setting is gone and the pool [grows and shrinks with demand](https://www.postgresql.org/docs/19/runtime-config-resource.html) between `io_min_workers` (default 2) and `io_max_workers` (default 8). Idle workers exit after `io_worker_idle_timeout` (default 1 minute), and `io_worker_launch_interval` (default 100 ms) stops a short burst from starting too many. For most servers the right action is to do nothing and let it work, and to delete `io_workers` from your config before you upgrade.

## Faster foreign key checks

Every insert into a child table checks that the parent row exists. The [announcement](https://www.postgresql.org/about/news/3449/) says this "in testing made bulk inserts nearly 2x faster." It needs no changes on your side, but treat "nearly 2x" as the project's test result, not a promise for your schema. The [tuning series](/blog/postgres-tuning-101/) shows how to measure before and after with `pg_stat_statements`.

## Before you upgrade

Moving to 19 from any earlier major version needs `pg_upgrade`, a dump and restore, or logical replication. With [`pg_upgrade`](https://www.postgresql.org/docs/19/pgupgrade.html), run it with `--check` first: it runs the checks only and changes no data. It carries most optimizer statistics across, and at the end it tells you to run `vacuumdb --all --analyze-in-stages --missing-stats-only` and then `vacuumdb --all --analyze-only` to fill the gaps.

Then read the migration section of the [release notes](https://www.postgresql.org/docs/19/release-19.html). The items most likely to affect a typical system:

- **JIT is off by default.** The planner's cost estimates for just-in-time compilation proved unreliable. If you run many large analytical queries and relied on JIT, turn it back on and measure.
- **Configuration changes.** `io_workers` is removed (see above). The default `max_locks_per_transaction` went from 64 to 128, and because lock allocation changed, the notes say a custom value must be doubled to keep the same capacity. Parallel `VACUUM` workers now share one cost limit, so a throttled parallel vacuum may run slower than before.
- **Old dumps and string literals.** `standard_conforming_strings` is now always on. Dumps made with an older `pg_dump` from a server with it off won't load correctly, so take dumps with the version 19 tools.
- **Authentication and text search.** RADIUS support is gone, and a successful MD5 password login now logs a warning, so plan your move to SCRAM. If you use full text search or `pg_trgm` in a database with an ICU or builtin locale provider, the notes recommend reindexing those indexes after `pg_upgrade`, because character classification now follows the database's locale provider.

## The takeaway

PostgreSQL 19 is a release about running real systems with less drama. `REPACK (CONCURRENTLY)` fixes bloat without an outage, plan advice gives you a supported way out of a bad plan, `WAIT FOR LSN` makes read replicas safe for read-your-writes, and logical replication is easier to start and now carries sequences. Most of it needs no code changes. Turn on parallel autovacuum where tables are large, take out `io_workers`, decide about JIT, and run `pg_upgrade --check` before the real thing.
