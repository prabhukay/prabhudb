---
title: 'Pulling database tables into S3 with Spark JDBC on EMR'
description: 'Part 4 of Amazon EMR, from first cluster to production. The DBA''s view of a Spark JDBC extract: getting the driver and the network right, credentials from Secrets Manager, partitioned reads and what the source database sees, a consistent cut with Oracle AS OF SCN, type mapping traps, and a complete PySpark script that writes Parquet and checks counts.'
pubDate: 2026-12-31
tags: ['emr', 'oracle', 'postgres', 'mysql', 'python', 'dataops']
---

Most data platforms start with a copy of an operational database. Spark can make that copy over JDBC, in parallel, and write it to S3 as Parquet. It is also an easy way to hurt a production database from a cluster the DBA cannot see. This part is written from the DBA's chair: what the job does, what the source sees, and how to make the copy consistent and checkable.

The example extracts an Oracle table, `SALES.ORDERS`, into Parquet partitioned by day. The same script works for PostgreSQL and MySQL with the changes listed later. [Part 5](/blog/emr-iceberg-cdc-merge/) loads this snapshot into an Iceberg table and applies change records on top of it.

## Getting the JDBC driver onto the job

Spark does not ship database drivers. You have two ways to add one.

**Upload the jar to S3 and pass it with `--jars` (or `spark.jars`).** For Oracle that is `ojdbc11.jar`, for PostgreSQL the `postgresql` jar, for MySQL `mysql-connector-j`. Spark puts every jar listed after `--jars` on the driver and executor classpaths. This is the method to use in production: the version is pinned, and nothing is downloaded at run time.

**Name Maven coordinates with `--packages` (or `spark.jars.packages`).** Spark resolves them when the job starts, which needs a route to a Maven repository. EMR Serverless blocks outbound internet access by default, and AWS's samples say that to use `--packages` you must create the application in a VPC so it can download the dependencies (a private subnet then also needs a NAT gateway). The samples add that these downloads are not cached between job runs. `--jars s3://...` needs only S3 access, which a private subnet gets through an S3 gateway endpoint, so this series uses it.

## Network: the job has to reach the listener

The database is almost always in a private subnet. The executors must be able to open a TCP connection to its listener port.

**EMR on EC2.** Launch the cluster in a subnet that routes to the database subnet (the same VPC, or a peered or transit-attached one). The executors run on core and task nodes and, in cluster deploy mode, the driver runs on one of them too, so the database's security group must allow inbound traffic on the listener port from the security groups of those nodes. The simplest way is a dedicated security group attached with `--ec2-attributes AdditionalMasterSecurityGroups=...,AdditionalSlaveSecurityGroups=...`, referenced by one inbound rule on the database side.

**EMR Serverless.** An application has no access to your VPC until you give it a network configuration with subnets and security groups. Workers then reach data stores in the VPC through outbound connections. The AWS guide adds a few rules worth knowing before you file a ticket:

- Use a separate security group for EMR Serverless. The service will not create, update or start an application whose security groups have ports open to `0.0.0.0/0` or `::/0`.
- Each worker takes an IP address from the subnet, so size the subnets for the maximum number of workers, and pick subnets in more than one Availability Zone.
- In a private subnet, reaching S3 needs a gateway endpoint or a NAT gateway, and reaching other AWS services (Secrets Manager included) needs an interface endpoint or a NAT gateway.

```bash
aws emr-serverless create-application \
  --name jdbc-extract \
  --release-label emr-spark-8.2.0 \
  --type SPARK \
  --network-configuration '{
      "subnetIds": ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"],
      "securityGroupIds": ["sg-0123456789abcdef0"]
  }'
```

Then add one inbound rule on the database security group: port 1521, source `sg-0123456789abcdef0`.

## Credentials from Secrets Manager

Never put the password in the script, the step arguments or the JDBC URL. Store it in AWS Secrets Manager and read it on the driver with boto3. The job's IAM role (the EC2 instance profile, or the Serverless execution role) needs `secretsmanager:GetSecretValue` on that secret. AWS's guide also says secrets should not be logged, so do not print the dictionary while debugging.

