---
title: 'Troubleshooting Amazon EMR: failed steps, logs, YARN memory kills, S3 throttling and the alarms to set'
description: 'Part 8 of Amazon EMR, from first cluster to production. A symptom-first runbook: failed steps and clusters, where logs live, YARN memory kills, lost executors, S3 503 Slow Down, full disks, bootstrap, ANSI and Python errors, CloudWatch alarms, EventBridge rules and EMR Serverless.'
pubDate: 2026-12-31
tags: ['emr', 'troubleshooting', 'observability', 'cloud']
---

When an EMR job fails at 3 AM, the questions are the ones you ask about a failed database batch: what failed, where is the error written, and is it the code, the data or the platform? EMR spreads the answer across the step, the YARN application, many containers and the EC2 nodes, each with its own log. This part is a runbook for finding the right log and fixing the common failures, followed by the alarms and event rules that report a failure before a user does.

## First question: did the step fail, or the cluster?

A **step** fails when the work inside it fails; the cluster may carry on, depending on the step's `ActionOnFailure` from [Part 2](/blog/emr-first-cluster-ec2/). A **cluster** ends in `TERMINATED_WITH_ERRORS` when it could not keep running: a bootstrap failure, lost instances, an internal error, or a failed step that was set to terminate it.

Start with the steps:

```bash
aws emr list-steps --cluster-id j-2AXXXXXXGAPLF --step-states FAILED \
  --query 'Steps[].{Id:Id,Name:Name,Reason:Status.FailureDetails.Reason}'

aws emr describe-step --cluster-id j-2AXXXXXXGAPLF --step-id s-3QM0XXXXXM1W \
  --query 'Step.Status.FailureDetails'
```

`FailureDetails` is EMR's attempt to name the root cause. It has a `Reason` ("Unknown Error" when the service cannot tell), a `Message` that is "text from an error log that describes the root cause", and a `LogFile`, "the path to the log file where the step failure root cause was originally recorded". The documentation's example:

```json
{
  "LogFile": "s3://amzn-s3-demo-bucket/logs/j-1K48XXXXXHCB/steps/s-3QM0XXXXXM1W/stderr.gz",
  "Message": "org.apache.hadoop.mapred.FileAlreadyExistsException: Output directory s3://amzn-s3-demo-bucket/logs/beta already exists",
  "Reason": "Output directory already exists."
}
```

Then the cluster:

```bash
aws emr describe-cluster --cluster-id j-2AXXXXXXGAPLF --query 'Cluster.Status'
```

`StateChangeReason.Code` is one of `INTERNAL_ERROR`, `VALIDATION_ERROR`, `INSTANCE_FAILURE`, `INSTANCE_FLEET_TIMEOUT`, `BOOTSTRAP_FAILURE`, `USER_REQUEST`, `STEP_FAILURE` or `ALL_STEPS_COMPLETED`. `ErrorDetails`, when present, holds up to ten entries, each with an `ErrorCode`, `ErrorData` key-value pairs and an `ErrorMessage`. AWS advises against parsing `ErrorMessage`, whose text can change; branch on `ErrorCode`.

## Where the logs live

Create every cluster with `--log-uri`; the console enables S3 logging by default, the CLI and API do not. EMR writes one folder per cluster:

| Path under `s3://amzn-s3-demo-bucket/logs/j-2AXXXXXXGAPLF/` | What is there |
|---|---|
| `steps/s-3QM0XXXXXM1W/` | Step logs: `controller` (how EMR ran the step; failures while loading appear here), `stderr`, `stdout`, `syslog` |
| `containers/` | YARN application container logs: each container's `stderr` and `stdout`, plus `launch_container.sh` and `prelaunch.out`. Spark driver (in cluster mode) and executor errors are here |
| `node/<instance-id>/applications/hadoop-yarn/` | ResourceManager (primary node) and NodeManager logs |
| `node/<instance-id>/applications/hadoop-hdfs/` | NameNode and DataNode logs |
| `node/<instance-id>/bootstrap-actions/<n>/` | Output of each bootstrap action |
| `node/<instance-id>/daemons/instance-state/` | The node's CPU, memory state and garbage collector threads |

**Logs are not in S3 immediately.** The logging guide says EMR "archives the log files to Amazon S3 at 5 minute intervals", so a step that failed a minute ago may not have its logs there yet. From EMR 6.9.0, logs are also archived when a node is removed during scale-down, so a terminated node's logs survive. While the cluster is up, the same files sit under `/mnt/var/log/` on each node; step logs are on the primary node under `/mnt/var/log/hadoop/steps/`.

