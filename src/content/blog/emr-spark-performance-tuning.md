---
title: 'Spark performance tuning on Amazon EMR: the Spark UI, executors, AQE, joins and S3 writes'
description: 'Part 6 of Amazon EMR, from first cluster to production. A Spark UI method, how EMR sizes executors and YARN containers, Adaptive Query Execution in Spark 4.x, broadcast joins, file layout, S3 committers, caching and Python UDF cost, with a worked example of one slow join.'
pubDate: 2026-12-31
tags: ['emr', 'sql-tuning', 'python', 'cloud']
---

A slow Spark job and a slow SQL statement have more in common than the tooling suggests. Both run a plan of operators, both spend most of their time in a few of them, and both get faster when the expensive operator does less work. The difference is that Spark spreads the plan over many machines, so "where did the time go" has a second question attached: on which tasks.

This part starts with a method built on the Spark UI, then covers the settings that matter on EMR, and ends with a worked example. It assumes `emr-spark-8.2.0` (Spark 4.1.3) from [Part 1](/blog/emr-how-it-works/); the ideas apply equally to Spark 3.5 on `emr-7.x`.

## The method: find the stage, then the task

[Part 2](/blog/emr-first-cluster-ec2/) showed how to open the Spark UI and the persistent Spark History Server. Every investigation takes the same path through it:

1. **Jobs tab.** Each action (`count`, `write`, `collect`) starts a job. Find the job that took the time.
2. **Stages tab.** Jobs split into stages at every shuffle. Find the longest stage: that is your expensive operator.
3. **Stage detail page.** Read the summary metrics for all tasks and compare the slowest task with a typical one.
4. **SQL tab.** It shows each query as a graph of operators "with its metrics inline", and a **Details** link with "the parsed, analyzed, and optimized logical plans together with the physical plan". This is your `EXPLAIN`.

The stage metrics that matter most, with the Spark documentation's definitions:

| Metric | What it tells you |
|---|---|
| Duration | How long each task ran. A long tail means skew or a slow node. |
| GC time | "The total JVM garbage collection time." High GC against duration means executors are short of heap. |
| Shuffle Read Size / Records | Bytes this stage pulled from the previous one, local and remote. |
| Shuffle spill (disk) | "The size of the serialized form of the data on disk." A sort or aggregation did not fit in memory. |
| Peak execution memory | "The maximum memory used by the internal data structures created during shuffles, aggregations and joins." |

**Skew shows up as a gap between the maximum and the typical task.** Databricks' guide to the stage page puts it as "If the Max duration exceeds the 75th percentile by 50% or more, the stage might have skew." Check shuffle read size too: a maximum in gigabytes against a median in megabytes means one key gets far more rows than the rest.

The database mapping: a stage is a group of plan operators between two redistributions; a shuffle (`Exchange` in the plan) is redistribution between parallel query servers; task skew is a hot key; a broadcast hash join is a hash join that builds on the small table and copies it to every worker; spill to disk is a sort area spilling to temp.

## Executors and the YARN memory model

On EMR on EC2, YARN allocates containers and each Spark executor runs in one. The container holds:

- `spark.executor.memory`, the JVM heap. Inside it, `spark.memory.fraction` (default `0.6`) of "(heap space - 300MB)" is shared by execution (shuffles, joins, sorts) and cached data.
- `spark.executor.memoryOverhead`, for "VM overheads, interned strings, other native overheads". Unset, it is the heap times `spark.executor.memoryOverheadFactor` (default `0.10`), with a minimum of 384 MiB.

Heap plus overhead, times executors per node, must fit in `yarn.nodemanager.resource.memory-mb`, the memory YARN offers on the node. Check both on a core node:

```bash
grep -A1 'yarn.nodemanager.resource.memory-mb' /etc/hadoop/conf/yarn-site.xml
grep -E 'spark\.(executor|driver)\.(memory|cores)|dynamicAllocation' /etc/spark/conf/spark-defaults.conf
```

### What EMR sets for you

