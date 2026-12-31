---
title: 'Iceberg on EMR: from a snapshot to a table that keeps up with change data'
description: 'Part 5 of Amazon EMR, from first cluster to production. Turning Iceberg on, a Glue Data Catalog catalog for Spark, loading the Part 4 snapshot, applying insert, update and delete records with MERGE INTO after keeping only the latest change per key, copy-on-write versus merge-on-read, time travel, and the maintenance procedures every Iceberg table needs.'
pubDate: 2026-12-31
tags: ['emr', 'dataops', 'replication', 'oracle', 'python']
---

[Part 4](/blog/emr-spark-jdbc-database-extract/) left a consistent Parquet copy of `SALES.ORDERS` in S3, taken at one Oracle SCN. A copy is only useful for a day. To keep it current you need to apply the source's inserts, updates and deletes, and plain Parquet files cannot take an update or a delete without rewriting folders by hand.

Apache Iceberg is a table format that adds what a DBA expects from a table on top of files in S3: atomic commits, row-level `MERGE`, `UPDATE` and `DELETE`, schema evolution, and snapshots you can query back in time. This part turns it on in EMR, registers a table in the AWS Glue Data Catalog, loads the snapshot and applies change records to it.

## Turning Iceberg on

**EMR on EC2, `emr-7.x`.** Iceberg is part of the release (`emr-7.14.0` ships Iceberg 1.10.1 with Spark 3.5.8). You enable it with the `iceberg-defaults` classification at cluster creation, and set the catalog in `spark-defaults` at the same time:

```json
[
  {
    "Classification": "iceberg-defaults",
    "Properties": { "iceberg.enabled": "true" }
  },
  {
    "Classification": "spark-defaults",
    "Properties": {
      "spark.sql.extensions": "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
      "spark.sql.catalog.lake": "org.apache.iceberg.spark.SparkCatalog",
      "spark.sql.catalog.lake.type": "glue",
      "spark.sql.catalog.lake.warehouse": "s3://amzn-s3-demo-bucket/lake/"
    }
  }
]
```

Save it as `iceberg.json` and pass `--configurations file://iceberg.json` to `aws emr create-cluster` as in [Part 2](/blog/emr-first-cluster-ec2/).

What each line does:

- `spark.sql.extensions` loads Iceberg's SQL extensions. `MERGE INTO`, `UPDATE`, row-level `DELETE` and the `CALL` procedures need them.
- `spark.sql.catalog.lake` defines a Spark catalog named `lake`, implemented by Iceberg's `SparkCatalog`.
- `type=glue` tells Iceberg to keep table metadata pointers in the AWS Glue Data Catalog. Iceberg's Spark configuration also accepts the longer form `catalog-impl=org.apache.iceberg.aws.glue.GlueCatalog`.
- `warehouse` is the S3 prefix under which new tables get their data and metadata folders.

Tables are then addressed as `lake.<glue database>.<table>`. The EMR guide warns that the Glue database must exist before you create a table in it:

```bash
aws glue create-database --database-input '{"Name": "sales"}'
```

**EMR Serverless.** The EMR Serverless guide adds the Iceberg runtime jar and uses the `catalog-impl` form. In `sparkSubmitParameters`:

```text
--conf spark.jars=/usr/share/aws/iceberg/lib/iceberg-spark3-runtime.jar
--conf spark.sql.extensions=org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions
--conf spark.sql.catalog.lake=org.apache.iceberg.spark.SparkCatalog
--conf spark.sql.catalog.lake.catalog-impl=org.apache.iceberg.aws.glue.GlueCatalog
--conf spark.sql.catalog.lake.warehouse=s3://amzn-s3-demo-bucket/lake/
--conf spark.hadoop.hive.metastore.client.factory.class=com.amazonaws.glue.catalog.metastore.AWSGlueDataCatalogHiveClientFactory
```

The job role needs Glue Data Catalog permissions on the `sales` database and its tables, and S3 permissions on the warehouse prefix.

