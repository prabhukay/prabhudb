---
title: 'Your first Amazon EMR cluster on EC2: roles, create-cluster, a PySpark step and its logs'
description: 'Part 2 of Amazon EMR, from first cluster to production. Create the default roles, launch an emr-spark-8.2.0 cluster with the AWS CLI, run a PySpark job as a step, read the step logs in S3, open the Spark history server, and make sure the cluster terminates.'
pubDate: 2026-12-31
tags: ['emr', 'cloud', 'python']
---

[Part 1](/blog/emr-how-it-works/) covered the moving parts: release trains, primary, core and task nodes, why durable data goes to S3, and how EMR on EC2 is billed. This part puts them to work: create a small cluster with the AWS CLI, run a PySpark job on it as a step, find its output and logs in S3, look at the job in the Spark history server, and shut the cluster down, with an idle timeout as a safety net.

The cluster uses `emr-spark-8.2.0`, the Spark-only LTS release with Spark 4.1.3. If you need Hive, Trino, Flink or HBase on the cluster, use an `emr-7.x` label instead; the last section shows what changes.

## What you need

- AWS CLI v2 with credentials that can create EMR clusters, IAM roles and S3 objects.
- A Region; the examples use `us-east-1` (`export AWS_DEFAULT_REGION=us-east-1`).
- An S3 bucket for the script, output and logs; replace `amzn-s3-demo-bucket` with yours everywhere.
- A VPC subnet for the cluster; the examples use `subnet-0123456789abcdef0`.
- Optionally, an EC2 key pair for SSH to the primary node.

Create the bucket if you do not have one:

```bash
aws s3 mb s3://amzn-s3-demo-bucket
```

You pay for three EC2 instances, the EMR charge on each and their EBS volumes, per second with a one-minute minimum, for as long as the cluster exists, so finish with Step 9.

## Step 1: create the default roles

Every EMR cluster needs two IAM roles. The **service role** lets EMR itself call EC2 and other services to provision and clean up the cluster. The **EC2 instance profile** is the identity that Spark and the other applications use on the nodes, for example to read and write S3. For a first cluster, let the CLI create both:

```bash
aws emr create-default-roles
```

On the first run it returns a JSON array describing the roles it created. If the roles already exist, it returns nothing. The roles are named `EMR_DefaultRole` (service role, trusted by `elasticmapreduce.amazonaws.com`) and `EMR_EC2_DefaultRole` (instance profile, trusted by `ec2.amazonaws.com`). The command also records them in your CLI configuration as the defaults for `create-cluster`, unless you had already set others.

These defaults are fine for learning and too broad for production. Two notes from the IAM documentation are worth reading before you build anything real:

- The recommended service role is now `EMR_DefaultRole_V2` with the managed policy `AmazonEMRServicePolicy_v2`. That policy only works on resources tagged `for-use-with-amazon-emr-managed-policies = true`, so you also tag the subnet and any security groups you bring.
- The managed policy behind `EMR_EC2_DefaultRole`, `AmazonElasticMapReduceforEC2Role`, is "on the path to deprecation, with no replacement AWS managed policies provided". It grants `s3:*` on every bucket, among much else. For production, create your own instance profile that can reach only the buckets and prefixes the jobs use, plus the log location.

The same role split exists in databases: the service role is like the account the DBA tooling runs as, and the instance profile is the application's login. Keep the second one narrow.

## Step 2: write the PySpark job

The job builds five million synthetic orders, writes them to S3 as Parquet partitioned by date, reads them back, and writes a daily revenue summary as CSV. It needs no input data, so it runs anywhere. Save it as `orders_demo.py`:

```python
import argparse

from pyspark.sql import SparkSession, functions as F


def main(output_uri: str) -> None:
    spark = SparkSession.builder.appName("orders-demo").getOrCreate()

    # Five million synthetic orders spread over 30 days
    orders = (
        spark.range(0, 5_000_000)
        .withColumn("customer_id", (F.col("id") % 50_000).cast("int"))
        .withColumn(
            "order_date",
            F.date_add(F.lit("2026-12-01").cast("date"), (F.col("id") % 30).cast("int")),
        )
        .withColumn("amount", F.round(F.rand(seed=42) * 500, 2))
    )

    orders_path = f"{output_uri}/orders/"
    orders.write.mode("overwrite").partitionBy("order_date").parquet(orders_path)

    # Read back what was written and aggregate it with SQL
    spark.read.parquet(orders_path).createOrReplaceTempView("orders")
    daily = spark.sql("""
        SELECT order_date,
               COUNT(*)              AS orders,
               ROUND(SUM(amount), 2) AS revenue
        FROM   orders
        GROUP  BY order_date
        ORDER  BY order_date
    """)
    daily.show(5)

    daily.coalesce(1).write.mode("overwrite").option("header", True).csv(
        f"{output_uri}/daily_revenue/"
    )
    spark.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output_uri", required=True)
    args = parser.parse_args()
    main(args.output_uri.rstrip("/"))
```

