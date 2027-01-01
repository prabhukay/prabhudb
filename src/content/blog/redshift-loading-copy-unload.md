---
title: 'Loading and unloading Redshift: COPY from S3, load errors, MERGE upserts and UNLOAD to Parquet'
description: 'Part 3 of Amazon Redshift for DBAs. How to load data the way Redshift expects: COPY from Amazon S3 with an IAM role, file splitting and manifests, reading load errors in SYS_LOAD_ERROR_DETAIL and STL_LOAD_ERRORS, the staging table and MERGE upsert pattern, COPY jobs for automatic ingestion, UNLOAD to Parquet, and where zero-ETL fits.'
pubDate: 2026-12-31
tags: ['redshift', 'cloud', 'dataops']
---

The first ETL job an OLTP DBA writes for Redshift often looks like the ones they wrote for Oracle or PostgreSQL: read rows from the source, send them as batched `INSERT` statements, commit every few thousand. It works on a test table and crawls in production. Redshift is built to load files in parallel, every slice reading its own share, and the fastest path in is almost always `COPY` from files in Amazon S3.

[Part 1](/blog/redshift-architecture-for-dbas/) explained slices and columnar storage, and [Part 2](/blog/redshift-distribution-sort-keys/) how distribution and sort keys place rows. This part puts data in and gets it out: `COPY` and how to feed it files, how to read load errors, the staging table and `MERGE` pattern for upserts, COPY jobs that load new files automatically, `UNLOAD` to Parquet, and where zero-ETL integrations fit.

## COPY from Amazon S3

The syntax has three required parts, the table, the source and the authorization:

```
COPY table-name [ column-list ]
FROM data_source
authorization
[ [ FORMAT ] [ AS ] data_format ]
[ parameter [ argument ] [, ... ] ]
```

Authorization should be an IAM role attached to the cluster or namespace, not access keys in SQL text. `IAM_ROLE default` uses the role set as default for the cluster; otherwise give the role ARN. A gzipped CSV load:

```sql
COPY sales.orders
FROM 's3://example-bucket/orders/2026-12-30/part-'
IAM_ROLE 'arn:aws:iam::123456789012:role/RedshiftLoadRole'
FORMAT AS CSV
IGNOREHEADER 1
GZIP
DATEFORMAT 'auto'
TIMEFORMAT 'auto';
```

The `FROM` value is a prefix: COPY loads every object whose key starts with it. `IGNOREHEADER 1` skips the header line in each file. `'auto'` for `DATEFORMAT` and `TIMEFORMAT` recognizes several formats that a single format string would not (the keyword is case-sensitive). Other options you will reach for: `EMPTYASNULL` and `BLANKSASNULL` for empty and all-blank strings, `ACCEPTINVCHARS` to replace invalid UTF-8 instead of failing, and `TRUNCATECOLUMNS` to cut over-long strings to the column width.

One trap for anyone coming from Oracle's `VARCHAR2(n CHAR)` or PostgreSQL's `varchar(n)`: in Redshift, "CHAR and VARCHAR data types are defined in terms of bytes, not characters." A `VARCHAR(12)` holds 12 ASCII characters but only three four-byte characters. Size string columns for the bytes of your longest UTF-8 value.

A Parquet load is shorter, because the file carries its own schema:

```sql
COPY sales.orders
FROM 's3://example-bucket/orders_parquet/dt=2026-12-30/'
IAM_ROLE 'arn:aws:iam::123456789012:role/RedshiftLoadRole'
FORMAT AS PARQUET;
```

Columnar loads have their own rules, all from the docs:

- Columns are loaded "in the same order as the columns occur in the columnar data files", and the number of columns in the table and the file must match. Column names are not used for mapping.
- Only a short list of COPY parameters is supported (among them `FROM`, `IAM_ROLE`, `MANIFEST`, `STATUPDATE`, `ACCEPTINVCHARS`, `FILLRECORD` and `EXPLICIT_IDS`). `MAXERROR` is not: any error fails the command.
- The bucket must be in the same Region, and the `REGION` parameter is rejected.
- COPY does not apply compression encodings automatically for these formats.

### Compression and statistics on the first load

When COPY loads into an **empty** table and you have not set encodings (other than RAW), it chooses encodings itself (`COMPUPDATE` default behaviour). `COMPUPDATE OFF` leaves encodings alone. By default, COPY also updates statistics when the table was empty; `STATUPDATE ON` forces it for a non-empty table. With ENCODE AUTO tables ([Part 1](/blog/redshift-architecture-for-dbas/)) and automatic analyze ([Part 5](/blog/redshift-maintenance-vacuum-analyze-mvs/)), you rarely need either option.

