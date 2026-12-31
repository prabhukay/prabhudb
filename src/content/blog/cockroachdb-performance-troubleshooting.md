---
title: 'Troubleshooting CockroachDB performance: EXPLAIN ANALYZE, statement statistics and contention'
description: 'Part 5 of CockroachDB for DBAs: distributed SQL in practice. A top-down method for a slow cluster: find the node and the SQL that use the time, read EXPLAIN and EXPLAIN ANALYZE including distributed plans, query statement statistics and contention events, act on index recommendations, check background jobs, and understand what admission control is telling you.'
pubDate: 2026-12-31
tags: ['cockroachdb', 'cloud', 'sql-tuning', 'troubleshooting']
---

Troubleshooting CockroachDB uses the same discipline as any other database: turn "it is slow" into numbers, find where the time went, find what consumed it, fix one thing and measure again. [PostgreSQL performance tuning 101](/blog/postgres-tuning-101/) sets out that method for a single server. What changes on a cluster is where the time can hide. A statement can be slow because its plan is bad, because it waits on another transaction's lock, because the range it needs lives on a hot node, or because the leaseholder is in another region, and all four look the same from the application.

This last part turns the earlier ones into a working method: architecture from [Part 1](/blog/cockroachdb-architecture-ranges-raft/), hotspots from [Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/), contention and retries from [Part 3](/blog/cockroachdb-transactions-retries/) and locality from [Part 4](/blog/cockroachdb-multi-region/).

## The method, top down

1. **Define the problem.** Which workload, how slow, since when, compared with what. A p99 that went from 20 ms to 400 ms after Tuesday's deploy is a problem you can work; "the database is slow" is not.
2. **Cluster-wide or one node?** Compare CPU and latency per node on the DB Console Metrics dashboards. One node far above the others points to a hotspot or skewed leases ([Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/)). All nodes high points to workload or capacity.
3. **Which SQL used the time?** Rank statement fingerprints by total time (execution count times mean latency), not by mean latency alone.
4. **Why is that statement expensive?** Read its plan with `EXPLAIN ANALYZE`. The answer is usually one of: it reads too many rows (missing or wrong index), it waits (contention), it crosses nodes or regions (distribution or locality), or the plan is based on stale statistics.
5. **Change one thing** that addresses the cause: an index, a query rewrite, a key change, a locality, a transaction boundary.
6. **Measure again** against the baseline from step 1.

## What is running right now

For a "slow right now" call, start with the live statements across the cluster:

```sql
WITH q AS (SHOW CLUSTER STATEMENTS)
SELECT query_id, node_id, user_name, start, application_name,
       distributed, phase, substring(query, 1, 70) AS query
FROM   q
WHERE  application_name NOT LIKE '$ %'   -- built-in clients use names starting with "$ "
ORDER  BY start
LIMIT  20;
```

The oldest `start` values are the long runners. Users see their own statements; seeing everyone's needs the `VIEWACTIVITY` privilege (or `VIEWACTIVITYREDACTED`, which hides constants). To stop one:

```sql
CANCEL QUERY '<query_id from the output above>';
```

Schema changes, backups and restores do not appear in `SHOW STATEMENTS`. They run as jobs, covered below.

## Statement statistics: where the SQL time went

CockroachDB aggregates execution statistics per **statement fingerprint** (the statement with constants replaced), per aggregation interval, and flushes them to system tables periodically (`sql.stats.flush.interval`, default 10 minutes). The DB Console's **SQL Activity** page shows them on its **Statements** and **Transactions** tabs, where you can sort by statement time, rows read, contention time and more.

The same data is in `crdb_internal.statement_statistics`, one of the `crdb_internal` tables the docs mark as supported for production use. Its `metadata` and `statistics` columns are JSON. This query ranks fingerprints by total service time over the last hour:

```sql
SELECT substring(max(metadata->>'query'), 1, 60)                               AS statement,
       sum((statistics->'statistics'->>'cnt')::INT8)                           AS executions,
       sum((statistics->'statistics'->>'cnt')::FLOAT8
           * (statistics->'statistics'->'svcLat'->>'mean')::FLOAT8)             AS total_svc_time,
       max((statistics->'statistics'->'rowsRead'->>'mean')::FLOAT8)            AS max_mean_rows_read,
       sum((statistics->'statistics'->>'fullScanCount')::INT8)                 AS full_scans
FROM   crdb_internal.statement_statistics
WHERE  aggregated_ts > now() - INTERVAL '1 hour'
GROUP  BY fingerprint_id
ORDER  BY total_svc_time DESC
LIMIT  10;
```

How to read it:

- **`total_svc_time`** is the ranking that matters, as with `pg_stat_statements` in PostgreSQL: a statement that runs a million times at 2 ms costs as much as one that runs once for half an hour.
- **`max_mean_rows_read`** far above the rows the statement returns means it reads rows only to discard them: an index problem.
- **`full_scans`** above zero on an OLTP statement is a red flag. The session variable `disallow_full_table_scans` can block such plans for large tables in an application's session once you have fixed them.
- Other useful paths documented for this table include `statistics->'statistics'->>'firstAttemptCnt'` (executions that needed no retry, see [Part 3](/blog/cockroachdb-transactions-retries/)) and `statistics->'execution_statistics'->'contentionTime'->>'mean'`. Execution statistics such as contention time come from sampled executions, so treat them as indicative.

Two access notes. Most other `crdb_internal` objects, and the tables in the `system` database, are treated as "unsafe internals" in current versions: the session variable `allow_unsafe_internals` is `off` by default and queries to them fail unless you turn it on, which the docs reserve for support scenarios. Where a supported `information_schema.crdb_*` view exists, prefer it. And the docs warn that the contents of tables not marked as supported can change between releases without notice, so don't build monitoring on them.

## Reading EXPLAIN

`EXPLAIN` shows the plan without running the statement. A few fields carry most of the information:

```sql
EXPLAIN
SELECT order_id, total
FROM   orders
WHERE  customer_id = 42
AND    status = 'pending';
```

- **`distribution`**: `local` means only the gateway node runs the plan (it may still fetch data from other nodes); `full` means several nodes execute parts of it in parallel and the gateway combines the results.
- **`vectorized`**: whether the vectorized engine is used.
- **`estimated row count`**: the planner's estimate, with the percentage of the table and the age of the statistics, for example "100% of the table; stats collected 19 minutes ago".
- **`table`**: the table and index used, as `orders@orders_customer_idx`.
- **`spans`**: the key ranges scanned. `FULL SCAN` means the whole index.
- **`index join`**: an operator that goes back to the primary index for columns the secondary index does not have ([Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/) shows how `STORING` removes it).
- **`index recommendations`**: when the optimizer sees a better index, the output ends with a count and numbered entries, each with a type (`index creation`, `index replacement`, `unique index replacement`, `index alteration`) and the exact `SQL command` to run. They are on by default (`index_recommendations_enabled`).

`EXPLAIN (VERBOSE)` adds detail, `EXPLAIN (OPT)` shows the optimizer's plan tree, and `EXPLAIN (DISTSQL)` returns a URL to a diagram of the physical plan across nodes. The plan is encoded in the URL fragment, so opening it does not send the plan to a web server.

## Reading EXPLAIN ANALYZE

`EXPLAIN ANALYZE` runs the statement and reports what happened. It really executes it, so an `UPDATE` or `DELETE` changes data; run those on a test copy. The output starts with statement-level lines and then the plan tree with runtime numbers per operator. Its shape is like this (an illustrative outline, not real output):