A few things a database person will recognise. `partitionBy("order_date")` writes one S3 prefix per date, which works like partition pruning: a later query with `WHERE order_date = ...` reads only one folder. The `GROUP BY` forces a shuffle, Spark's redistribution of rows by key between executors. `coalesce(1)` funnels the small result into one task so you get a single CSV file; never do that with a large result. On the 8.x train ANSI SQL mode is on, so an invalid cast fails the job instead of quietly producing `NULL`; the casts here are all safe.

Upload it:

```bash
aws s3 cp orders_demo.py s3://amzn-s3-demo-bucket/scripts/orders_demo.py
```

## Step 3: create the cluster

```bash
aws emr create-cluster \
  --name "emr-first-cluster" \
  --release-label emr-spark-8.2.0 \
  --applications Name=Spark \
  --use-default-roles \
  --instance-type m5.xlarge \
  --instance-count 3 \
  --ec2-attributes SubnetId=subnet-0123456789abcdef0 \
  --log-uri s3://amzn-s3-demo-bucket/emr-logs/ \
  --auto-termination-policy IdleTimeout=3600
```

What each option does:

| Option | Meaning |
|---|---|
| `--release-label emr-spark-8.2.0` | The release, which fixes the Spark (4.1.3), Python and Java versions |
| `--applications Name=Spark` | The applications to install from that release |
| `--use-default-roles` | Use `EMR_DefaultRole` and `EMR_EC2_DefaultRole` from Step 1 |
| `--instance-type`, `--instance-count` | Shorthand for instance groups: one instance becomes the primary node and the rest (two here) become core nodes |
| `--ec2-attributes SubnetId=...` | The subnet for an instance-group cluster; add `KeyName=...` here to allow SSH |
| `--log-uri` | Where EMR archives logs. Without it, logs stay on the nodes and are lost when the primary node terminates |
| `--auto-termination-policy IdleTimeout=3600` | Terminate after 3,600 seconds (one hour) idle; the allowed range is 60 to 604,800 seconds |

Set `--log-uri` every time. On EMR 7.13.0 and later the S3 logging configuration can only be set at creation, and a failed step on a cluster without it leaves you nothing to read once the cluster is gone.

The command returns at once:

```json
{
    "ClusterId": "j-1K48XXXXXXHCB",
    "ClusterArn": "arn:aws:elasticmapreduce:us-east-1:123456789012:cluster/j-1K48XXXXXXHCB"
}
```

Keep the cluster ID in a variable for the rest of the walkthrough:

```bash
export CLUSTER_ID=j-1K48XXXXXXHCB
```

The shorthand gives every node the same instance type. The long form names each group, which you will need once you add task nodes or Spot Instances. This is the same cluster written with `--instance-groups`:

```bash
  --instance-groups \
    InstanceGroupType=MASTER,InstanceCount=1,InstanceType=m5.xlarge \
    InstanceGroupType=CORE,InstanceCount=2,InstanceType=m5.xlarge
```

## Step 4: watch it start

Provisioning and installing take several minutes. Block until the cluster is ready, then check its state:

```bash
aws emr wait cluster-running --cluster-id $CLUSTER_ID

aws emr describe-cluster --cluster-id $CLUSTER_ID \
  --query 'Cluster.{State:Status.State,Reason:Status.StateChangeReason.Message,Release:ReleaseLabel,Primary:MasterPublicDnsName}'
```

The state goes from `STARTING` to `BOOTSTRAPPING` to `RUNNING`, and settles at `WAITING` with the message "Waiting for steps to run" when the cluster is idle. If it ends in `TERMINATED_WITH_ERRORS` instead, the `StateChangeReason` message says why; Part 8 covers start-up failures in depth.

## Step 5: run the job as a step

A Spark step runs `spark-submit` on the primary node on your behalf. The `Args` list holds `spark-submit` options first, then the script, then the script's own arguments:

```bash
aws emr add-steps --cluster-id $CLUSTER_ID --steps \
  'Type=Spark,Name=orders-demo,ActionOnFailure=CONTINUE,Args=[--deploy-mode,cluster,s3://amzn-s3-demo-bucket/scripts/orders_demo.py,--output_uri,s3://amzn-s3-demo-bucket/output/orders-demo]'
```

It returns the step ID:

```json
{
    "StepIds": [
        "s-1234ABCDEFGH"
    ]
}
```

`ActionOnFailure=CONTINUE` keeps the cluster running if the step fails, which suits experiments. `CANCEL_AND_WAIT` cancels the steps queued behind a failure but keeps the cluster up, and `TERMINATE_CLUSTER` suits transient clusters.