The script below expects a JSON secret named `prod/oracle/etl-reader` with `username`, `password`, `host`, `port` and `dbname` keys. The driver passes user and password to the executors as JDBC options. Spark redacts option values whose names match `spark.redaction.regex` (which matches `password`) and the `url` option in its explain output, but it cannot redact your own `print` statements or exception messages.

If your release image does not include boto3, ship it in a packed virtual environment with `spark.archives`, as in [Part 3](/blog/emr-serverless-spark-jobs/).

## How Spark reads a table over JDBC

These are the options that matter for an extract, as the Spark 4.1 JDBC data source documentation describes them.

| Option | What it does |
|---|---|
| `dbtable` | Anything valid in a `FROM` clause, including a parenthesised subquery with an alias. |
| `query` | A query Spark wraps as a subquery. Cannot be combined with `dbtable`, and cannot be combined with `partitionColumn`. For a partitioned read of a subquery, put the subquery in `dbtable`. |
| `partitionColumn`, `lowerBound`, `upperBound`, `numPartitions` | All four together. The column must be numeric, date or timestamp. The bounds decide the stride only; they do not filter rows. Every row is returned. |
| `numPartitions` | Maximum number of partitions, and so the maximum number of concurrent JDBC connections. |
| `fetchsize` | Rows per round trip. The docs call out Oracle's default of 10 rows. |
| `sessionInitStatement` | SQL or a PL/SQL block run after each session opens and before it reads. |
| `customSchema` | Override Spark's type mapping for some or all columns, for example `ID DECIMAL(38, 0)`. Names must match the source column names. |
| `pushDownPredicate` | Default `true`: Spark pushes filters into the SQL it sends. |
| `queryTimeout` | Seconds; `0` means no limit. |

There is also a `predicates` form: `spark.read.jdbc(url, table, predicates=[...], properties=...)`, where each string is a `WHERE` expression that defines one partition. Use it when the key range is skewed, for example one predicate per month of a date column. Spark does not check the list: a row matched by no predicate is lost, and a row matched by two is duplicated.

### What the source database sees

With `partitionColumn=ORDER_ID`, bounds 1 and 8,000,000 and eight partitions, Spark opens up to eight sessions, and each runs one statement like this:

```sql
SELECT "ORDER_ID","CUSTOMER_ID","STATUS","AMOUNT","ORDER_TS","UPDATED_TS"
FROM (SELECT * FROM SALES.ORDERS AS OF SCN 48210557) t
WHERE "ORDER_ID" >= 1000000 AND "ORDER_ID" < 2000000
```

Spark's source shows the exact edges: the first partition gets `ORDER_ID < x or ORDER_ID is null`, the last gets `ORDER_ID >= y` with no upper limit, and the ones in between get half-open ranges. That is why the bounds never lose rows: values below `lowerBound` land in the first partition and values above `upperBound` in the last. It is also why bad bounds hurt. If you set the bounds from a stale guess, one partition can end up holding most of the table.

From the database side, check four things before the first run:

- **An index, or a physical layout, on the partition column.** Run `EXPLAIN PLAN` (or `EXPLAIN`) for one of these range queries. If each range is a large share of the table, the optimizer may pick a full scan, and eight sessions then each scan the whole table. Partitioning by a column the table is range-partitioned on, or using `predicates` aligned with table partitions, avoids that.
- **Concurrency.** `numPartitions` is a hard cap on connections, whatever the executor count. Agree the number with whoever owns the database and size its session limits and profiles for it.
- **Where you read from.** An Active Data Guard standby or a read replica takes the load off the primary. It does not remove the need for the indexes above.
- **Identification.** Use `sessionInitStatement` to tag the sessions. On Oracle, `DBMS_APPLICATION_INFO.SET_MODULE` makes them show up by module in `V$SESSION` and in ASH, so the DBA on call can find them.