EMR does not leave Spark's defaults in place. The release guide says `spark.executor.memory` and `spark.executor.cores` are "determined by the core and task instance types in the cluster", and `spark.dynamicAllocation.enabled` defaults to `true` from EMR 4.4.0, with the shuffle service configured automatically. Dynamic allocation adds and removes executors as pending tasks change, which suits a cluster that runs one job after another.

If one job owns the whole cluster, `maximizeResourceAllocation` sizes executors to the largest that fits a node:

```json
[
  { "Classification": "spark", "Properties": { "maximizeResourceAllocation": "true" } }
]
```

EMR then sets `spark.executor.memory`, `spark.executor.cores`, `spark.driver.memory`, `spark.default.parallelism` (twice the CPU cores available to YARN containers) and, unless you explicitly enable dynamic allocation, `spark.executor.instances`. The guide warns against it on clusters that also run HBase, and says to configure custom settings for instance fleet clusters.

### Sizing by hand

Set sizes per job, not per cluster:

```bash
spark-submit \
  --conf spark.executor.cores=4 \
  --conf spark.executor.memory=14g \
  --conf spark.executor.memoryOverhead=2g \
  s3://amzn-s3-demo-bucket/jobs/enrich_orders.py
```

More cores per executor means more tasks share one heap, so each task gets less memory and GC pauses grow. If GC time is a large share of task time, or tasks spill heavily, give each task more memory: fewer cores per executor or a larger heap. [Part 8](/blog/emr-troubleshooting/) covers containers that YARN kills for exceeding their limit. On EMR Serverless there is no YARN, but the same `spark.executor.*` properties go in the job run's Spark parameters, as in [Part 3](/blog/emr-serverless-spark-jobs/).

## Adaptive Query Execution in Spark 4.x

AQE re-optimizes the plan during execution "using runtime statistics". After each shuffle Spark knows the real size of every partition, so it can correct the optimizer's estimates. It is on by default:

| Property | Default | What it does |
|---|---|---|
| `spark.sql.adaptive.enabled` | `true` | Turns AQE on |
| `spark.sql.shuffle.partitions` | `200` | Partitions for shuffles in joins and aggregations |
| `spark.sql.adaptive.coalescePartitions.enabled` | `true` | Merges small shuffle partitions |
| `spark.sql.adaptive.advisoryPartitionSizeInBytes` | 64 MB | Target size when coalescing or splitting |
| `spark.sql.adaptive.coalescePartitions.parallelismFirst` | `true` | Ignores the advisory size, keeps only a 1 MB minimum |
| `spark.sql.adaptive.skewJoin.enabled` | `true` | Splits skewed partitions in sort-merge joins |
| `spark.sql.adaptive.skewJoin.skewedPartitionFactor` | `5.0` | Skewed means over 5 times the median ... |
| `spark.sql.adaptive.skewJoin.skewedPartitionThresholdInBytes` | 256 MB | ... and over 256 MB |

What follows in practice:

- **Start with enough shuffle partitions and let AQE coalesce.** Too many costs little once AQE merges them; too few leaves oversized partitions. The Spark documentation recommends `parallelismFirst=false` on busy clusters, so AQE coalesces to the 64 MB target instead of creating many tiny tasks.
- **Skew handling covers sort-merge joins only**, and only partitions over both thresholds. A hot key in a `groupBy` is not split; salt the key or pre-aggregate.
- **AQE can turn a sort-merge join into a broadcast join** when one side's runtime size is under the broadcast threshold. That "is not as efficient as planning a broadcast hash join in the first place", but it skips sorting both sides.

## Joins: broadcast the small side

When one side of a join is small, Spark can copy it to every executor and join without shuffling the large side. The planner does this when it estimates a side under `spark.sql.autoBroadcastJoinThreshold`, 10 MB by default (`-1` disables it). Dimension tables of tens of megabytes are common, so Spark often shuffles a huge fact table rather than broadcast them. Raise the threshold for one job, or use a hint:

```sql
SELECT /*+ BROADCAST(c) */ o.order_id, o.amount, c.segment
FROM   orders o JOIN customers c ON o.customer_id = c.customer_id;
```