Read a log without downloading it:

```bash
aws s3 cp s3://amzn-s3-demo-bucket/logs/j-2AXXXXXXGAPLF/steps/s-3QM0XXXXXM1W/stderr.gz - | zcat | tail -50
```

For a Spark step, the step `stderr` usually says only that the application failed. The real exception is in a container log, the driver's first. Look for the first `Exception`, not the last, as you would read an Oracle error stack from the top. The Systems Manager runbook `AWSSupport-AnalyzeEMRLogs` can scan the logs for known error keywords.

## Symptom, cause, fix

| Symptom | Likely cause | Fix |
|---|---|---|
| `Container killed by YARN for exceeding memory limits` | Executor heap plus off-heap use exceeded the container | Raise `spark.executor.memoryOverhead`, then fewer cores per executor, then more partitions |
| `Container killed on request. Exit code is 137` | Container out of memory, or the OS OOM killer on the node | As above; check `dmesg` and the instance-state logs |
| Job aborted, result size over `spark.driver.maxResultSize`; driver OOM | `collect()`, `toPandas()` or a large broadcast on the driver | Write results to S3 instead of collecting; broadcast less; raise driver memory |
| `ExecutorLostFailure ... Slave lost` | Spot reclaimed a node, or a node went unhealthy | On-Demand for core nodes; larger disks; shorter decommission timeouts |
| `503 Slow Down` from S3 | Too many requests on one prefix | Raise retries; reduce write parallelism; fewer, larger files |
| Node `UNHEALTHY`, `local-dirs are bad: /mnt/yarn` | Local disk full with shuffle or spill | Larger EBS volumes; fewer spill-heavy tasks |
| `HDFSUtilization` high, `MissingBlocks` above 0 | HDFS full or DataNodes lost | Delete intermediate HDFS data; add core capacity; keep durable data in S3 |
| Cluster `TERMINATED_WITH_ERRORS`, `BOOTSTRAP_FAILURE` | A bootstrap script returned non-zero | Read its `stdout`, fix the script, create a new cluster |
| JDBC read hangs, times out or exhausts sessions | Too many partitions hitting the source | See [Part 4](/blog/emr-spark-jdbc-database-extract/) |
| `[CAST_INVALID_INPUT]` after moving to `emr-spark-8.x` | ANSI mode, on by default in Spark 4 | `try_cast`, clean the data, or turn ANSI off for that job |
| `ModuleNotFoundError` in PySpark | Library missing on executors, or on the wrong Python path | Bootstrap action, virtual environment archive, or the 8.2 workaround |

## The failures in detail

### YARN memory kills

YARN enforces each container's size, executor heap plus `spark.executor.memoryOverhead` ([Part 6](/blog/emr-spark-performance-tuning/) explains the model). Off-heap use beyond the overhead, such as Python workers or native libraries, gets the container killed. AWS's knowledge-center article gives the order to try: increase memory overhead gradually, "up to 25%", keeping memory plus overhead within `yarn.nodemanager.resource.memory-mb`; then reduce executor cores; then increase partitions; then increase executor or driver memory, whichever container failed.

```bash
spark-submit \
  --conf spark.executor.memoryOverhead=3g \
  --conf spark.executor.cores=3 \
  --conf spark.sql.shuffle.partitions=800 \
  s3://amzn-s3-demo-bucket/jobs/enrich_orders.py
```

For exit code 137, AWS adds that the operating system's OOM reaper can also kill containers when the node runs out of RAM: check `dmesg`, and if so, use a larger instance and lower `yarn.nodemanager.resource.memory-mb` to leave room for the OS.

### Driver out of memory

`spark.driver.maxResultSize` (default `1g`) limits the "total size of serialized results of all partitions for each Spark action (e.g. collect)", and jobs "will be aborted if the total size is above this limit". Raising it only moves the problem into the driver heap, `spark.driver.memory`. The fix is usually in the code: write to S3 instead of `collect()`, sample before `toPandas()`, and broadcast only tables you have tested.

### Lost executors, Spot and decommissioning