## A consistent cut

Every partition is a separate session and a separate transaction. Partition 1 may read the table at 02:00:01 and partition 8 at 02:14:30, so the copy matches no single moment of the source. For a table that Part 5 will roll forward with change records, that is not good enough.

**Oracle.** Take one SCN and put `AS OF SCN` inside the `dbtable` subquery. Every session then reads the table as it was at that SCN, which gives one consistent cut across all partitions. Oracle's flashback query documentation lists the requirements: the reading user needs `FLASHBACK` plus `READ` or `SELECT` on the table (or `FLASHBACK ANY TABLE`), and the undo must still hold the needed versions when the last partition finishes. `UNDO_RETENTION` alone does not guarantee that; `RETENTION GUARANTEE` on the undo tablespace does. If undo is overwritten, the partition fails with `ORA-01555` and the job has to be rerun. Record the SCN: it is the point where change capture has to take over, exactly as in the site's [GoldenGate instantiation article](/blog/goldengate-initial-load-instantiation/).

**PostgreSQL.** `pg_export_snapshot()` exists, but a snapshot is available for import only until the end of the transaction that exported it, and importing it needs `SET TRANSACTION SNAPSHOT` at the start of each reading transaction. Spark gives you no supported way to hold the exporting transaction open on the driver while every executor session (including retried tasks) imports it, so do not build an extract on it. Use a source that does not change while you read: a standby with replay paused by `pg_wal_replay_pause()`, or a database restored from a snapshot.

**MySQL.** The same answer: read from a replica with replication stopped for the duration of the extract, and record its replication position so change capture can start from there.

## Oracle type traps

Spark's `OracleDialect` handles `NUMBER` without precision specially. The Oracle driver reports such a column with precision 0 and scale -127, and Spark maps it to `DecimalType(38, 10)`. So an `ORDER_ID NUMBER` primary key arrives as `decimal(38,10)` instead of an integer, and a value with more than 10 digits after the decimal point loses the extra digits. Fix it with `customSchema`: `ORDER_ID BIGINT, CUSTOMER_ID BIGINT`. `NUMBER(p,s)` maps to `DecimalType(p,s)` and needs nothing.

- **`DATE`** has a time of day in Oracle. Spark's docs map it to `TimestampType` when the driver property `oracle.jdbc.mapDateToTimestamp` is true, and to `DateType` when it is false. Keep it as a timestamp unless you know the time part is always midnight.
- **`TIMESTAMP`** maps to Spark's `TimestampType` (or `TimestampNTZType` with `preferTimestampNTZ=true`). **`TIMESTAMP WITH TIME ZONE`** becomes `TimestampType`, an instant; the original offset is not kept as a separate value. Set `spark.sql.session.timeZone` to `UTC` so what you see in Spark is not shifted by the cluster's local zone.
- **Column names** come back in upper case. `customSchema` must use those names. The script lower-cases them after the read.
- **Aliases.** Oracle does not accept `AS` before a table alias, so write `(SELECT ...) t`, not `(SELECT ...) AS t`, in `dbtable`.

On `emr-spark-8.x` (Spark 4), ANSI SQL mode is on by default. The release notes warn that implicit casts that used to succeed may now throw errors, so test every transform against real database data.

## PostgreSQL and MySQL notes

**PostgreSQL.** URL `jdbc:postgresql://host:5432/dbname`, driver `org.postgresql.Driver`. The PostgreSQL driver only streams rows with a cursor when autocommit is off; otherwise it reads the whole result into memory. Spark's `PostgresDialect` turns autocommit off by itself when `fetchsize` is greater than zero, so always set `fetchsize`. For `numeric`, Spark's docs note that the special values `NaN`, `infinity` and `-infinity` are not supported.