```text
planning time: <t>
execution time: <t>
distribution: full | local
vectorized: true
rows decoded from KV: <n>
cumulative time spent in KV: <t>
maximum memory usage: <bytes>
network usage: <bytes>
regions: <list>
isolation level: <level>
priority: <priority>
quality of service: <qos>

• <operator, e.g. lookup join, sort>
│ sql nodes: <list>
│ actual row count: <n>
│ estimated row count: <n>
│
└── • scan
      sql nodes: <list>
      kv nodes: <list>
      actual row count: <n>
      KV time: <t>
      KV contention time: <t>
      KV rows decoded: <n>
      KV bytes read: <bytes>
      estimated row count: <n>
      table: orders@orders_customer_idx
      spans: <key spans scanned>
```

What to look for, and what it usually means:

| You see | It usually means | Next step |
|---|---|---|
| `estimated row count` far from `actual row count` | Stale or missing statistics | Check when stats were collected; `CREATE STATISTICS` on the table if needed |
| `KV rows decoded` far above the rows the query returns | Reading rows to throw them away | A better index, or a filter the index can use |
| `spans: FULL SCAN` on a selective query | No usable index | Index the filter columns; check the recommendations |
| High `KV contention time` | Waiting on other transactions' locks | Contention events, below |
| `distribution: full`, many `sql nodes`, high `network usage` on a point lookup | Work spread over nodes that a local plan would do faster | Check the key and index; distributed plans suit large scans, not lookups |
| `regions` lists a remote region for a query that should be local | Leaseholder for the data is elsewhere | Table locality or follower reads ([Part 4](/blog/cockroachdb-multi-region/)) |

`EXPLAIN ANALYZE (DISTSQL)` adds a diagram of the physical plan, which shows how the work was split between nodes. `EXPLAIN ANALYZE (VERBOSE)` adds SQL and KV CPU time, and `EXPLAIN ANALYZE (REDACT)` hides constants when you need to share the output.

## Contention events: who blocked whom, on which key

When `EXPLAIN ANALYZE` or the Statements page shows contention time, the next question is which transaction caused the wait and on which key. CockroachDB records contention events in `crdb_internal.transaction_contention_events`, another table supported for production use. Each row has the blocking and waiting transaction IDs and fingerprint IDs, the waiting statement's fingerprint, `contention_duration`, the contended key (`contending_key`, `contending_pretty_key`), the database, schema, table and index, and a `contention_type` of `LOCK_WAIT` or `SERIALIZATION_CONFLICT`.

Where is the contention, by table and index:

```sql
SELECT database_name, table_name, index_name, contention_type,
       count(*)                 AS events,
       sum(contention_duration) AS total_wait
FROM   crdb_internal.transaction_contention_events
WHERE  collection_ts > now() - INTERVAL '30 minutes'
GROUP  BY database_name, table_name, index_name, contention_type
ORDER  BY total_wait DESC
LIMIT  10;
```

Which keys are hot:

```sql
SELECT table_name, index_name, contending_pretty_key,
       count(*)                 AS events,
       sum(contention_duration) AS total_wait
FROM   crdb_internal.transaction_contention_events
WHERE  collection_ts > now() - INTERVAL '30 minutes'
GROUP  BY table_name, index_name, contending_pretty_key
ORDER  BY total_wait DESC
LIMIT  10;
```

Which transaction fingerprints block which, ignoring events whose blocking transaction has not been resolved yet:

```sql
SELECT encode(blocking_txn_fingerprint_id, 'hex') AS blocking_txn,
       encode(waiting_txn_fingerprint_id, 'hex')  AS waiting_txn,
       count(*)                                   AS events,
       sum(contention_duration)                   AS total_wait
FROM   crdb_internal.transaction_contention_events
WHERE  collection_ts > now() - INTERVAL '30 minutes'
AND    encode(blocking_txn_fingerprint_id, 'hex') != '0000000000000000'
GROUP  BY 1, 2
ORDER  BY total_wait DESC
LIMIT  10;
```