```python
from pyspark.sql.functions import broadcast
enriched = orders.join(broadcast(customers), "customer_id")
```

The broadcast table sits in memory on the driver and every executor, so keep it to a size you have tested. Spark does not guarantee hints (the others are `MERGE`, `SHUFFLE_HASH` and `SHUFFLE_REPLICATE_NL`), so check the plan for `BroadcastHashJoin` against `SortMergeJoin` in the SQL tab or with `df.explain("formatted")`.

## File layout and the small-file problem

Spark reads less when data is laid out for the query, the same reason you partition a large Oracle table:

- **Columnar formats.** Parquet, or Iceberg over Parquet as in [Part 5](/blog/emr-iceberg-cdc-merge/), lets Spark read only the named columns and skip row groups by min/max statistics.
- **Partition by what queries filter on**, usually a date, so filters become partition pruning. A high-cardinality partition column creates thousands of tiny directories.
- **Avoid small files.** On read, Spark packs files into partitions up to `spark.sql.files.maxPartitionBytes` (128 MB) and charges each file an open cost of `spark.sql.files.openCostInBytes` (4 MB). Ten thousand 1 MB files cost far more than eighty 128 MB files, in S3 requests as well as tasks.

Small files come from the writer: each task writes at least one file per output partition it touches, so 200 tasks writing 30 dates can produce 6,000 files. Control it at the write:

```python
(enriched
   .repartition("order_date")                 # one task per date
   .write
   .option("maxRecordsPerFile", 5_000_000)    # cap very large files
   .partitionBy("order_date")
   .mode("overwrite")
   .parquet("s3://amzn-s3-demo-bucket/curated/orders_enriched/"))
```

`repartition` shuffles and can raise or lower the partition count; `coalesce(n)` only merges partitions, without a shuffle, so it is cheaper but can leave tasks uneven. `spark.sql.files.maxRecordsPerFile` defaults to `0`, no limit. In SQL, the `REBALANCE` hint evens out partition sizes before a write.

## Writing to S3: committers

The classic Hadoop commit renames files from a temporary directory into place, and on S3 a rename is a copy and a delete per object. EMR avoids it, and how depends on the connector ([Part 1](/blog/emr-how-it-works/) covered the switch):

- **EMRFS** (before `emr-7.10.0`). The EMRFS S3-optimized committer, `spark.sql.parquet.fs.optimized.committer.optimization-enabled`, is "the default setting with Amazon EMR 5.20.0 and later" and covers Parquet, ORC and text formats from 6.4.0. It is not used for custom partition locations set with `ALTER TABLE`.
- **S3A** (`emr-7.10.0` and later, and all of `emr-spark-8.x`). "From EMR 6.15.0 onwards, MagicCommitProtocol becomes the default FileCommitProtocol for Spark when utilizing the S3A filesystem." It uses the MagicV2 committer, which writes files to the output location at task commit.

Two consequences for S3A. If a job fails, "any files committed by the successful tasks will still be visible in the destination path", so clean the path before rerunning into it, or write Iceberg tables, which commit atomically. And a killed JVM can leave incomplete multipart uploads; S3A has no periodic cleanup, so the migration guide says to add an S3 lifecycle rule for them.

## Caching

`df.cache()` keeps a DataFrame in executor storage memory after its first action. It pays when one DataFrame feeds several actions, such as a cleaned staging set written to three outputs, and wastes memory that joins and sorts could use when it feeds one. The Executors tab shows storage memory per executor; call `unpersist()` when finished.

## Python UDFs, pandas UDFs and built-ins

Built-in functions run in the executor JVM, so PySpark and Scala perform about the same. A Python UDF sends rows to a Python process and back, serialized with Pickle, and AWS's Spark tuning guide calls that cost "very high". In its test on ten million rows, a plain Python UDF took 3.20 seconds, a pandas UDF 0.59 seconds and the same expression in Spark SQL 0.087 seconds.