**MySQL.** URL `jdbc:mysql://host:3306/dbname?useCursorFetch=true`, driver `com.mysql.cj.jdbc.Driver`. By default MySQL Connector/J retrieves the complete result set into memory. Spark's MySQL dialect does not change that, so a large partition can exhaust executor memory even with `fetchsize` set. With `useCursorFetch=true` in the URL, the driver uses a server-side cursor and fetches `fetchsize` rows at a time. `DECIMAL(p,s)` is capped at `DecimalType(38, 18)` on the Spark side.

For both, replace the `AS OF SCN` subquery with a plain table name and read from the paused replica described above.

## The extract script

Save this as `jdbc_extract.py` and upload it to `s3://amzn-s3-demo-bucket/code/`.

```python
import argparse
import json
from decimal import Decimal

import boto3
from pyspark.sql import SparkSession, functions as F


def get_secret(name, region):
    sm = boto3.client("secretsmanager", region_name=region)
    return json.loads(sm.get_secret_value(SecretId=name)["SecretString"])


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--secret", required=True)          # prod/oracle/etl-reader
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--table", required=True)           # SALES.ORDERS
    p.add_argument("--key", required=True)             # ORDER_ID
    p.add_argument("--day-col", required=True)         # ORDER_TS
    p.add_argument("--sum-col")                        # AMOUNT (optional check)
    p.add_argument("--custom-schema")                  # "ORDER_ID BIGINT, CUSTOMER_ID BIGINT"
    p.add_argument("--partitions", type=int, default=8)
    p.add_argument("--fetchsize", type=int, default=5000)
    p.add_argument("--output", required=True)          # s3://amzn-s3-demo-bucket/raw/orders
    a = p.parse_args()

    spark = (SparkSession.builder
             .appName(f"extract-{a.table}")
             .config("spark.sql.session.timeZone", "UTC")
             .getOrCreate())

    s = get_secret(a.secret, a.region)
    conn = {
        "url": f"jdbc:oracle:thin:@//{s['host']}:{s['port']}/{s['dbname']}",
        "driver": "oracle.jdbc.OracleDriver",
        "user": s["username"],
        "password": s["password"],
    }

    def one_row(sql):
        return (spark.read.format("jdbc").options(**conn)
                .option("query", sql).load().collect()[0])

    # 1. One SCN for the whole extract. TO_CHAR avoids NUMBER -> decimal(38,10).
    scn = int(one_row("SELECT TO_CHAR(current_scn) AS SCN FROM v$database")["SCN"])
    src = f"(SELECT * FROM {a.table} AS OF SCN {scn}) t"

    # 2. Bounds and reference figures, read at the same SCN.
    sum_expr = f"TO_CHAR(SUM({a.sum_col}))" if a.sum_col else "NULL"
    ref = one_row(
        f"SELECT TO_CHAR(MIN({a.key})) AS LO, TO_CHAR(MAX({a.key})) AS HI, "
        f"TO_CHAR(COUNT(*)) AS CNT, {sum_expr} AS SUMV "
        f"FROM {a.table} AS OF SCN {scn}")
    src_count = int(ref["CNT"])
    if src_count == 0:
        raise SystemExit(f"{a.table} is empty at SCN {scn}; nothing to extract")

    # 3. Parallel read: N sessions, each a range of the key, all AS OF the SCN.
    module = a.table.split(".")[-1].lower()
    reader = (spark.read.format("jdbc").options(**conn)
              .option("dbtable", src)
              .option("partitionColumn", a.key)
              .option("lowerBound", ref["LO"])
              .option("upperBound", ref["HI"])
              .option("numPartitions", a.partitions)
              .option("fetchsize", a.fetchsize)
              .option("sessionInitStatement",
                      f"BEGIN DBMS_APPLICATION_INFO.SET_MODULE('emr-extract', '{module}'); END;"))
    if a.custom_schema:
        reader = reader.option("customSchema", a.custom_schema)
    df = reader.load()
    df = df.toDF(*[c.lower() for c in df.columns])

    # 4. Write Parquet under a prefix that carries the SCN, partitioned by day.
    day_col = a.day_col.lower()
    target = f"{a.output}/extract_scn={scn}"
    (df.withColumn("extract_scn", F.lit(scn).cast("decimal(38,0)"))
       .withColumn("order_day", F.to_date(F.col(day_col)))
       .repartition("order_day")
       .write.mode("overwrite")
       .partitionBy("order_day")
       .parquet(target))

    # 5. Check what landed against the database's own figures.
    written = spark.read.parquet(target)
    got_count = written.count()
    print(f"SCN={scn} source_rows={src_count} written_rows={got_count}")
    if a.sum_col:
        got_sum = written.agg(F.sum(a.sum_col.lower())).collect()[0][0]
        print(f"source_sum={ref['SUMV']} written_sum={got_sum}")
        if Decimal(str(got_sum)) != Decimal(ref["SUMV"]):
            raise SystemExit("sum mismatch")
    if got_count != src_count:
        raise SystemExit("row count mismatch")


if __name__ == "__main__":
    main()
```