## Feed COPY the right files

COPY spreads files across slices. How well that works depends on the files:

- **Splittable files** are split for you. The docs list "an uncompressed CSV file" and "a columnar file (Parquet/ORC)": Redshift "automatically splits files 128MB or larger into chunks." Parquet and ORC files under 128 MB are not split.
- **Files that can't be split**, such as JSON, or CSV compressed with GZIP, are read one file per slice. For these, split the data into files "close in size, from 1 MB to 1 GB after compression", and "make the number of files a multiple of the number of slices in your cluster."

A single 20 GB gzipped file is the classic slow load: one slice does all the work while the rest wait. On a provisioned cluster, count slices with `STV_SLICES` ([Part 1](/blog/redshift-architecture-for-dbas/)) and have the extract write that many files, or a multiple. Also note that Redshift "doesn't take file size into account when dividing the workload", so ten 100 MB files and one 5 GB file in the same prefix will still leave one slice working long after the others finish.

### Manifests: load exactly these files

A prefix load picks up whatever is under the prefix, including a half-written file from a job that is still running or an old file nobody cleaned up. A manifest lists the files explicitly:

```json
{
  "entries": [
    {"url": "s3://example-bucket/orders/2026-12-30/part-0000.csv.gz", "mandatory": true},
    {"url": "s3://example-bucket/orders/2026-12-30/part-0001.csv.gz", "mandatory": true}
  ]
}
```

```sql
COPY sales.orders
FROM 's3://example-bucket/manifests/orders-2026-12-30.manifest'
IAM_ROLE 'arn:aws:iam::123456789012:role/RedshiftLoadRole'
FORMAT AS CSV
IGNOREHEADER 1
GZIP
MANIFEST;
```

`mandatory` defaults to false. With `true`, COPY fails if that file is missing, which is what you want when an upstream job writes the manifest last, after all its data files. Each URL must be a full object path, and files can come from different buckets or prefixes. A manifest file must not exceed 100 MB.

### Test the files before you load them

`NOLOAD` parses the files and reports errors without loading anything, and the docs say it is "much faster than loading the data because it only parses the files." Run it against a new feed before the first real load:

```sql
COPY sales.orders
FROM 's3://example-bucket/manifests/orders-2026-12-30.manifest'
IAM_ROLE 'arn:aws:iam::123456789012:role/RedshiftLoadRole'
FORMAT AS CSV IGNOREHEADER 1 GZIP MANIFEST
NOLOAD;
```

## Reading load errors

By default `MAXERROR` is 0, so the first bad row fails the whole COPY and nothing is loaded. (The limit is 100,000 errors.) That default is right for most production feeds: a partial load is harder to clean up than a failed one. When a load fails, find out why.

`SYS_LOAD_ERROR_DETAIL` works on provisioned clusters and Serverless. Regular users see their own loads; superusers see all:

```sql
SELECT query_id,
       start_time,
       trim(file_name)     AS file_name,
       line_number,
       trim(column_name)   AS column_name,
       trim(column_type)   AS column_type,
       column_length,
       trim(error_message) AS error_message
FROM   sys_load_error_detail
WHERE  start_time > dateadd(hour, -6, getdate())
ORDER  BY start_time DESC
LIMIT  20;
```

`file_name` and `line_number` take you to the bad record. `column_name`, `column_type` and `column_length` say which column rejected it, and `error_message` says why, for example an invalid digit in an integer column. For a JSON file, `line_number` is the last line of the object with the error.