**`emr-spark-8.x`.** The `emr-spark-8.2.0` cluster from Part 2 includes Iceberg 1.11.0, and the 8.x release pages still list the `iceberg-defaults` classification. They describe no separate enablement step, and the Serverless guide above gives its jar path without naming a release, so test the same settings on your label before you rely on them. Three differences matter here: `emr-spark-8.1` and later support the Iceberg v3 table spec, ANSI SQL mode is on by default, and the `emr-spark-8.2.0` notes list a known issue on EC2 where Iceberg catalogs defined in `spark-defaults` fail under Lake Formation fine-grained access control, with removing `catalog-impl` as the workaround.

## Create the table

```sql
CREATE TABLE lake.sales.orders (
  order_id         BIGINT,
  customer_id      BIGINT,
  status           STRING,
  amount           DECIMAL(12,2),
  order_ts         TIMESTAMP,
  updated_ts       TIMESTAMP,
  last_change_seq  DECIMAL(38,0),
  last_commit_ts   TIMESTAMP)
USING iceberg
PARTITIONED BY (days(order_ts))
TBLPROPERTIES (
  'format-version'    = '2',
  'write.merge.mode'  = 'merge-on-read',
  'write.update.mode' = 'merge-on-read',
  'write.delete.mode' = 'merge-on-read');
```

`days(order_ts)` is a hidden partition transform: Iceberg derives the day from `order_ts`, so queries filter on `order_ts` and still prune partitions, with no separate `order_day` column for users to get wrong. The last two columns are bookkeeping for change apply, explained below. The `write.*.mode` properties are covered in their own section.

## Load the Part 4 snapshot

```python
from pyspark.sql import SparkSession, functions as F

spark = (SparkSession.builder.appName("load-orders-snapshot")
         .config("spark.sql.session.timeZone", "UTC").getOrCreate())

snap = spark.read.parquet("s3://amzn-s3-demo-bucket/raw/orders/extract_scn=48210557/")

(snap.select("order_id", "customer_id", "status", "amount", "order_ts", "updated_ts")
     .withColumn("last_change_seq", F.lit(0).cast("decimal(38,0)"))
     .withColumn("last_commit_ts", F.lit(None).cast("timestamp"))
     .writeTo("lake.sales.orders")
     .append())

spark.sql("SELECT count(*) FROM lake.sales.orders").show()
spark.sql("""
  SELECT committed_at, snapshot_id, operation,
         summary['added-records'] AS added, summary['total-records'] AS total
  FROM lake.sales.orders.snapshots
""").show(truncate=False)
```

The count must equal `source_rows` from the Part 4 log, and the `snapshots` metadata table shows one `append` snapshot with the same number of added records. You do not need to sort by day first: since Iceberg 1.2.0 the default write distribution mode is `hash`, which asks Spark to cluster rows by partition before writing.

## What change records look like

Any change feed you apply needs four things per row: the operation, the key, a value that orders changes in commit order, and the full row image after the change. AWS DMS writing Parquet to S3 is a common source on AWS, and its documented behavior gives you most of that:

- In CDC files, DMS adds a first field to every record holding `I`, `U` or `D` for the source operation.
- The `TimestampColumnName` endpoint setting adds a string column with the source commit timestamp of each row, in the format `yyyy-MM-dd HH:mm:ss.SSSSSS`. The script below expects it to be named `COMMIT_TS`.
- A commit timestamp is not unique per change. For ordering, add the `AR_H_CHANGE_SEQ` header as a column named `CHANGE_SEQ` with a transformation rule (`"rule-action": "add-column"`, `"value": "CHANGE_SEQ"`, `"expression": "$AR_H_CHANGE_SEQ"`). DMS describes it as a unique incrementing number from the source, built from a timestamp and an auto-incrementing number; in its example it is 35 digits, which fits `DECIMAL(38,0)`.

GoldenGate can feed the same pattern; the names change, the four requirements do not.