Map the fingerprints to SQL on the DB Console's Transactions tab, or through `crdb_internal.transaction_statistics`, whose `metadata` lists the statement fingerprint IDs of each transaction fingerprint (`metadata->'stmtFingerprintIDs'`), and then `crdb_internal.statement_statistics` for the text.

Things to know about this table:

- **It is expensive to query.** Each query fans out RPCs to every node, so run it while investigating, not from a monitoring loop every few seconds.
- **Collection settings.** `sql.contention.event_store.duration_threshold` (default `0s`, which keeps every event) sets the minimum wait recorded, and the store is capped per node by `sql.contention.event_store.capacity` (default 64 MiB). Fingerprint IDs are resolved in the background every `sql.contention.event_store.resolution_interval` (default `30s`), which is why very recent events can show an all-zeros blocking fingerprint.
- **The fix is in the application.** A single hot key (a counter row, a popular account) needs a design change. Many keys on one index usually mean long transactions or a missing `SELECT FOR UPDATE` ([Part 3](/blog/cockroachdb-transactions-retries/)).

For locks held at this moment, `crdb_internal.cluster_locks` lists them with the table, the key and the holding transaction; it also fans out to every node. The DB Console's **Insights** page flags **High Contention**, **Slow Execution**, **Failed Execution**, **High Retry Count** and **Suboptimal Plan** executions without any SQL, and is the quickest first look.

## Index recommendations

CockroachDB produces index recommendations in three places:

- At the end of `EXPLAIN` output, for one statement.
- In the `index_recommendations` column of `crdb_internal.statement_statistics`, per fingerprint.
- On the **Schema Insights** tab of the Insights page, as **Create Index**, **Replace Index**, **Alter Index** and **Drop Unused Index** insights. How long an index must be unused before it is flagged is set by `sql.index_recommendation.drop_unused_duration`.

```sql
SELECT substring(max(metadata->>'query'), 1, 60) AS statement,
       max(index_recommendations::STRING)         AS recommendations
FROM   crdb_internal.statement_statistics
WHERE  aggregated_ts > now() - INTERVAL '1 day'
AND    array_length(index_recommendations, 1) > 0
GROUP  BY fingerprint_id
LIMIT  20;
```

For index usage, the supported view is `information_schema.crdb_index_usage_statistics`:

```sql
SELECT table_name, index_name, total_reads, last_read
FROM   information_schema.crdb_index_usage_statistics
ORDER  BY total_reads ASC
LIMIT  20;
```

Treat both as leads, not instructions. A recommendation is made for one statement and ignores the write cost the index adds to every insert and update. Before creating one, check that the statement matters (it is near the top of the time ranking) and look at the table's write rate. Before dropping an index with no reads, remember that usage counts cover a limited period and that unique indexes enforce constraints even when no query reads them; make it `NOT VISIBLE` first ([Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/)).

## Background jobs: SHOW JOBS

Schema changes, backups, restores, imports and changefeeds run as jobs and compete with the workload for CPU, disk and network. When latency rises with no change in the application, check what is running:

```sql
WITH j AS (SHOW JOBS)
SELECT job_id, job_type, status, fraction_completed, created,
       substring(description, 1, 60) AS description
FROM   j
WHERE  finished IS NULL
ORDER  BY created;

SHOW AUTOMATIC JOBS;   -- automatic jobs such as table statistics collection
```

`SHOW JOBS` lists running jobs first, then jobs that finished in the last 12 hours; older ones are in `information_schema.crdb_jobs`, subject to `jobs.retention_time`. A heavy job can be paused and resumed later with `PAUSE JOB` and `RESUME JOB`, or stopped with `CANCEL JOB`.

## Admission control basics