`--deploy-mode cluster` runs the Spark driver inside YARN on a cluster node rather than on the primary node. That is the production choice, with one consequence for reading output: in cluster mode the driver's output, including what `daily.show(5)` prints, lands in the logs of the first YARN container, not in the step's `stdout`. In client mode it appears in the step logs.

Wait for the step and check how it ended:

```bash
export STEP_ID=s-1234ABCDEFGH
aws emr wait step-complete --cluster-id $CLUSTER_ID --step-id $STEP_ID

aws emr describe-step --cluster-id $CLUSTER_ID --step-id $STEP_ID \
  --query 'Step.Status'
```

`State` should read `COMPLETED`. To see every step on the cluster, or only the failures:

```bash
aws emr list-steps --cluster-id $CLUSTER_ID \
  --query 'Steps[].[Id,Name,Status.State]' --output table

aws emr list-steps --cluster-id $CLUSTER_ID --step-states FAILED \
  --query 'Steps[].[Id,Status.FailureDetails.Reason,Status.FailureDetails.LogFile]' --output table
```

For a failed step, `FailureDetails` holds a reason, the error message EMR found, and the path of the log file that contains it, which is the fastest way to the root cause.

## Step 6: check the output

```bash
aws s3 ls s3://amzn-s3-demo-bucket/output/orders-demo/ --recursive | head -20
```

You should see one prefix per date under `orders/` (`order_date=2026-12-01/` and so on, each holding Parquet `part-` files) and, under `daily_revenue/`, a `_SUCCESS` marker and one CSV `part-` file. `_SUCCESS` marks a committed write; treat a folder without it as incomplete. Print the summary:

```bash
aws s3 cp s3://amzn-s3-demo-bucket/output/orders-demo/daily_revenue/ . --recursive --exclude "*" --include "part-*"
head -5 part-*.csv
```

Each date should show 166,666 or 166,667 orders, since five million rows spread evenly over 30 days.

## Step 7: find the logs

With `--log-uri` set, EMR archives logs under a folder named after the cluster ID:

| S3 path under `emr-logs/<cluster-id>/` | What it holds |
|---|---|
| `steps/<step-id>/` | Step logs: `controller`, `syslog`, `stderr`, `stdout` |
| `containers/` | YARN container logs for each application, including the Spark driver in cluster mode and every executor |
| `node/<instance-id>/` | Per-node logs: bootstrap actions, instance state, application daemons |

```bash
aws s3 ls s3://amzn-s3-demo-bucket/emr-logs/$CLUSTER_ID/steps/$STEP_ID/
```

When something goes wrong, read `controller` first: it holds the stack trace when the step fails while loading (a wrong path, a bad argument). Then `stderr`, which holds `spark-submit` output including the YARN application ID, and with that ID the driver container's logs under `containers/`, where a Python traceback ends up in cluster mode. If the S3 folder is still empty right after a failure, the same step files are on the primary node under `/mnt/var/log/hadoop/steps/<step-id>/`.

## Step 8: open the Spark history server

The Spark UI is where you see what the job did: jobs, stages, tasks, how much data each shuffle moved, and on the SQL tab the physical plan of each query, Spark's equivalent of `EXPLAIN`. You can reach it two ways.

**Persistent application UI.** In the EMR console, open the cluster and choose the Spark history server from the **Applications** tab (the **Application user interfaces** tab in some console views). It is hosted off the cluster, needs no SSH tunnel, and keeps application history and logs for 30 days after the application ends, even after the cluster terminates. Links from it to YARN container logs only work when S3 logging is on. It is not available for clusters with multiple primary nodes or clusters integrated with Lake Formation, and it only works while Spark's event log directory stays at its HDFS default.

**On-cluster UIs.** The Spark HistoryServer (port 18080) and YARN ResourceManager (port 8088) run on the primary node. With EMR-managed security groups they are reachable only there, so you need an SSH connection, and therefore the `KeyName` skipped above.

For `orders-demo`, open the application and look at the **Stages** tab. The write of five million rows and the `GROUP BY` show up as separate stages, and the aggregate stage lists shuffle read and write sizes. Part 6 uses exactly these numbers to tune jobs.

## Step 9: terminate the cluster

The idle timeout will terminate the cluster an hour after the step finishes, but there is no reason to pay for that hour:

```bash
aws emr terminate-clusters --cluster-ids $CLUSTER_ID
aws emr wait cluster-terminated --cluster-id $CLUSTER_ID
```

`terminate-clusters` returns no output, and the state moves through `TERMINATING` to `TERMINATED` over several minutes. HDFS data on the cluster is gone for good; the output and logs in S3 stay. A terminated cluster cannot be restarted, though the console can clone its configuration.