`ExecutorLostFailure (executor 115 exited caused by one of the running tasks) Reason: Slave lost` means a node disappeared or was marked unhealthy. AWS lists three causes: a disk above the NodeManager's health threshold, logged as `1/1 local-dirs are bad: /mnt/yarn`; Spot termination; and scaling events, where a new node reuses an IP address still on Spark's deny list. The fixes: larger EBS volumes or less HDFS data, On-Demand where losing a node is costly, and for scaling, shorter timeouts (`spark.blacklist.decommissioning.timeout` and `yarn.resourcemanager.nodemanager-graceful-decommission-timeout-secs` at 600 seconds instead of one hour). [Part 7](/blog/emr-cost-scaling-spot/) covers where Spot belongs.

### S3 503 Slow Down

S3 "supports at least 3,500 PUT/COPY/POST/DELETE or 11,000 GET/HEAD requests per second per partitioned prefix" and scales higher gradually; while it scales, "you might see some 503 (Slow Down) errors". Jobs writing thousands of small files to one prefix, or many jobs sharing a prefix, hit this.

On EMRFS, the default retry strategy is exponential backoff with a limit of 15. Raise `fs.s3.maxRetries` in the `emrfs-site` classification, or from release 6.4.0 turn on the AIMD strategy with `fs.s3.aimd.enabled`:

```json
[
  { "Classification": "emrfs-site",
    "Properties": { "fs.s3.maxRetries": "30", "fs.s3.aimd.enabled": "true" } }
]
```

On S3A (`emr-7.10.0` and later, and `emr-spark-8.x`), set the S3A equivalents from EMR's mapping table: `fs.s3a.retry.limit` for `fs.s3.maxRetries`, and `fs.s3a.aimd.*` for `fs.s3.aimd.*`. On 7.10.0 and later, EMR also maps an EMRFS setting to its S3A equivalent automatically when the S3A one is not defined. Retries only buy time. The lasting fixes, per AWS, are fewer output partitions (`coalesce` or `repartition` before the write), fewer and larger files, less concurrency on a shared prefix, and S3 request metrics with a prefix filter to find the hot prefix.

### HDFS or local disk full

Shuffle and spill files go to local disk under `/mnt/yarn`, not to HDFS, and a full local disk marks the node unhealthy (`MRUnhealthyNodes`). HDFS lives on core nodes; `HDFSUtilization` and `CapacityRemainingGB` show it filling, and `MissingBlocks` above zero means blocks with no replica left. Treat HDFS as scratch ([Part 1](/blog/emr-how-it-works/)): delete intermediate data between steps, and size core-node EBS for shuffle as well as HDFS.

### Bootstrap action failures

A failing bootstrap script stops the cluster before any step runs. `ErrorDetails` names it, for example `BOOTSTRAP_FAILURE_PRIMARY_WITH_NON_ZERO_CODE`, with `ErrorData` holding the instance, the script, its `return-code` and the S3 path. Read `node/<instance-id>/bootstrap-actions/<n>/stdout.gz` under the log URI, fix the script so it handles its own errors, and create a new cluster.

### JDBC sources

Timeouts and session-limit errors on the source usually mean the read opens more concurrent sessions than the database can serve. [Part 4](/blog/emr-spark-jdbc-database-extract/) covers partitioning, fetch size and session limits.

### ANSI mode after moving to emr-spark-8.x

In Spark 4.1, "By default, `spark.sql.ansi.enabled` is `true`", so a bad cast that used to return `NULL` now fails:

```text
org.apache.spark.SparkNumberFormatException: [CAST_INVALID_INPUT] The value 'a' of the type "STRING" cannot be cast to "INT" because it is malformed.
```

Integer overflow fails with `[ARITHMETIC_OVERFLOW]` and an oversized cast with `[CAST_OVERFLOW]`. Where the data is genuinely dirty, `try_cast`, `try_add` and `try_divide` return `NULL` instead. As a stopgap while migrating, `spark.sql.ansi.enabled=false` restores the old behaviour for one job.

### Python import errors

`ModuleNotFoundError` means the library is missing for the Python that runs the executors. On EMR on EC2, install libraries with a bootstrap action. On `emr-spark-8.2.0` EC2 clusters, a known issue installs Python 3.11 libraries outside the search path of `/usr/bin/python3.11`; the release notes' workaround is the `emr-8-2-pypi-ba.sh` bootstrap action from the aws-emr-utilities repository. EMR Serverless is not affected.

## CloudWatch metrics and alarms

EMR publishes cluster metrics to the `AWS/ElasticMapReduce` namespace with the dimension `JobFlowId` (the cluster ID). They are "updated every five minutes", and "This interval is not configurable", so alarms should use a 300-second period. The ones worth knowing:

| Metric | Meaning |
|---|---|
| `IsIdle` | 1 when no tasks or jobs are running, checked every five minutes |
| `AppsFailed`, `AppsPending` | YARN applications that failed, or are waiting |
| `ContainerPendingRatio` | Pending containers divided by allocated containers |
| `YARNMemoryAvailablePercentage` | Remaining YARN memory as a percentage |
| `HDFSUtilization`, `CapacityRemainingGB` | HDFS used, and HDFS capacity left |
| `MissingBlocks`, `CorruptBlocks` | HDFS blocks with no replicas, or reported corrupt |
| `MRUnhealthyNodes` | Nodes YARN has marked unhealthy |
| `CoreNodesPending`, `CoreNodesRunning` | Core nodes requested but not yet running, and running |

Three alarms cover most incidents; add `MRUnhealthyNodes` above 0 the same way. The documentation suggests alarming on `IsIdle` only after several consecutive checks, "if it has been 1 for thirty minutes or longer":

```bash
SNS=arn:aws:sns:us-east-1:111122223333:emr-alerts
CID=j-2AXXXXXXGAPLF

# Idle for 30 minutes: forgotten cluster
aws cloudwatch put-metric-alarm --alarm-name "emr-$CID-idle" \
  --namespace AWS/ElasticMapReduce --metric-name IsIdle \
  --dimensions Name=JobFlowId,Value=$CID \
  --statistic Minimum --period 300 --evaluation-periods 6 \
  --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold \
  --alarm-actions $SNS

# Any failed YARN application
aws cloudwatch put-metric-alarm --alarm-name "emr-$CID-apps-failed" \
  --namespace AWS/ElasticMapReduce --metric-name AppsFailed \
  --dimensions Name=JobFlowId,Value=$CID \
  --statistic Maximum --period 300 --evaluation-periods 1 \
  --threshold 0 --comparison-operator GreaterThanThreshold \
  --alarm-actions $SNS

# HDFS above 80% for 15 minutes
aws cloudwatch put-metric-alarm --alarm-name "emr-$CID-hdfs-80" \
  --namespace AWS/ElasticMapReduce --metric-name HDFSUtilization \
  --dimensions Name=JobFlowId,Value=$CID \
  --statistic Average --period 300 --evaluation-periods 3 \
  --threshold 80 --comparison-operator GreaterThanThreshold \
  --alarm-actions $SNS
```

Set the 80% from your job's normal HDFS peak. On long-running clusters, low `YARNMemoryAvailablePercentage` with high `ContainerPendingRatio` means work is queued for memory, a scaling question for [Part 7](/blog/emr-cost-scaling-spot/). Alarms are per cluster, so create them in the script that creates the cluster.

## EventBridge: react to failures, not poll for them

EMR sends events with source `aws.emr`. The detail types you want are `EMR Step Status Change` and `EMR Cluster State Change`; the step event's detail carries `state`, `stepId`, `clusterId`, `actionOnFailure` and `message`. One rule per failure, both sent to the same SNS topic:

```bash
aws events put-rule --name emr-step-failed --event-pattern '{
  "source": ["aws.emr"],
  "detail-type": ["EMR Step Status Change"],
  "detail": { "state": ["FAILED"] }
}'

aws events put-rule --name emr-cluster-failed --event-pattern '{
  "source": ["aws.emr"],
  "detail-type": ["EMR Cluster State Change"],
  "detail": { "state": ["TERMINATED_WITH_ERRORS"] }
}'

aws events put-targets --rule emr-step-failed --targets Id=sns,Arn=$SNS
aws events put-targets --rule emr-cluster-failed --targets Id=sns,Arn=$SNS
```

The SNS topic's access policy must allow `events.amazonaws.com` to publish. Unlike the alarms, these rules cover every cluster in the Region, including ones created tomorrow.

## EMR Serverless

Serverless has no nodes to inspect, so the tools change:

- **Logs.** By default, logs stay in managed storage "for a maximum of 30 days", which is what keeps the Spark UI available after the run. For your own bucket, add `monitoringConfiguration.s3MonitoringConfiguration.logUri` to the job run; driver logs land under `applications/<application-id>/jobs/<job-run-id>/SPARK_DRIVER/`, executors under `SPARK_EXECUTOR/<executor-id>`. CloudWatch Logs is off by default.
- **Status.** `aws emr-serverless get-job-run --application-id <app> --job-run-id <run>` shows the state; for `FAILED`, read `stateDetails`.
- **Spark UI.** `aws emr-serverless get-dashboard-for-job-run` returns a URL to the live UI or the History Server, "valid for one hour after you generate it".
- **Common failures**, per the troubleshooting guide: account or application maximum capacity reached, S3 access denied for the runtime role, a runtime role that cannot be assumed, and `ModuleNotFoundError`. For the last, build a virtual environment with `venv-pack` on matching Amazon Linux and Python versions, pass it with `spark.archives=s3://amzn-s3-demo-bucket/env/pyspark_venv.tar.gz#environment`, and point `spark.emr-serverless.driverEnv.PYSPARK_PYTHON` and `spark.executorEnv.PYSPARK_PYTHON` at `./environment/bin/python`.
- **Events.** Source `aws.emr-serverless`, detail type `EMR Serverless Job Run State Change`, with `"state": ["FAILED"]` in the pattern.

## Summary

- Separate a failed step (`describe-step`, `FailureDetails`) from a failed cluster (`describe-cluster`, `StateChangeReason`, `ErrorDetails`).
- Always set `--log-uri`; logs reach S3 on a five-minute cycle, and the real Spark error is usually in a container log, not the step log.
- Memory kills: overhead first, then fewer cores per executor, then more partitions; driver OOM is usually a `collect()`.
- S3 503s: retries buy time, fewer and larger files fix the cause; on S3A, `fs.s3.maxRetries` maps to `fs.s3a.retry.limit`.
- On `emr-spark-8.x`, expect ANSI cast errors and, on 8.2 EC2, the Python path issue.
- Alarm on `IsIdle`, `AppsFailed` and `HDFSUtilization`, and route step and cluster failures from EventBridge.

That completes the series; [Part 1](/blog/emr-how-it-works/) has the full list.

Sources: [Configure cluster logging and debugging](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-plan-debugging.html) · [View Amazon EMR log files](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-manage-view-web-log-files.html) · [Enhanced step debugging](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-enhanced-step-debugging.html) · [aws emr describe-step](https://docs.aws.amazon.com/cli/latest/reference/emr/describe-step.html) · [ClusterStatus](https://docs.aws.amazon.com/emr/latest/APIReference/API_ClusterStatus.html) · [ClusterStateChangeReason](https://docs.aws.amazon.com/emr/latest/APIReference/API_ClusterStateChangeReason.html) · [Error codes with ErrorDetail](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-troubleshoot-error-errordetail.html) · [BOOTSTRAP_FAILURE_PRIMARY_WITH_NON_ZERO_CODE](https://docs.aws.amazon.com/emr/latest/ManagementGuide/BOOTSTRAP_FAILURE_PRIMARY_WITH_NON_ZERO_CODE.html) · [Container killed by YARN for exceeding memory limits](https://repost.aws/knowledge-center/emr-spark-yarn-memory-limit) · [Container killed on request, exit code 137](https://repost.aws/knowledge-center/container-killed-on-request-137-emr) · [ExecutorLostFailure "Slave lost"](https://repost.aws/knowledge-center/executorlostfailure-slave-lost-emr) · [EMR job fails with 503 Slow Down](https://repost.aws/knowledge-center/emr-s3-503-slow-down) · [Optimizing Amazon S3 performance](https://docs.aws.amazon.com/AmazonS3/latest/userguide/optimizing-performance.html) · [Retry Amazon S3 requests with EMRFS](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark-emrfs-retry.html) · [Migration guide: EMRFS to S3A](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-s3a-migrate.html) · [Spark configuration](https://spark.apache.org/docs/latest/configuration.html) · [ANSI compliance in Spark 4.1](https://spark.apache.org/docs/4.1.0/sql-ref-ansi-compliance.html) · [Amazon EMR release emr-spark-8.2.0](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark820-release.html) · [Monitoring EMR metrics with CloudWatch](https://docs.aws.amazon.com/emr/latest/ManagementGuide/UsingEMR_ViewingMetrics.html) · [Amazon EMR events](https://docs.aws.amazon.com/eventbridge/latest/ref/events-ref-emr.html) · [When to set up EMR events](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-service-limits-cloudwatch-events.html) · [EMR Serverless logs](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/logging.html) · [EMR Serverless job run states](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/job-states.html) · [GetDashboardForJobRun](https://docs.aws.amazon.com/emr-serverless/latest/APIReference/API_GetDashboardForJobRun.html) · [Troubleshooting EMR Serverless jobs](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/jobs-troubleshoot.html) · [Python libraries with EMR Serverless](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/using-python-libraries.html) · [EMR Serverless and EventBridge](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/using-eventbridge.html)