When a node is overloaded, CockroachDB does not simply let everything run slower. **Admission control**, enabled by default, puts work into queues by priority before it uses CPU or writes to the storage engine, so that important work and the node itself stay healthy. It covers SQL queries, bulk operations such as imports, `COPY`, backups, restores and schema change backfills, replication work, changefeeds and more. The KV-layer and SQL-response queues are controlled by `admission.kv.enabled`, `admission.sql_kv_response.enabled` and `admission.sql_sql_response.enabled` (all `true` by default); the docs recommend changing them together if at all.

What it means for you:

- **Queueing shows up as latency.** On the DB Console **Overload** dashboard, rising **Runnable goroutines per CPU** points to CPU overload, and **IO Overload** to the storage engine falling behind. The cure is less work or more capacity, not turning admission control off.
- **You can mark work as less important.** `default_transaction_quality_of_service` takes `background`, `regular` (the default) or `critical`; a long report can run as background work so that it yields to the OLTP traffic (example below). `COPY` already defaults to `background` (`copy_transaction_quality_of_service`).
- **It works per node, not cluster-wide.** A single hot node queues its own work; the fix is still the hotspot ([Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/)).
- **It does not reject work.** Long queues mean waits, so very aggressive statement timeouts can lower throughput by cancelling work that has already waited.
- **It does not limit connections.** `server.max_connections_per_gateway` caps non-superuser connections per node; a connection pool in the application is still the right control.

```sql
SET default_transaction_quality_of_service = background;
-- run the report
SET default_transaction_quality_of_service = regular;
```

## A short checklist

| Symptom | First look | Usual cause |
|---|---|---|
| One node hot | Per-node CPU, Top Ranges, `no split key found` logs | Sequential key or hot row ([Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/)) |
| All nodes busy | Statement statistics ranked by total time | A few expensive statements, or a job |
| Many `40001` errors | Retry counts, contention events | Contended transactions ([Part 3](/blog/cockroachdb-transactions-retries/)) |
| Slow from one region only | `regions` in `EXPLAIN ANALYZE` | Table locality ([Part 4](/blog/cockroachdb-multi-region/)) |
| Latency up, nothing changed | `SHOW JOBS`, Overload dashboard | Background job, or admission control queueing |

## Summary

- Work top down: define the problem, find the node, rank SQL by total time, read the plan, change one thing, measure.
- `crdb_internal.statement_statistics` and the SQL Activity pages show where SQL time went; most other `crdb_internal` objects need `allow_unsafe_internals` and should not be used for monitoring.
- In `EXPLAIN ANALYZE`, compare estimated with actual rows, KV rows decoded with rows returned, and check `KV contention time`, `distribution` and `regions`.
- `crdb_internal.transaction_contention_events` names the blocking and waiting transactions and the contended key; query it while investigating, not in a loop.
- Treat index recommendations as leads, check `SHOW JOBS` when latency rises without a cause, and read admission control queueing as a capacity signal.

That completes the series: with ranges, keys, transactions, localities and this method, most CockroachDB performance problems become ones you already know how to solve.

Sources: [EXPLAIN](https://www.cockroachlabs.com/docs/stable/explain) · [EXPLAIN ANALYZE](https://www.cockroachlabs.com/docs/stable/explain-analyze) · [crdb_internal](https://www.cockroachlabs.com/docs/stable/crdb-internal) · [Monitor and analyze transaction contention](https://www.cockroachlabs.com/docs/stable/monitor-and-analyze-transaction-contention) · [Insights page](https://www.cockroachlabs.com/docs/stable/ui-insights-page) · [SHOW STATEMENTS](https://www.cockroachlabs.com/docs/stable/show-statements) · [SHOW JOBS](https://www.cockroachlabs.com/docs/stable/show-jobs) · [Admission control](https://www.cockroachlabs.com/docs/stable/admission-control) · [Cluster settings](https://www.cockroachlabs.com/docs/stable/cluster-settings) · [Session variables](https://www.cockroachlabs.com/docs/stable/session-variables) · [Detect hotspots](https://www.cockroachlabs.com/docs/stable/detect-hotspots)