If you create a cluster with `--termination-protected`, `terminate-clusters` will not end it until you remove the protection:

```bash
aws emr modify-cluster-attributes --cluster-id $CLUSTER_ID --no-termination-protected
```

Use it on long-running clusters that hold state you care about, not on disposable ones.

### The same job as a transient cluster

For a scheduled batch job, put the step in `create-cluster` and let the cluster end when the step does. One command provisions the nodes, runs the job and terminates:

```bash
aws emr create-cluster \
  --name "orders-demo-transient" \
  --release-label emr-spark-8.2.0 \
  --applications Name=Spark \
  --use-default-roles \
  --instance-type m5.xlarge --instance-count 3 \
  --ec2-attributes SubnetId=subnet-0123456789abcdef0 \
  --log-uri s3://amzn-s3-demo-bucket/emr-logs/ \
  --steps 'Type=Spark,Name=orders-demo,ActionOnFailure=TERMINATE_CLUSTER,Args=[--deploy-mode,cluster,s3://amzn-s3-demo-bucket/scripts/orders_demo.py,--output_uri,s3://amzn-s3-demo-bucket/output/orders-demo]' \
  --auto-terminate
```

`--auto-terminate` ends the cluster after the last step, and `ActionOnFailure=TERMINATE_CLUSTER` ends it on failure too. Either way you stop paying, and the logs stay in S3 for the post-mortem.

## When you need emr-7.x instead

The 8.x release installs Spark and its table-format libraries only. If the same cluster must run Hive, Trino, Presto, Flink, HBase or another Hadoop-ecosystem application, use the 7.x train, which still ships Spark 3.5:

```bash
aws emr create-cluster \
  --name "emr-7-cluster" \
  --release-label emr-7.14.0 \
  --applications Name=Spark Name=Hive \
  --use-default-roles \
  --instance-type m5.xlarge --instance-count 3 \
  --ec2-attributes SubnetId=subnet-0123456789abcdef0 \
  --log-uri s3://amzn-s3-demo-bucket/emr-logs/ \
  --auto-termination-policy IdleTimeout=3600
```

Everything else in this part (roles, steps, logs, the history server, termination) works the same way. What differs is inside the job: Spark 3.5 with Scala 2.12 on 7.x, Spark 4.1 with Scala 2.13 and ANSI mode on 8.x, so test a job on the release you will run it on.

## Summary

- `aws emr create-default-roles` creates `EMR_DefaultRole` and `EMR_EC2_DefaultRole`; replace the instance profile with a least-privilege one before production.
- `create-cluster` with `--release-label emr-spark-8.2.0`, `--log-uri` and `--auto-termination-policy` gives you a Spark cluster that records its logs and cannot idle forever.
- A `Type=Spark` step runs `spark-submit`; `ActionOnFailure` decides whether a failure continues, cancels the queue, or terminates the cluster.
- Step logs live under `steps/<step-id>/`; in cluster mode the driver's output is in the YARN container logs, and `list-steps` points at the failing log file.
- The persistent Spark history server keeps the job's UI for 30 days, with no SSH tunnel.
- Terminate clusters you are done with; for batch work, use a transient cluster with `--steps` and `--auto-terminate`.

Next, Part 3 runs the same PySpark job on EMR Serverless: creating an application, submitting job runs, and controlling capacity without a cluster.

Sources: [create-default-roles](https://docs.aws.amazon.com/cli/latest/reference/emr/create-default-roles.html) · [IAM service roles for Amazon EMR](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-iam-roles.html) · [Service role for Amazon EMR](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-iam-role.html) · [EC2 instance profile](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-iam-role-for-ec2.html) · [create-cluster](https://docs.aws.amazon.com/cli/latest/reference/emr/create-cluster.html) · [Add a Spark step](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark-submit-step.html) · [list-steps](https://docs.aws.amazon.com/cli/latest/reference/emr/list-steps.html) · [emr wait](https://docs.aws.amazon.com/cli/latest/reference/emr/wait/index.html) · [Getting started tutorial](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-gs.html) · [View cluster status](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-manage-view-clusters.html) · [Cluster logging](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-plan-debugging.html) · [View log files](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-manage-view-web-log-files.html) · [Persistent application UIs](https://docs.aws.amazon.com/emr/latest/ManagementGuide/app-history-spark-UI.html) · [Web interfaces on EMR clusters](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-web-interfaces.html) · [Terminate a cluster](https://docs.aws.amazon.com/emr/latest/ManagementGuide/UsingEMR_TerminateJobFlow.html) · [Auto-termination policy](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-auto-termination-policy.html) · [Amazon EMR release emr-spark-8.2.0](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark820-release.html) · [Amazon EMR pricing](https://aws.amazon.com/emr/pricing/)
