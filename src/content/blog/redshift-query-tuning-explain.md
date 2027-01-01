---
title: 'Redshift query tuning: EXPLAIN, redistribution steps, SYS views and workload management'
description: 'Part 4 of Amazon Redshift for DBAs. A top-down method for slow queries: find the expensive work in SYS_QUERY_HISTORY, read the plan and its DS_DIST and DS_BCAST redistribution labels, drill into steps, spills and skew in SYS_QUERY_DETAIL, and then decide whether the fix is the table, the query, workload management, concurrency scaling or the result cache.'
pubDate: 2026-12-31
tags: ['redshift', 'cloud', 'sql-tuning', 'observability']
---

A Redshift performance complaint usually arrives as "the dashboard is slow" or "the nightly job ran two hours late." An OLTP DBA's instinct is to find the slow statement, read its plan, and add an index. Two of those three steps carry over. There are no indexes to add, and the plan tells you less about row access paths than about data movement between slices, which is where most warehouse query time goes.

This part puts together what [Part 1](/blog/redshift-architecture-for-dbas/) and [Part 2](/blog/redshift-distribution-sort-keys/) set up. It uses the SYS monitoring views throughout, because they work on both provisioned clusters and Redshift Serverless, and calls out the provisioned-only STL, STV and SVL views where they still add something. If you know PostgreSQL's `EXPLAIN (ANALYZE, BUFFERS)` from [the PostgreSQL series](/blog/postgres-sql-tuning-explain/), note the first difference now: Redshift's `EXPLAIN` has no `ANALYZE` option. Actual run-time figures come from the system views after the query runs.

## The method

1. **Define the problem** in numbers: which queries or jobs, how slow, since when.
2. **Find where the time went**: in `SYS_QUERY_HISTORY`, split elapsed time into queueing, compiling, planning, lock waits and execution.
3. **Find the statements that consumed it**, grouped by query shape.
4. **Read the plan** with `EXPLAIN` or `SYS_QUERY_EXPLAIN`, looking for redistribution and broadcast.
5. **Read the steps** in `SYS_QUERY_DETAIL`: rows, blocks read, spills, skew, range-restricted scans.
6. **Change one thing** (a key, the query, the workload configuration), then measure the same queries again.

## Step 2 and 3: where the time went

Each user query has one row in `SYS_QUERY_HISTORY`, even when the optimizer runs it as several child queries. All times are in microseconds. Regular users see their own queries; superusers see everyone's.

What is running or waiting right now:

```sql
SELECT query_id, trim(username) AS username, status, start_time,
       round(queue_time / 1e6, 1)     AS queue_s,
       round(execution_time / 1e6, 1) AS exec_s,
       left(trim(query_text), 80)     AS query_text
FROM   sys_query_history
WHERE  status IN ('queued', 'running', 'planning', 'returning')
ORDER  BY start_time;
```

Many queries in `queued` with growing `queue_s` means the problem is capacity or workload management, not any one query. A single long `running` query is a candidate for the plan and step analysis below.

Over a window, group by `generic_query_hash`, which is the same for queries that differ only in their literal values (the equivalent of a normalized statement in `pg_stat_statements`), and rank by total time:

```sql
SELECT generic_query_hash,
       count(*)                                    AS runs,
       round(sum(elapsed_time)   / 1e6, 1)         AS total_s,
       round(avg(elapsed_time)   / 1e6, 2)         AS avg_s,
       round(sum(queue_time)     / 1e6, 1)         AS queue_s,
       round(sum(compile_time)   / 1e6, 1)         AS compile_s,
       round(sum(lock_wait_time) / 1e6, 1)         AS lock_s,
       sum(CASE WHEN result_cache_hit THEN 1 ELSE 0 END) AS cache_hits,
       max(left(trim(query_text), 60))             AS sample_text
FROM   sys_query_history
WHERE  start_time > dateadd(day, -1, getdate())
AND    status = 'success'
GROUP  BY generic_query_hash
ORDER  BY sum(elapsed_time) DESC
LIMIT  15;
```

How to read it:

- **Ranking by total time**, not average, finds the statement that costs the warehouse most: a 2-second dashboard tile run 20,000 times a day outweighs a 10-minute report run once.
- **`queue_s` large compared with execution**: queries are waiting for a slot. Look at workload management and concurrency scaling below before touching SQL.
- **`compile_s` large**: Redshift compiles code for each plan and caches compiled segments, and the docs describe a "composition" technique that keeps compilation off the critical path for new queries. Compile time that stays high for the same query shape run after run is unusual and not something SQL changes fix.
- **`lock_s` large**: the query waited for a relation lock, often behind an `ALTER TABLE`, a `TRUNCATE` or a long write transaction.
- **`cache_hits`**: runs answered from the result cache, which cost almost nothing (see the last section).

`query_text` is truncated at 4,000 characters; `SYS_QUERY_TEXT` holds the full text.

## Step 4: reading the plan

`EXPLAIN [VERBOSE] query` works for `SELECT`, `SELECT INTO`, `CREATE TABLE AS`, `INSERT`, `UPDATE` and `DELETE`. Costs are relative units the planner uses to compare plans, not milliseconds. Operators prefixed `XN` run on the compute nodes. The ones you will see most:

| Operator | What it does | Watch for |
|---|---|---|
| `XN Seq Scan` | Scans a table; filters rows with any `WHERE` predicate | Every scan is a sequential scan; the question is how many blocks it skips |
| `XN Hash Join` / `XN Hash` | Builds a hash table on the inner input, probes it with the outer | The hash can spill to disk |
| `XN Merge Join` | Joins inputs that are distributed and sorted on the join column | "Typically the fastest" join, but needs both keys right |
| `XN Nested Loop` | Compares every row with every row | "Least optimal join"; usually a missing or non-equality join condition |
| `XN HashAggregate` | Grouped aggregation; can spill | Large `rows` estimates |
| `XN Network` | Moves rows: broadcast, distribute, or send to leader | Large data volumes moving between nodes |

This is the documentation's own example, for a join of `event` to `venue` on `venueid`:

```
-- Example plan from the Amazon Redshift EXPLAIN documentation (not from a run here)
XN Hash Join DS_DIST_OUTER  (cost=2.52..58653620.93 rows=8712 width=43)
Hash Cond: ("outer".venueid = "inner".venueid)
->  XN Seq Scan on event  (cost=0.00..87.98 rows=8798 width=23)
->  XN Hash  (cost=2.02..2.02 rows=202 width=22)
->  XN Seq Scan on venue  (cost=0.00..2.02 rows=202 width=22)
```

The join line carries the label that matters most: `DS_DIST_OUTER`, which means the outer table is redistributed across the network at query time. The large jump in cost between the scans and the join comes from that movement.

### Redistribution labels

| Label | Meaning | Verdict and fix |
|---|---|---|
| `DS_DIST_NONE` | Slices are collocated; no movement | Good |
| `DS_DIST_ALL_NONE` | Inner table is `DISTSTYLE ALL`; no movement | Good |
| `DS_DIST_INNER` | Inner table is redistributed | Costly; distribute the inner table on the join key |
| `DS_DIST_OUTER` | Outer table is redistributed | Costly; distribute the outer table on the join key |
| `DS_BCAST_INNER` | A copy of the whole inner table goes to every node | "Not good"; usually the tables are not joined on their distribution keys |
| `DS_DIST_BOTH` | Both tables are redistributed | "Not good"; same cause |
| `DS_DIST_ALL_INNER` | Inner table redistributed to a single slice because the outer is `ALL` | "Not good": the join runs serially on one node; don't make the outer (larger) table `ALL` |

The fixes all come back to [Part 2](/blog/redshift-distribution-sort-keys/): distribute the large tables on their most important join column, and use `ALL` only for inner-side tables that can't be collocated. A broadcast of a small dimension is acceptable; a broadcast of a 200-million-row table is the problem. The `rows` and `width` on the broadcast table's scan tell you which you have.

Other things to look for in the plan:

- **A join column wrapped in a function or cast**, such as `ON a.id::varchar = b.code`. It prevents a collocated join even when both tables are distributed on those columns. Fix the data types so the join compares like with like.
- **Filters on columns that are not the sort key**. The plan does not show block skipping; the step metrics below do.
- **`XN Nested Loop`** in a query that should be an equality join: check for a missing join condition.