So prefer, in order: a built-in function from `pyspark.sql.functions` (most UDFs in extract jobs reimplement `regexp_replace`, `to_date` or `when`); a pandas UDF (`@pandas_udf`), which uses Apache Arrow for "vectorized operations"; or an Arrow-optimized Python UDF with `useArrow=True`. In the plan, `BatchEvalPython` is a pickled UDF and `ArrowEvalPython` an Arrow one.

## Worked example: one slow join

A nightly job enriches orders with customer attributes after the extract in [Part 4](/blog/emr-spark-jdbc-database-extract/). `orders` is a large Parquet table; `customers` is about 60 MB of Parquet. The job has crept from 25 to 70 minutes.

**What the UI shows.** The write job holds almost all the time, and one stage of it most of the 70 minutes. On its detail page:

- The stage before it wrote shuffle data about the size of `orders`: the whole fact table is being redistributed.
- Median task duration is about half a minute, the maximum near 30 minutes, and the maximum shuffle read is in gigabytes against a median in tens of megabytes. One marketplace account places most orders, and its `customer_id` lands in one partition.
- The slow tasks spill to disk.

The SQL tab shows `SortMergeJoin` with `Exchange hashpartitioning(customer_id, 200)` under both sides. `customers` was above the 10 MB threshold at plan time and at runtime, so AQE did not convert the join. In database terms, a hash join that should have built on the small table redistributed both sides instead, with a hot key on top.

**The fix.** Broadcasting `customers` removes the shuffle of `orders`, and with it the skew, because the fact side no longer moves:

```bash
spark-submit \
  --conf spark.sql.autoBroadcastJoinThreshold=104857600 \
  --conf spark.sql.adaptive.coalescePartitions.parallelismFirst=false \
  s3://amzn-s3-demo-bucket/jobs/enrich_orders.py
```

The 100 MB threshold applies to this job only. A `BROADCAST` hint in the code does the same and records the intent. Afterwards the SQL tab shows `BroadcastHashJoin`, the large shuffle is gone, and the slowest task is close to the median. Compare the same two numbers before and after: total job time and the time of the stage you changed. If `customers` outgrows what you are willing to broadcast, keep the sort-merge join and deal with the hot key by salting it or joining that customer separately.

## Summary

- Work top down in the Spark UI: slowest job, slowest stage, then the gap between maximum and typical task.
- A YARN container holds heap plus overhead (10% by default, at least 384 MiB); EMR sizes executors from instance types and enables dynamic allocation.
- AQE is on by default: give it enough shuffle partitions to coalesce, and remember skew handling covers sort-merge joins only.
- Broadcast small dimension tables; 10 MB is often too low a threshold.
- Write fewer, larger, well-partitioned files; on S3A, clean up after a failed write.
- Prefer built-ins to pandas UDFs, and pandas UDFs to Python UDFs.

Next, Part 7 covers cost and scaling: managed scaling, instance fleets, Spot, Graviton and EMR Serverless capacity.

Sources: [Spark Web UI](https://spark.apache.org/docs/latest/web-ui.html) · [Spark SQL performance tuning](https://spark.apache.org/docs/latest/sql-performance-tuning.html) · [Spark configuration](https://spark.apache.org/docs/latest/configuration.html) · [Apache Arrow in PySpark](https://spark.apache.org/docs/4.1.0/api/python/tutorial/sql/arrow_pandas.html) · [Configure Spark on Amazon EMR](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark-configure.html) · [EMRFS S3-optimized committer requirements](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark-committer-reqs.html) · [EMR Spark MagicCommitProtocol](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark-magic-commit-protocol.html) · [S3A MagicV2 committer](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/s3a-magicv2-committer.html) · [Migration guide: EMRFS to S3A](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-s3a-migrate.html) · [Optimize user-defined functions](https://docs.aws.amazon.com/prescriptive-guidance/latest/tuning-aws-glue-for-apache-spark/optimize-user-defined-functions.html) · [Container killed by YARN for exceeding memory limits](https://repost.aws/knowledge-center/emr-spark-yarn-memory-limit) · [Spark UI guide: long stage page](https://docs.databricks.com/aws/en/optimizations/spark-ui-guide/long-spark-stage-page.md)