Grants on the Oracle side for the reading user: `CREATE SESSION`, `SELECT` and `FLASHBACK` on `SALES.ORDERS`, and `SELECT` on `V_$DATABASE`.

The output path holds the SCN, so a rerun never mixes rows from two cuts. `repartition("order_day")` writes one file per day; [Part 6](/blog/emr-spark-performance-tuning/) covers file sizing for bigger tables.

## Running it

On EMR on EC2, as a step on the cluster from [Part 2](/blog/emr-first-cluster-ec2/):

```bash
aws emr add-steps --cluster-id j-1ABCDEFGHIJKL --steps '[{
  "Type": "Spark", "Name": "extract-orders", "ActionOnFailure": "CONTINUE",
  "Args": ["--deploy-mode", "cluster",
           "--jars", "s3://amzn-s3-demo-bucket/jars/ojdbc11.jar",
           "s3://amzn-s3-demo-bucket/code/jdbc_extract.py",
           "--secret", "prod/oracle/etl-reader", "--table", "SALES.ORDERS",
           "--key", "ORDER_ID", "--day-col", "ORDER_TS", "--sum-col", "AMOUNT",
           "--custom-schema", "ORDER_ID BIGINT, CUSTOMER_ID BIGINT",
           "--output", "s3://amzn-s3-demo-bucket/raw/orders"]
}]'
```

On EMR Serverless, against the application created above:

```bash
aws emr-serverless start-job-run \
  --application-id 00abcdefgh123456 \
  --execution-role-arn arn:aws:iam::111122223333:role/emr-serverless-job-role \
  --job-driver '{"sparkSubmit": {
      "entryPoint": "s3://amzn-s3-demo-bucket/code/jdbc_extract.py",
      "entryPointArguments": ["--secret", "prod/oracle/etl-reader",
          "--table", "SALES.ORDERS", "--key", "ORDER_ID", "--day-col", "ORDER_TS",
          "--sum-col", "AMOUNT", "--custom-schema", "ORDER_ID BIGINT, CUSTOMER_ID BIGINT",
          "--output", "s3://amzn-s3-demo-bucket/raw/orders"],
      "sparkSubmitParameters": "--jars s3://amzn-s3-demo-bucket/jars/ojdbc11.jar"
  }}'
```

With the EMR Serverless default of 4 cores per executor, two executors can already run all eight partitions at once. More executors would not open more sessions; `numPartitions` decides that.

## Verify against the source

The driver's stdout log (on EMR on EC2 in cluster deploy mode, that is the driver's YARN container log) ends with lines like these:

```
SCN=48210557 source_rows=7982214 written_rows=7982214
source_sum=1843077512.37 written_sum=1843077512.37
```

The two counts are taken at the same SCN, so they must be equal; a difference means a bug, not a timing issue. While the job runs, watch it from the database side:

```sql
SELECT sid, sql_id, event, seconds_in_wait, last_call_et
FROM   v$session
WHERE  module = 'emr-extract';
```

You should see up to `numPartitions` sessions running the same SQL shape. One that runs far longer than the rest means a skewed range.