For a query that already ran, `SYS_QUERY_EXPLAIN` stores its plan, one row per plan node, with `plan_node` holding the node text and `plan_info` the join conditions and filters:

```sql
SELECT plan_node_id, plan_parent_id, trim(plan_node) AS plan_node, trim(plan_info) AS plan_info
FROM   sys_query_explain
WHERE  query_id = 12345           -- from SYS_QUERY_HISTORY
ORDER  BY child_query_sequence, plan_node_id;
```

This is the plan that actually ran, which can differ from an `EXPLAIN` you run later if statistics or keys changed in between.

## Step 5: what the steps did

`SYS_QUERY_DETAIL` has run-time metrics for each child query, stream, segment and step. The level is encoded in the IDs: a step-level row has a valid `step_id`, while segment, stream and child-query summary rows have `step_id = -1` (and `segment_id = -1` for streams and child queries). The step-level view of one query:

```sql
SELECT child_query_sequence AS cq, stream_id, segment_id, step_id,
       trim(step_name)  AS step,
       trim(table_name) AS table_name,
       input_rows, output_rows, blocks_read,
       is_rrscan,
       data_skewness, time_skewness,
       spilled_block_local_disk, spilled_block_remote_disk,
       trim(alert)      AS alert
FROM   sys_query_detail
WHERE  query_id = 12345
AND    step_id <> -1
ORDER  BY cq, stream_id, segment_id, step_id;
```

What the columns tell you:

- **`blocks_read` and `output_rows` on `scan` steps.** A scan that reads most of a large table's blocks to output a few rows is not skipping blocks.
- **`is_rrscan`**: `t` means a range-restricted scan was used, that is, block min/max metadata could restrict the scan. A large scan with `f` and a selective filter means the filter is not on a usable sort key, or the table is badly unsorted ([Part 5](/blog/redshift-maintenance-vacuum-analyze-mvs/)).
- **`step_name` of `broadcast` or `distribute`** with large `input_rows`: the redistribution from the plan, now with real row counts.
- **`spilled_block_local_disk` and `spilled_block_remote_disk`**: blocks spilled to local disk or to Amazon S3. Spills come from hash joins, aggregates and sorts that did not fit in memory, usually because too many rows reach them. Filter earlier, select fewer columns, or fix the join.
- **`data_skewness` and `time_skewness`**: 0 to 100 percent; the higher, the more unbalanced the work across slices. High data skew on a scan points at distribution skew in the table ([Part 2](/blog/redshift-distribution-sort-keys/)).
- **`alert`**: the description of any alert event Redshift raised for the step.
- **`step_attribute`** (not selected above) reads `multi-dimensional` when a scan used a multidimensional data layout sort key.

Note that `start_time`, `end_time` and `duration` are recorded at segment level even on step rows, so compare durations between segments, not between steps of one segment.

To find which recent queries spilled, use the segment-level rows (`step_id = -1` with a valid `segment_id`) so each block is counted once:

```sql
SELECT query_id,
       sum(spilled_block_local_disk)  AS local_spill_blocks,
       sum(spilled_block_remote_disk) AS remote_spill_blocks
FROM   sys_query_detail
WHERE  start_time > dateadd(day, -1, getdate())
AND    step_id = -1
AND    segment_id <> -1
GROUP  BY query_id
HAVING sum(spilled_block_local_disk) + sum(spilled_block_remote_disk) > 0
ORDER  BY sum(spilled_block_local_disk) + sum(spilled_block_remote_disk) DESC
LIMIT  20;
```

Join the result to `SYS_QUERY_HISTORY` on `query_id` for the text and elapsed time. Don't join SYS views to STL views on query IDs: `query_id` in the SYS views and `query` in the STL views are different identifiers.

## Workload management on provisioned clusters

When the problem is queueing, look at workload management (WLM). Clusters on the default parameter group use **automatic WLM**: Redshift sets concurrency and memory per query based on what is running, with lower concurrency when heavy queries are present. You can define up to eight queues (service classes 100 to 107), route queries to them by user group or query group, and give each queue a **priority**: `HIGHEST`, `HIGH`, `NORMAL` (the default), `LOW` or `LOWEST`, plus `CRITICAL` for superusers, of which only one can run at a time.