On a provisioned cluster, `STL_LOAD_ERRORS` adds the raw input, which is often faster to read. `pg_last_copy_id()` returns the query ID of the last COPY in your session, which matches the `query` column in the STL views (the SYS views use a different `query_id`, so don't join the two families):

```sql
-- Provisioned only; run in the same session as the failed COPY
SELECT trim(filename)        AS file_name,
       line_number,
       trim(colname)         AS column_name,
       type,
       col_length,
       trim(raw_field_value) AS raw_value,
       err_code,
       trim(err_reason)      AS reason
FROM   stl_load_errors
WHERE  query = pg_last_copy_id();
```

`raw_field_value` is the value before parsing, and `raw_line` the whole input line. When COPY split a large uncompressed file, `is_partial` is 1, `start_offset` is the byte offset of the split, and `line_number` can be -1 because the line in the original file is unknown. The `Load error reference` page in the docs explains each `err_code`.

The errors you will see most, and the usual fix:

| Symptom in `error_message` / `err_reason` | Usual cause and fix |
|---|---|
| Invalid digit, value 'a' | Header line or a shifted column: check `IGNOREHEADER`, the delimiter and quoting |
| Char length exceeds DDL length | String longer in *bytes* than the column; widen it, or `TRUNCATECOLUMNS` if truncation is acceptable |
| Invalid date or timestamp format | Use `DATEFORMAT 'auto'` / `TIMEFORMAT 'auto'`, or the exact format string |
| Invalid or unsupported UTF8 code | Fix the extract's encoding, or `ACCEPTINVCHARS` |

For successful loads, `SYS_LOAD_HISTORY` records `status`, `table_name`, `loaded_rows`, `loaded_bytes`, `source_file_count`, `error_count` and `duration` (microseconds). A daily check that row counts are in the expected range catches silent upstream changes:

```sql
SELECT trim(table_name)        AS table_name,
       count(*)                AS loads,
       sum(loaded_rows)        AS rows_loaded,
       sum(source_file_count)  AS files,
       round(sum(duration) / 1e6, 1) AS seconds
FROM   sys_load_history
WHERE  start_time > dateadd(day, -1, getdate())
AND    status = 'completed'
GROUP  BY 1
ORDER  BY rows_loaded DESC;
```

## Upserts: staging table and MERGE

COPY appends. Changed rows from a source system need an upsert, and the documented pattern is a staging table plus `MERGE`.

The staging table should share the target's distribution key so the join between them is collocated. `CREATE TABLE ... LIKE` inherits the distribution style and sort key; `CREATE TABLE AS` does not inherit the distribution key. A temporary table disappears with the session:

```sql
CREATE TEMP TABLE orders_stage (LIKE sales.orders);

COPY orders_stage
FROM 's3://example-bucket/manifests/orders-delta-2026-12-30.manifest'
IAM_ROLE 'arn:aws:iam::123456789012:role/RedshiftLoadRole'
FORMAT AS CSV IGNOREHEADER 1 GZIP MANIFEST;
```

`MERGE` fails with "Found multiple matches to update the same tuple" when one target row matches more than one source row, and change feeds often carry several versions of a row. The source can be a subquery, so keep only the latest version per key there. (`MERGE` does not accept a `WITH` clause, so use an inline subquery.)

```sql
SET search_path TO sales, public;

BEGIN;

MERGE INTO orders
USING (
    SELECT order_id, customer_id, order_ts, status, amount
    FROM  (SELECT s.*,
                  row_number() OVER (PARTITION BY order_id ORDER BY order_ts DESC) AS rn
           FROM   orders_stage s) d
    WHERE  rn = 1
) AS src
ON orders.order_id = src.order_id
WHEN MATCHED THEN UPDATE SET
     customer_id = src.customer_id,
     order_ts    = src.order_ts,
     status      = src.status,
     amount      = src.amount
WHEN NOT MATCHED THEN INSERT (order_id, customer_id, order_ts, status, amount)
     VALUES (src.order_id, src.customer_id, src.order_ts, src.status, src.amount);

COMMIT;

DROP TABLE orders_stage;
```

Here `order_ts` stands in for whatever column orders versions in your feed; use the source's change timestamp or sequence number. The `SET search_path` lets the `ON` clause refer to the target by its table name, as the docs' examples do. Keep the merge in one transaction, as the docs recommend: a failure rolls everything back, and one commit is cheaper than many. If the target's distribution key is not the merge key, the docs suggest adding a redundant predicate on the distribution key columns so the join stays collocated, and checking with `EXPLAIN` that the join shows `DS_DIST_NONE` ([Part 4](/blog/redshift-query-tuning-explain/)).

When the staging table has exactly the target's columns in the same order and you don't need to keep duplicate rows in the target, the simplified form is faster, according to the docs:

```sql
MERGE INTO orders USING orders_stage
ON orders.order_id = orders_stage.order_id
REMOVE DUPLICATES;
```

It updates matching rows, inserts new ones, and collapses target duplicates that match a source row into one. It still needs a source without duplicate keys.

Every `UPDATE` in Redshift is a delete plus an insert, so a large daily merge leaves deleted rows and an unsorted region behind. Automatic vacuum handles that in the background; [Part 5](/blog/redshift-maintenance-vacuum-analyze-mvs/) covers when to step in.

## COPY jobs: load new files automatically

A COPY job is a COPY command that Redshift reruns whenever new files land under an S3 path. It "keeps track of the loaded files (based on filename) to verify that they are loaded only one time." It needs an S3 event integration between the bucket and the cluster or namespace first; the bucket needs a policy that lets Redshift manage its event notifications, and the bucket can't already have notifications for the object-created event type.

```sql
COPY sales.orders
FROM 's3://example-bucket/orders/incoming/'
IAM_ROLE 'arn:aws:iam::123456789012:role/RedshiftLoadRole'
FORMAT AS CSV IGNOREHEADER 1 GZIP
JOB CREATE orders_incoming_job
AUTO ON;
```

The limits that shape a design:

- Only files created after the job is created are loaded; existing files in the path are ignored.
- `MAXERROR`, `IGNOREALLERRORS` and manifests are not allowed, and the IAM role must be named explicitly (not `default`).
- Job names can't contain hyphens, and `COPY JOB CREATE` and `COPY JOB DROP` can't run inside a transaction block.
- If the cluster is paused, jobs do not run. There is a quota of 200 COPY jobs per cluster or workgroup.

Manage and check jobs with `COPY JOB LIST`, `COPY JOB SHOW orders_incoming_job`, `COPY JOB RUN orders_incoming_job` and `COPY JOB ALTER orders_incoming_job AUTO OFF`. `SYS_COPY_JOB` lists the jobs, `SYS_COPY_JOB_DETAIL` tracks pending, failed and ingested files, and `SYS_LOAD_HISTORY` carries a `copy_job_id` (0 means the load was not from a job):

```sql
SELECT copy_job_id, trim(table_name) AS table_name, status,
       count(*) AS loads, sum(loaded_rows) AS rows_loaded, sum(error_count) AS errors
FROM   sys_load_history
WHERE  copy_job_id <> 0
AND    start_time > dateadd(day, -1, getdate())
GROUP  BY 1, 2, 3
ORDER  BY 1;
```

COPY jobs load straight into the target table, so they suit append-only feeds. For upserts, have the job load a permanent staging table, merge from it on a schedule, and then delete only the rows you merged, since new files can arrive while the merge runs.

## UNLOAD to Parquet

`UNLOAD` writes a query's result to S3 in parallel, one or more files per slice by default. Parquet is the usual choice for data that other engines will read:

```sql
UNLOAD ('SELECT order_id, customer_id, order_ts, status, amount,
                CAST(date_part(year, order_ts) AS INTEGER)  AS order_year,
                CAST(date_part(month, order_ts) AS INTEGER) AS order_month
         FROM   sales.orders
         WHERE  order_ts >= dateadd(day, -30, trunc(getdate()))')
TO 's3://example-bucket/exports/orders/'
IAM_ROLE 'arn:aws:iam::123456789012:role/RedshiftUnloadRole'
FORMAT AS PARQUET
PARTITION BY (order_year, order_month)
MAXFILESIZE 256 MB;
```

What to know:

- Parquet output is compressed per row group with SNAPPY; `GZIP`, `HEADER`, `DELIMITER`, `NULL AS` and similar text options can't be combined with it.
- `PARTITION BY` writes Hive-style folders such as `order_year=2026/order_month=12/`. Partition columns are removed from the files unless you add `INCLUDE`.
- `MAXFILESIZE` is between 5 MB and 6.2 GB (the default maximum). For Parquet it is rounded down to a multiple of 32 MB.
- By default UNLOAD fails rather than overwrite files. `ALLOWOVERWRITE` overwrites; `CLEANPATH` first deletes existing files in the target path (or in the affected partition folders), permanently, and needs `s3:DeleteObject`. Use `CLEANPATH` only on paths that hold nothing else.
- For `TIMESTAMPTZ` columns only the timestamp is unloaded, not the time zone. Convert to UTC in the query if consumers need it.
- Don't start the prefix with `_` or `.`; Redshift Spectrum ignores such files.

`SYS_UNLOAD_HISTORY` records each unload's `status`, `file_format`, `unloaded_location`, `unloaded_rows`, `unloaded_files_count` and `error_message`.

## Where zero-ETL fits

If the source is an AWS operational database, you may not need to build the pipeline at all. Zero-ETL integrations replicate data into a Redshift provisioned cluster or Serverless workgroup after an initial load, with no extract jobs to run. The current source list includes Aurora MySQL and Aurora PostgreSQL, RDS for MySQL, PostgreSQL and Oracle, DynamoDB, Oracle Database@AWS, several SaaS applications, and self-managed MySQL, PostgreSQL, SQL Server and Oracle. The replicated data lands in a destination database that you query, but not one you load into: COPY jobs, for example, are not supported on zero-ETL databases because they are read-only. Transform it with materialized views or downstream tables ([Part 5](/blog/redshift-maintenance-vacuum-analyze-mvs/)).

## Dos and don'ts

- **Do** load with COPY from S3, never row-by-row `INSERT` from an application.
- **Do** split non-splittable files into a multiple of the slice count, 1 MB to 1 GB each after compression.
- **Do** use manifests for batch feeds, with `mandatory` set for every file.
- **Do** keep `MAXERROR` at 0 for production feeds and read `SYS_LOAD_ERROR_DETAIL` when a load fails.
- **Don't** forget that string lengths are bytes, and that Parquet columns map by position, not name.
- **Don't** `MERGE` from a staging table that holds several versions of the same key.
- **Don't** point `UNLOAD ... CLEANPATH` at a shared prefix.

## Summary

- COPY from S3 with an IAM role is the fast path; COPY loads in parallel only when it has enough, similar-sized or splittable files.
- Manifests make batch loads exact, and `NOLOAD` validates a new feed without loading it.
- `SYS_LOAD_ERROR_DETAIL` (both deployment types) and `STL_LOAD_ERRORS` with `pg_last_copy_id()` (provisioned) name the file, line, column and reason for each rejected row.
- Upsert with a `LIKE` staging table and one `MERGE` in one transaction, deduplicating the source first.
- COPY jobs automate append-only ingestion from an S3 path; UNLOAD to Parquet with `PARTITION BY` exports data for other engines; zero-ETL can replace pipelines from supported sources.

Next, Part 4 reads query plans and redistribution steps, uses the SYS views to find the expensive queries, and covers workload management, concurrency scaling and the result cache.

Sources: [COPY](https://docs.aws.amazon.com/redshift/latest/dg/r_COPY.html) · [Authorization parameters](https://docs.aws.amazon.com/redshift/latest/dg/copy-parameters-authorization.html) · [Data format parameters](https://docs.aws.amazon.com/redshift/latest/dg/copy-parameters-data-format.html) · [Data conversion parameters](https://docs.aws.amazon.com/redshift/latest/dg/copy-parameters-data-conversion.html) · [Data load operations](https://docs.aws.amazon.com/redshift/latest/dg/copy-parameters-data-load.html) · [COPY from columnar data formats](https://docs.aws.amazon.com/redshift/latest/dg/copy-usage_notes-copy-from-columnar.html) · [Character types](https://docs.aws.amazon.com/redshift/latest/dg/r_Character_types.html) · [Loading data files](https://docs.aws.amazon.com/redshift/latest/dg/c_best-practices-use-multiple-files.html) · [Loading data from compressed and uncompressed files](https://docs.aws.amazon.com/redshift/latest/dg/t_splitting-data-files.html) · [Using a manifest to specify data files](https://docs.aws.amazon.com/redshift/latest/dg/loading-data-files-using-manifest.html) · [SYS_LOAD_ERROR_DETAIL](https://docs.aws.amazon.com/redshift/latest/dg/SYS_LOAD_ERROR_DETAIL.html) · [STL_LOAD_ERRORS](https://docs.aws.amazon.com/redshift/latest/dg/r_STL_LOAD_ERRORS.html) · [SYS_LOAD_HISTORY](https://docs.aws.amazon.com/redshift/latest/dg/SYS_LOAD_HISTORY.html) · [Updating and inserting new data](https://docs.aws.amazon.com/redshift/latest/dg/t_updating-inserting-using-staging-tables-.html) · [Creating a temporary staging table](https://docs.aws.amazon.com/redshift/latest/dg/merge-create-staging-table.html) · [Performing a merge operation by replacing existing rows](https://docs.aws.amazon.com/redshift/latest/dg/merge-replacing-existing-rows.html) · [MERGE](https://docs.aws.amazon.com/redshift/latest/dg/r_MERGE.html) · [COPY JOB](https://docs.aws.amazon.com/redshift/latest/dg/r_COPY-JOB.html) · [Create an S3 event integration](https://docs.aws.amazon.com/redshift/latest/dg/loading-data-copy-job.html) · [UNLOAD](https://docs.aws.amazon.com/redshift/latest/dg/r_UNLOAD.html) · [SYS_UNLOAD_HISTORY](https://docs.aws.amazon.com/redshift/latest/dg/SYS_UNLOAD_HISTORY.html) · [Zero-ETL integrations](https://docs.aws.amazon.com/redshift/latest/mgmt/zero-etl-using.html)