## When not to use Spark JDBC

Spark JDBC is a good fit for snapshots and periodic batch pulls you control. Two AWS services cover the cases where it is not:

- **AWS DMS** does a full load and then ongoing change data capture, and can write both to S3 as CSV or Parquet. For CDC it adds a first field to every record with `I`, `U` or `D`. Part 5 applies exactly that kind of file. A DMS CDC task can start from a native point in the source log; for Oracle you take it from `SELECT CURRENT_SCN FROM V$DATABASE`, the same view this script reads its SCN from. Part 5 explains why the feed should start a little earlier than the extract SCN.
- **Zero-ETL integrations** from Amazon RDS (MySQL, PostgreSQL and Oracle sources) replicate data into Amazon Redshift or an Amazon SageMaker lakehouse with no pipeline for you to run. Each engine has version limits; RDS for PostgreSQL needs 15.7, 16.3 or 17.1 and later, and RDS for Oracle needs 19c with the July 2019 Release Update or later.

## Summary

- Ship the JDBC driver as a jar in S3 with `--jars`; `--packages` needs internet access, which EMR Serverless blocks by default.
- EMR Serverless reaches a VPC database only through a network configuration with subnets and a dedicated security group; read the password from Secrets Manager on the driver.
- `lowerBound` and `upperBound` set the stride, not a filter; `numPartitions` caps the number of database sessions.
- Separate sessions are separate transactions; on Oracle, `AS OF SCN` in the `dbtable` subquery gives one consistent cut, and on PostgreSQL and MySQL a paused replica does.
- Override `NUMBER` without precision with `customSchema`, set `fetchsize` everywhere, and add `useCursorFetch=true` for MySQL.
- Count and sum at the same SCN on both sides, and fail the job if they differ.

Next, Part 5 loads this snapshot into an Iceberg table in the Glue Data Catalog and applies change records with `MERGE INTO`.

Sources: [Spark JDBC data source (4.1)](https://spark.apache.org/docs/4.1.2/sql-data-sources-jdbc.html) · [Spark OracleDialect source](https://github.com/apache/spark/blob/branch-4.1/sql/core/src/main/scala/org/apache/spark/sql/jdbc/OracleDialect.scala) · [Spark JDBCRelation source](https://github.com/apache/spark/blob/branch-4.1/sql/core/src/main/scala/org/apache/spark/sql/execution/datasources/jdbc/JDBCRelation.scala) · [Spark PostgresDialect source](https://github.com/apache/spark/blob/branch-4.1/sql/core/src/main/scala/org/apache/spark/sql/jdbc/PostgresDialect.scala) · [Submitting applications: dependency management](https://spark.apache.org/docs/latest/submitting-applications.html) · [EMR Serverless VPC access](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/vpc-access.html) · [EMR Serverless Spark job properties](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/jobs-spark.html) · [EMR Serverless samples: Java dependencies](https://github.com/aws-samples/emr-serverless-samples/tree/main/examples/pyspark/dependencies) · [Get a Secrets Manager secret value with Python](https://docs.aws.amazon.com/secretsmanager/latest/userguide/retrieving-secrets-python-sdk.html) · [Oracle flashback query](https://docs.oracle.com/en/database/oracle/oracle-database/23/adfns/flashback.html) · [PostgreSQL snapshot synchronization functions](https://www.postgresql.org/docs/current/functions-admin.html) · [MySQL Connector/J ResultSet notes](https://dev.mysql.com/doc/connector-j/en/connector-j-reference-implementation-notes.html) · [emr-spark-8.0.0 release notes](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark800-release.html) · [AWS DMS S3 target](https://docs.aws.amazon.com/dms/latest/userguide/CHAP_Target.S3.html) · [AWS DMS CDC start points](https://docs.aws.amazon.com/dms/latest/userguide/CHAP_Task.CDC.html) · [Amazon RDS zero-ETL integrations](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/zero-etl.html)