**Where the feed starts.** The rule from the site's [GoldenGate instantiation article](/blog/goldengate-initial-load-instantiation/) applies unchanged: every change must be in the snapshot or in the feed, never in neither. A DMS CDC task can start from a native position, which for Oracle is an SCN. The DMS guide also warns that a task started from an SCN misses the results of transactions that were open at that SCN (version 3.5.1 and later can handle them for a CDC-only task with the `openTransactionWindow` endpoint setting). So start the feed at an SCN earlier than the oldest transaction open at the extract SCN, not at the extract SCN itself: just before the extract, read the smallest `START_SCN` in `V$TRANSACTION`, as the GoldenGate article shows. The overlap is harmless: as shown next, applying a change the snapshot already contains leaves the row as it was once the overlap has been processed.

## Apply the changes with MERGE INTO

Two rules shape the `MERGE`:

1. Iceberg's documentation is explicit that only one source record can update a given target row, or the statement fails. A batch of change files often holds several changes to the same order, so reduce the batch to the latest change per key first.
2. Never let an older change overwrite a newer one. The `last_change_seq` column stores the sequence of the change that produced each row; a change is applied only if its sequence is higher. Snapshot rows carry 0, so any change applies to them.

Save this as `apply_orders_changes.py`:

```python
import argparse

from pyspark.sql import SparkSession, Window, functions as F

p = argparse.ArgumentParser()
p.add_argument("--changes", required=True)   # s3://amzn-s3-demo-bucket/dms/SALES/ORDERS/2026/12/31/
a = p.parse_args()

spark = (SparkSession.builder.appName("apply-orders-changes")
         .config("spark.sql.session.timeZone", "UTC").getOrCreate())

raw = spark.read.parquet(a.changes)
# DMS writes the I/U/D flag as the first field; name it explicitly.
chg = raw.toDF(*(["op"] + [c.lower() for c in raw.columns[1:]]))

typed = chg.select(
    F.col("op"),
    F.col("order_id").cast("bigint").alias("order_id"),
    F.col("customer_id").cast("bigint").alias("customer_id"),
    F.col("status").cast("string").alias("status"),
    F.col("amount").cast("decimal(12,2)").alias("amount"),
    F.col("order_ts").cast("timestamp").alias("order_ts"),
    F.col("updated_ts").cast("timestamp").alias("updated_ts"),
    F.col("change_seq").cast("decimal(38,0)").alias("change_seq"),
    F.to_timestamp("commit_ts", "yyyy-MM-dd HH:mm:ss.SSSSSS").alias("commit_ts"),
)

latest = (typed
          .withColumn("rn", F.row_number().over(
              Window.partitionBy("order_id").orderBy(F.col("change_seq").desc())))
          .filter("rn = 1").drop("rn"))
latest.createOrReplaceTempView("orders_changes")

print("change rows:", typed.count(), "keys:", latest.count())

spark.sql("""
MERGE INTO lake.sales.orders t
USING orders_changes s
ON t.order_id = s.order_id
WHEN MATCHED AND s.op = 'D' AND s.change_seq > t.last_change_seq THEN DELETE
WHEN MATCHED AND s.op IN ('I', 'U') AND s.change_seq > t.last_change_seq THEN UPDATE SET
  customer_id = s.customer_id, status = s.status, amount = s.amount,
  order_ts = s.order_ts, updated_ts = s.updated_ts,
  last_change_seq = s.change_seq, last_commit_ts = s.commit_ts
WHEN NOT MATCHED AND s.op IN ('I', 'U') THEN INSERT
  (order_id, customer_id, status, amount, order_ts, updated_ts, last_change_seq, last_commit_ts)
  VALUES (s.order_id, s.customer_id, s.status, s.amount, s.order_ts, s.updated_ts,
          s.change_seq, s.commit_ts)
""")

dups = spark.sql("""
  SELECT order_id FROM lake.sales.orders GROUP BY order_id HAVING count(*) > 1
""").count()
if dups:
    raise SystemExit(f"{dups} duplicate keys after MERGE")
```

How the clauses behave, using Iceberg's documented rule that the first matching `WHEN` clause wins:

- An update or insert for an existing key replaces the row only if its sequence is newer. An insert record for a key that already exists (the overlap with the snapshot, or a replayed batch) becomes an update.
- An update for a key that does not exist becomes an insert. With full row images that is correct; the row's earlier history simply is not there.
- A delete for a key that does not exist matches nothing and is ignored.
- A matched row whose change is not newer satisfies no clause and is left alone, so running the same batch twice changes nothing.

One limit to know: a hard delete removes `last_change_seq` with the row. If an older batch could be replayed after a newer delete, it would bring the row back. If your feed can deliver batches out of order, keep deleted rows with an `is_deleted` flag instead and filter them in a view.

Run it once per folder of change files, oldest first, and keep a record of the folders you have applied. After each run, compare a few counts with the source at a known point, as in Part 4.

## Copy-on-write or merge-on-read

Iceberg has two ways to carry out a row-level change, chosen per operation with `write.merge.mode`, `write.update.mode` and `write.delete.mode`. All three default to `copy-on-write`; `merge-on-read` needs format version 2 or later.

- **Copy-on-write** rewrites every data file that contains a changed row. Reads stay as fast as on a freshly loaded table, but a batch that touches 5,000 orders spread over 2,000 files rewrites 2,000 files.
- **Merge-on-read** writes the new rows plus small delete files that mark old row positions as gone, and readers merge them at query time. Writes are cheap; reads slow down as delete files pile up until compaction folds them back into the data files.

Frequent CDC batches that touch a few rows in many files are the classic case for merge-on-read, which is why the table above uses it. A table that is updated rarely but read constantly is better on copy-on-write. Note that a snapshot's `total-records` counts rows in live data files before deletes are applied, so on a merge-on-read table it will not match `count(*)`.

## Time travel and the metadata tables

Every commit is a snapshot, and you can query any snapshot that has not been expired:

```sql
-- the table as loaded from Part 4 (snapshot id from the snapshots table)
SELECT count(*) FROM lake.sales.orders VERSION AS OF 5781947118336215154;

-- the table as it was at a point in time
SELECT count(*) FROM lake.sales.orders TIMESTAMP AS OF '2026-12-31 06:00:00';

-- rows that differ between the load and now
SELECT * FROM lake.sales.orders
EXCEPT
SELECT * FROM lake.sales.orders VERSION AS OF 5781947118336215154;
```

The metadata tables answer "what did that job do":

```sql
SELECT h.made_current_at, s.operation, s.snapshot_id,
       s.summary['added-records']          AS added,
       s.summary['deleted-records']        AS deleted,
       s.summary['added-position-deletes'] AS pos_deletes
FROM   lake.sales.orders.history h
JOIN   lake.sales.orders.snapshots s ON h.snapshot_id = s.snapshot_id
ORDER  BY h.made_current_at;
```

After a merge-on-read `MERGE` you should see an `overwrite` snapshot with added records and added position deletes, and no data files rewritten. `lake.sales.orders.files` lists every data file with its record count and size, which is where you spot a partition full of tiny files.

## Maintenance procedures

An Iceberg table needs housekeeping the way a database needs statistics and space management. The procedures run as Spark jobs through `CALL <catalog>.system.<procedure>`:

```sql
-- 1. Compact small files and fold delete files into data files
CALL lake.system.rewrite_data_files(
  table   => 'sales.orders',
  options => map('min-input-files', '2'));

-- 2. Compact the remaining position delete files
CALL lake.system.rewrite_position_delete_files(table => 'sales.orders');

-- 3. Drop snapshots older than 7 days, keeping at least the last 20
CALL lake.system.expire_snapshots(
  table       => 'sales.orders',
  older_than  => TIMESTAMP '2026-12-24 00:00:00',
  retain_last => 20);

-- 4. List files no snapshot references; remove dry_run once the list looks right
CALL lake.system.remove_orphan_files(table => 'sales.orders', dry_run => true);

-- 5. Rewrite manifests to align them with partitions
CALL lake.system.rewrite_manifests('sales.orders');
```

What to know about each:

- `rewrite_data_files` bin-packs by default toward the table's target file size (512 MB unless `write.target-file-size-bytes` says otherwise). A data file also qualifies for rewrite when the share of its rows deleted reaches `delete-ratio-threshold` (0.3 by default), which is how merge-on-read deletes get cleaned up.
- `expire_snapshots` removes old snapshots and the files only they need. Time travel to an expired snapshot is no longer possible, so set retention to match how far back people need to look. Without arguments it uses the table properties, which default to 5 days and at least one snapshot.
- `remove_orphan_files` deletes files that no metadata references, such as output of failed jobs. Its default `older_than` is 3 days, and Iceberg's documentation warns that a shorter interval than the longest running write can corrupt the table by deleting files that a running job is about to commit. Do not shorten it casually.
- `rewrite_manifests` helps scan planning on tables with many small commits.

A sensible schedule for a table fed every 15 minutes: compaction daily, snapshot expiry daily, orphan cleanup and manifest rewrite weekly, each as an EMR step or EMR Serverless job.

## Letting AWS do it

You do not always have to schedule these yourself. The AWS Glue Data Catalog has table optimizers for Iceberg tables: compaction, snapshot retention and orphan file deletion, which you enable per table or at the catalog level. Amazon S3 Tables, AWS's managed Iceberg table storage, runs compaction and snapshot management per table and unreferenced file removal per table bucket, all enabled by default. Either way, watch the results in the `snapshots` and `files` tables the same way you would after running the procedures by hand.

## Summary

- On `emr-7.x`, enable Iceberg with the `iceberg-defaults` classification and define a Glue-backed catalog with `SparkCatalog` and `type=glue`; on EMR Serverless, add the Iceberg runtime jar and use `catalog-impl`.
- Partition with hidden transforms such as `days(order_ts)` and load the Part 4 snapshot with `writeTo(...).append()`, then check the count and the `snapshots` table.
- Start the change feed before the oldest transaction open at the extract SCN, and let an ordered, idempotent `MERGE` absorb the overlap.
- Reduce each batch to the latest change per key, and apply a change only if its sequence is newer than the row's `last_change_seq`.
- Use merge-on-read for frequent small CDC batches, and run `rewrite_data_files`, `expire_snapshots` and `remove_orphan_files` (or the Glue optimizers) to keep reads fast and storage bounded.

Next, Part 6 covers Spark performance tuning: executor sizing, adaptive query execution, shuffle and skew, small files and S3 writes.

Sources: [Use an Iceberg cluster with Spark (EMR)](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-iceberg-use-spark-cluster.html) · [Using Apache Iceberg with EMR Serverless](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/using-iceberg.html) · [emr-spark-8.1.0 release notes](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark810-release.html) · [emr-spark-8.2.0 release notes](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark820-release.html) · [Iceberg Spark configuration](https://iceberg.apache.org/docs/latest/spark-configuration/) · [Iceberg Spark DDL](https://iceberg.apache.org/docs/latest/spark-ddl/) · [Iceberg Spark writes](https://iceberg.apache.org/docs/latest/spark-writes/) · [Iceberg Spark queries](https://iceberg.apache.org/docs/latest/spark-queries/) · [Iceberg Spark procedures](https://iceberg.apache.org/docs/latest/spark-procedures/) · [Iceberg table properties](https://iceberg.apache.org/docs/latest/configuration/) · [Iceberg maintenance](https://iceberg.apache.org/docs/latest/maintenance/) · [AWS DMS S3 target](https://docs.aws.amazon.com/dms/latest/userguide/CHAP_Target.S3.html) · [AWS DMS transformation rule expressions](https://docs.aws.amazon.com/dms/latest/userguide/CHAP_Tasks.CustomizingTasks.TableMapping.SelectionTransformation.Expressions.html) · [AWS DMS CDC start points](https://docs.aws.amazon.com/dms/latest/userguide/CHAP_Task.CDC.html) · [Glue Data Catalog table optimizers](https://docs.aws.amazon.com/glue/latest/dg/table-optimizers.html) · [S3 Tables maintenance](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-tables-maintenance-overview.html)