Check that automatic WLM is on (a row back means it is) and what is in the queues now:

```sql
-- Provisioned only
SELECT * FROM stv_wlm_service_class_config WHERE service_class >= 100;

SELECT query, service_class, query_priority, state
FROM   stv_wlm_query_state
ORDER  BY service_class;
```

A superuser can change the priority of a running or queued query, or of a session. `CHANGE_QUERY_PRIORITY` takes the `query` ID from `STV_WLM_QUERY_STATE` (a provisioned-view ID, not the SYS `query_id`):

```sql
SELECT change_query_priority(1076, 'High');
SELECT change_session_priority(30311, 'Lowest');   -- the pid of the session
```

To let a non-superuser do this, wrap the function in a `SECURITY DEFINER` stored procedure and grant execute on it.

**Short query acceleration** (SQA) runs short queries in a dedicated space so they don't wait behind long ones. It is on by default, with a dynamic maximum runtime the docs recommend keeping (you can fix it at 1 to 20 seconds). Only read-only queries and `CREATE TABLE AS` are eligible. SQA uses service class 14; a row from `stv_wlm_service_class_config WHERE service_class = 14` means it is enabled. `SYS_QUERY_HISTORY.short_query_accelerated` shows which queries it picked up, and `service_class_name` and `query_priority` show where each query ran.

**Query monitoring rules** act on runaway queries per queue: for example, log or lower the priority of a query that spills more than a set number of blocks (`query_temp_blocks_to_disk`), or abort one that runs too long (`query_execution_time`).

## Workload management on Serverless

Serverless manages concurrency and resources itself. It has no priorities, no concurrency or memory settings, no SQA settings and no concurrency scaling configuration; `service_class_id` reads -1 and `query_priority` and `short_query_accelerated` are empty in `SYS_QUERY_HISTORY`. What you can configure:

- **Capacity**: base capacity, Max capacity and the price-performance target ([Part 1](/blog/redshift-architecture-for-dbas/)). Persistent queueing on Serverless is a capacity question.
- **Query queues with monitoring rules**: up to eight queues, assigned by user role and query group, each with rules whose action is `log` or `abort` (25 rules in total, up to three predicates each). The `hop` and `change_query_priority` actions are not supported.

## Concurrency scaling

On provisioned clusters, concurrency scaling adds temporary cluster capacity when queues build up. You enable it per WLM queue by setting **Concurrency Scaling mode** to `auto`; `max_concurrency_scaling_clusters` limits how many scaling clusters can run, with a default of one. Besides read queries, it supports `COPY`, `INSERT`, `DELETE`, `UPDATE`, `CREATE TABLE AS`, `VACUUM`, manual materialized view refresh and automatic vacuum, with writes only on RA3 and RG nodes. It does not run queries on tables with interleaved sort keys, temporary tables or tables with identity columns (for writes), among other limits.

`SYS_QUERY_HISTORY.compute_type` shows where a provisioned query ran: `primary` for the main cluster, `primary-scale` for a concurrency scaling cluster:

```sql
SELECT trim(compute_type) AS compute_type, count(*) AS queries,
       round(avg(queue_time) / 1e6, 2) AS avg_queue_s
FROM   sys_query_history
WHERE  start_time > dateadd(day, -1, getdate())
GROUP  BY 1;
```

If queue time stays high and almost nothing runs as `primary-scale`, check whether the busy queue has scaling enabled and whether its queries are eligible. Scaling clusters are billed, so watch the usage before raising the limit.

## The result cache

Redshift caches some query results on the leader node and returns them without running the query when the user has permission on the objects, the tables have not changed, the query uses no function evaluated on each run (such as `GETDATE`), references no Spectrum external table, the relevant configuration is unchanged, and the query text "syntactically matches the cached query." Large results may not be cached.

`SYS_QUERY_HISTORY.result_cache_hit` marks cached answers, and `result_cache_query_id` names the query that produced them. Two practical consequences:

- **Benchmarks lie unless you turn it off.** Run `SET enable_result_cache_for_session TO off;` before timing a query, or the second run measures the cache.
- **Dashboards benefit from stable SQL.** Tiles that embed `GETDATE()` or the current timestamp in the query text never hit the cache. Passing the date as a literal value, rounded to the refresh interval, lets repeated runs match.

## Putting it together

A typical investigation, in order:

1. Run the `generic_query_hash` ranking for the problem window. If queue time dominates, go to WLM, Serverless capacity or concurrency scaling.
2. For the top shapes, take one `query_id` and read `SYS_QUERY_EXPLAIN`. Note every `DS_BCAST_INNER`, `DS_DIST_BOTH` and `DS_DIST_ALL_INNER`, and the size of the table being moved.
3. Read the step rows in `SYS_QUERY_DETAIL`: blocks read versus rows out on scans, `is_rrscan`, spills, skew.
4. Fix the cause: a distribution key for movement, a sort key or vacuum for unrestricted scans, the query for spills and nested loops, the table for skew.
5. Re-run the same ranking over a comparable window and compare total and average time for those hashes.

## Summary

- Rank work in `SYS_QUERY_HISTORY` by total `elapsed_time` per `generic_query_hash`, and split it into queue, compile, lock and execution time before tuning SQL.
- `EXPLAIN` has no `ANALYZE`; read the redistribution label on each join, aiming for `DS_DIST_NONE` or `DS_DIST_ALL_NONE`, and use `SYS_QUERY_EXPLAIN` for the plan that actually ran.
- `SYS_QUERY_DETAIL` shows real rows, blocks read, range-restricted scans, spills and skew per step, on provisioned and Serverless alike.
- Provisioned clusters tune queueing with automatic WLM, priorities, SQA, query monitoring rules and concurrency scaling; Serverless with capacity settings and queues whose rules log or abort.
- The result cache answers repeated identical queries; turn it off for benchmarks and keep dashboard SQL stable to benefit from it.

Next, Part 5 covers keeping tables healthy: automatic and manual VACUUM and ANALYZE, materialized views with automatic refresh and query rewrite, snapshots, and a weekly health check.

Sources: [EXPLAIN](https://docs.aws.amazon.com/redshift/latest/dg/r_EXPLAIN.html) · [Evaluating query plans: data redistribution](https://docs.aws.amazon.com/redshift/latest/dg/c_data_redistribution.html) · [SYS_QUERY_HISTORY](https://docs.aws.amazon.com/redshift/latest/dg/SYS_QUERY_HISTORY.html) · [SYS_QUERY_DETAIL](https://docs.aws.amazon.com/redshift/latest/dg/SYS_QUERY_DETAIL.html) · [SYS_QUERY_EXPLAIN](https://docs.aws.amazon.com/redshift/latest/dg/SYS_QUERY_EXPLAIN.html) · [System tables and views reference](https://docs.aws.amazon.com/redshift/latest/dg/cm_chap_system-tables.html) · [Amazon Redshift performance](https://docs.aws.amazon.com/redshift/latest/dg/c_challenges_achieving_high_performance_queries.html) · [Automatic WLM](https://docs.aws.amazon.com/redshift/latest/dg/automatic-wlm.html) · [Query priority](https://docs.aws.amazon.com/redshift/latest/dg/query-priority.html) · [CHANGE_QUERY_PRIORITY](https://docs.aws.amazon.com/redshift/latest/dg/r_CHANGE_QUERY_PRIORITY.html) · [CHANGE_SESSION_PRIORITY](https://docs.aws.amazon.com/redshift/latest/dg/r_CHANGE_SESSION_PRIORITY.html) · [Short query acceleration](https://docs.aws.amazon.com/redshift/latest/dg/wlm-short-query-acceleration.html) · [Setting query queues (Serverless)](https://docs.aws.amazon.com/redshift/latest/mgmt/serverless-workgroup-query-queues.html) · [Concurrency scaling](https://docs.aws.amazon.com/redshift/latest/dg/concurrency-scaling.html) · [enable_result_cache_for_session](https://docs.aws.amazon.com/redshift/latest/dg/r_enable_result_cache_for_session.html)
