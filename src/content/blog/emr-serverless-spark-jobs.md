---
title: 'Running Spark on EMR Serverless: applications, job runs and the settings that matter'
description: 'Part 3 of Amazon EMR, from first cluster to production. What an EMR Serverless application is, the job runtime role, start-job-run with sparkSubmit, logs and the Spark UI, auto-start and auto-stop, pre-initialized and maximum capacity, worker sizes, Python dependencies, the new Spark scaling profiles, and when to pick Serverless over EMR on EC2.'
pubDate: 2026-12-31
tags: ['emr', 'cloud', 'python', 'dataops']
---

[Part 2](/blog/emr-first-cluster-ec2/) built a cluster: pick instance types, wait for bootstrap, submit a step, make sure it terminates. EMR Serverless removes the cluster. You create an **application** once, submit **job runs** to it, and EMR Serverless finds workers, runs Spark and releases them when the job ends. You pay for the vCPU, memory and storage the workers used.

This part covers the whole cycle with the AWS CLI, the capacity settings that control start time and cost, Python dependencies, the Spark scaling profiles that arrived with EMR 8.2, and when to choose Serverless over EMR on EC2. [Part 1](/blog/emr-how-it-works/) covers release trains and deployment options.

## What an application is

An application is a long-lived container for job runs with no servers until a job needs them. You fix four things when you create it:

| Setting | What it decides |
|---|---|
| `--type` | The framework. For Spark it is `SPARK` (Hive is the other type). |
| `--release-label` | The EMR release, which fixes the Spark, Python and Java versions. `emr-7.x` labels run Spark 3.5; `emr-spark-8.2.0` runs Spark 4.1.3. |
| `--architecture` | `X86_64` or `ARM64`. The documentation states that x86_64 is the default and that arm64 (Graviton) costs less than x86 for instances of equal size. |
| Capacity and lifecycle | Auto-start, auto-stop, pre-initialized capacity and maximum capacity, covered below. |

`get-application` shows the state: `CREATED` after creation, `STARTED` while it can run work, `STOPPED` after you or auto-stop stop it. Pre-initialized capacity, architecture and runtime configuration can only be changed while the application is `CREATED` or `STOPPED`.

## The job runtime role

Every job run assumes an IAM role, the **job runtime role**, to read input, write output and logs, and call services such as the AWS Glue Data Catalog. The role trusts the EMR Serverless service principal. Save this trust policy as `emr-serverless-trust-policy.json`, with your own account ID in the condition:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "EMRServerlessTrustPolicy",
      "Effect": "Allow",
      "Principal": {
        "Service": "emr-serverless.amazonaws.com"
      },
      "Action": "sts:AssumeRole",
      "Condition": {
        "StringEquals": {
          "aws:SourceAccount": "123456789012"
        }
      }
    }
  ]
}
```

The `aws:SourceAccount` condition limits the role to applications in your account. Create the role and note its ARN:

```bash
aws iam create-role \
    --role-name EMRServerlessS3RuntimeRole \
    --assume-role-policy-document file://emr-serverless-trust-policy.json
```

Then attach a permissions policy limited to what the job needs: the script and input, the output and log prefixes, KMS keys for encrypted buckets, and Glue Data Catalog actions if the job uses Spark SQL tables. A starting point for one bucket, saved as `emr-serverless-s3-policy.json`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "JobBucket",
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:DeleteObject"],
      "Resource": [
        "arn:aws:s3:::amzn-s3-demo-bucket",
        "arn:aws:s3:::amzn-s3-demo-bucket/*"
      ]
    }
  ]
}
```

```bash
aws iam create-policy \
    --policy-name EMRServerlessS3Access \
    --policy-document file://emr-serverless-s3-policy.json

aws iam attach-role-policy \
    --role-name EMRServerlessS3RuntimeRole \
    --policy-arn arn:aws:iam::123456789012:policy/EMRServerlessS3Access
```

Whoever submits jobs also needs `iam:PassRole` on this role, with `iam:PassedToService` set to `emr-serverless.amazonaws.com`; that controls which roles each team can hand to its jobs.

## Create the application

This command creates a Spark application on the EMR 8.2 runtime, on Graviton, with explicit lifecycle and capacity limits:

```bash
aws emr-serverless create-application \
    --name nightly-etl \
    --type SPARK \
    --release-label emr-spark-8.2.0 \
    --architecture ARM64 \
    --auto-start-configuration enabled=true \
    --auto-stop-configuration enabled=true,idleTimeoutMinutes=15 \
    --maximum-capacity cpu=200vCPU,memory=800GB,disk=1000GB \
    --runtime-configuration '[{"classification":"spark-defaults","properties":{"spark.emr-serverless.scalingProfile":"balanced"}}]' \
    --monitoring-configuration '{"s3MonitoringConfiguration":{"logUri":"s3://amzn-s3-demo-bucket/emr-serverless/logs/"}}' \
    --tags '{"team":"data-eng","app":"nightly-etl"}'
```

Note the application ID in the output (here `00fabc123example`) and check that the state is `CREATED`:

```bash
aws emr-serverless get-application --application-id 00fabc123example
```

`--runtime-configuration` and `--monitoring-configuration` set defaults for every job run. Precedence, highest first: what EMR Serverless sets when it creates the `SparkSession`, `--conf` in `sparkSubmitParameters`, the job's `configurationOverrides`, the application's `runtimeConfiguration`, EMR's optimized defaults, then open-source Spark defaults.

## Submit a job run

A Spark job run uses the `sparkSubmit` job driver with three fields:

- `entryPoint`: the S3 path of the PySpark script or JAR. For a JAR, put the main class in `sparkSubmitParameters` with `--class`.
- `entryPointArguments`: an array of arguments your script reads from `sys.argv`.
- `sparkSubmitParameters`: the `--conf` settings you would give `spark-submit`.

```bash
aws emr-serverless start-job-run \
    --application-id 00fabc123example \
    --execution-role-arn arn:aws:iam::123456789012:role/EMRServerlessS3RuntimeRole \
    --name orders-daily-2026-12-31 \
    --execution-timeout-minutes 120 \
    --job-driver '{
        "sparkSubmit": {
            "entryPoint": "s3://amzn-s3-demo-bucket/scripts/orders_daily.py",
            "entryPointArguments": ["--run-date", "2026-12-31",
                                    "--output", "s3://amzn-s3-demo-bucket/curated/orders/"],
            "sparkSubmitParameters": "--conf spark.driver.cores=2 --conf spark.driver.memory=8g --conf spark.executor.cores=4 --conf spark.executor.memory=14g --conf spark.dynamicAllocation.maxExecutors=40"
        }
    }' \
    --configuration-overrides '{
        "monitoringConfiguration": {
            "s3MonitoringConfiguration": {"logUri": "s3://amzn-s3-demo-bucket/emr-serverless/logs/"},
            "managedPersistenceMonitoringConfiguration": {"enabled": true}
        }
    }' \
    --tags '{"job":"orders-daily"}'
```

Three details matter:

- **Set driver and executor sizes in the request**, not in the script. Sizes set in the script are read too late, because workers may be provisioned before it runs. The defaults are 4 cores and 14G for the driver and each executor.
- **Set a timeout.** The default `executionTimeoutMinutes` is 720 (12 hours); for batch runs on release 7.11 and later the maximum is 10,080.
- **Cap the executors.** Dynamic allocation is on by default, and from release 6.10.0 `spark.dynamicAllocation.maxExecutors` is unbounded, so without a cap one job can take the whole application.

### Watch the job run

```bash
aws emr-serverless get-job-run \
    --application-id 00fabc123example \
    --job-run-id 00fjobrun12example \
    --query 'jobRun.[state,stateDetails,totalExecutionDurationSeconds]'
```

The states, in order:

| State | Meaning |
|---|---|
| `SUBMITTED` | Accepted, waiting to be scheduled |
| `QUEUED` | The application's job concurrency limit is full |
| `PENDING` / `SCHEDULED` | Being prioritized, then resources allocated |
| `RUNNING` | Initial resources allocated; the Spark driver is running |
| `SUCCESS` / `FAILED` | Finished; on failure read `stateDetails` |
| `CANCELLING` / `CANCELLED` | Cancelled by `cancel-job-run` or the timeout |

When the run ends, `get-job-run` also returns `totalResourceUtilization` and `billedResourceUtilization` (`vCPUHour`, `memoryGBHour`, `storageGBHour`). The billed figure includes the one-minute minimum per worker and disk over 20 GB. Record it per job; [Part 7](/blog/emr-cost-scaling-spot/) builds on it.

## Logs and the Spark UI

Logs go to two places. **Managed storage** keeps application logs for up to 30 days and is on by default; set `managedPersistenceMonitoringConfiguration.enabled` to `false` to turn it off. **S3** keeps them for as long as your bucket's lifecycle rules allow, under this layout:

```text
s3://amzn-s3-demo-bucket/emr-serverless/logs/applications/<applicationId>/jobs/<jobRunId>/SPARK_DRIVER/
s3://amzn-s3-demo-bucket/emr-serverless/logs/applications/<applicationId>/jobs/<jobRunId>/SPARK_EXECUTOR/<executor-id>/
```

On 7.1.0 and later, a job with retries writes each attempt under `.../attempts/<attemptNumber>/`. Spark event logs are pushed every 30 seconds to a `sparklogs` folder; driver and executor logs upload when the job completes. CloudWatch Logs is off by default and is turned on with `cloudWatchLoggingConfiguration`.

For the Spark UI, ask for a dashboard URL:

```bash
aws emr-serverless get-dashboard-for-job-run \
    --application-id 00fabc123example \
    --job-run-id 00fjobrun12example
```

While the job runs, the URL opens the live Spark UI; afterwards, the Spark History Server. It is valid for one hour. [Part 6](/blog/emr-spark-performance-tuning/) reads this UI for tuning.

## Auto-start, auto-stop and pre-initialized capacity

By default an application **auto-starts** on job submission and **auto-stops** after 15 minutes idle (`idleTimeoutMinutes` accepts 1 to 10,080). Without pre-initialized capacity, each job waits while workers are provisioned. **Pre-initialized capacity** keeps a warm pool so jobs start within seconds:

```bash
aws emr-serverless stop-application --application-id 00fabc123example

aws emr-serverless update-application \
    --application-id 00fabc123example \
    --initial-capacity '{
        "DRIVER":   {"workerCount": 2,  "workerConfiguration": {"cpu": "2vCPU", "memory": "8GB"}},
        "EXECUTOR": {"workerCount": 10, "workerConfiguration": {"cpu": "4vCPU", "memory": "16GB"}}
    }'
```

You pay for warm workers while the application is started, even with no job running, which is why the documentation recommends keeping auto-stop on with them. A job uses the warm workers first and adds more, up to the maximum capacity, then the application shrinks back to the initial count.

Match job sizes to the warm workers. Spark adds 10% memory overhead (minimum 384 MB), so `spark.executor.memory=14g` needs about 15.4 GB and fits a 16 GB worker. A 2 vCPU, 8 GB executor on a 4 vCPU, 16 GB worker uses only half of it.

## Maximum capacity and worker sizes

`maximumCapacity` caps total vCPU, memory and disk across all workers at any moment. Once any one of the three limits is reached, no new workers are created. Size it as a multiple of your worker shape: 50 workers of 4 vCPU, 16 GB and 20 GB disk is `cpu=200vCPU,memory=800GB,disk=1000GB`, which is what the application above uses.

Worker shapes are limited to these combinations:

| vCPU per worker | Memory per worker | Disk per worker |
|---|---|---|
| 1 | 2 to 8 GB, 1 GB steps | 20 to 200 GB |
| 2 | 4 to 16 GB, 1 GB steps | 20 to 200 GB |
| 4 | 8 to 30 GB, 1 GB steps | 20 to 200 GB |
| 8 | 16 to 60 GB, 4 GB steps | 20 to 200 GB |
| 16 | 32 to 120 GB, 8 GB steps | 20 to 200 GB |
| 32 | 60, 120 or 244 GB only | 20 to 200 GB |

You pay only for disk beyond 20 GB per worker. For 32 vCPU workers, executor memory plus overhead must fall within 8 GB of 60, 120 or 244 GB, or the job is rejected. Disk can be `STANDARD` (default) or `SHUFFLE_OPTIMIZED` (`spark.emr-serverless.executor.disk.type`); shuffle-optimized disk is billed for its whole size, including the first 20 GB.

## Spark scaling profiles (EMR 8.2)

EMR 8.2 added **scaling profiles** to EMR Serverless: one property, `spark.emr-serverless.scalingProfile`, that sets a group of `spark.dynamicAllocation.*` values for you.

| Property | `performance-optimized` | `balanced` | `cost-optimized` |
|---|---|---|---|
| `schedulerBacklogTimeout` | 1s | 5s | 10s |
| `sustainedSchedulerBacklogTimeout` | 1s | 15s | 30s |
| `executorAllocationRatio` | 1.0 | 0.5 | 0.33 |
| `executorIdleTimeout` | 60s | 60s | 30s |
| `cachedExecutorIdleTimeout` | not set | 120s | 60s |
| `maxExecutors` | not set | not set | 100 |

From `emr-spark-8.2.0`, jobs use `balanced` unless you choose otherwise. Earlier releases apply no profile, which behaves like `performance-optimized`; an explicit profile applies on any release. So test the upgrade: a job used to fast scale-up will add executors more slowly on 8.2 unless you set `performance-optimized`, at application level (as above) or per job:

```text
--conf spark.emr-serverless.scalingProfile=performance-optimized
```

A `spark.dynamicAllocation.*` property you set yourself overrides the profile's value. Profiles need dynamic allocation and still respect maximum capacity. `balanced` and `cost-optimized` release executors holding cached data sooner, which can force recomputation. The resolved values appear in the Spark UI's Environment tab, not in `get-job-run`.

## Python dependencies

Jobs on release 6.12.0 and later can import pandas, NumPy and PyArrow without setup. For anything else you have two options.

**A packed virtual environment** suits most PySpark jobs. Build it on the same Amazon Linux base, Python version and CPU architecture as the application; one built on an x86 laptop will not load on `ARM64`.

```bash
python3 -m venv pyspark_venvsource
source pyspark_venvsource/bin/activate
pip3 install --upgrade pip
pip3 install psycopg2-binary pyyaml venv-pack
venv-pack -f -o pyspark_venv.tar.gz
aws s3 cp pyspark_venv.tar.gz s3://amzn-s3-demo-bucket/deps/
```

Then point the job at it; `#environment` names the directory Spark extracts it into:

```text
--conf spark.archives=s3://amzn-s3-demo-bucket/deps/pyspark_venv.tar.gz#environment
--conf spark.emr-serverless.driverEnv.PYSPARK_DRIVER_PYTHON=./environment/bin/python
--conf spark.emr-serverless.driverEnv.PYSPARK_PYTHON=./environment/bin/python
--conf spark.executorEnv.PYSPARK_PYTHON=./environment/bin/python
```

**A custom image** suits teams that need OS packages or JDBC drivers, or already scan container images. Start from the EMR Serverless base image for your type and release label (Amazon ECR Public Gallery), make changes as `USER root`, end with `USER hadoop:hadoop`, push to a private ECR repository in the same Region whose policy lets `emr-serverless.amazonaws.com` pull it, and attach it with `--image-configuration '{"imageUri": "123456789012.dkr.ecr.us-east-1.amazonaws.com/emr-spark:etl-v3"}'`. Images are limited to 10 GB, must not change `JAVA_HOME` or `SPARK_HOME`, and must be rebuilt from the new base image when you change release label.

## EMR Serverless or EMR on EC2

| Choose EMR Serverless when | Choose EMR on EC2 when |
|---|---|
| Jobs are batch Spark runs that start, finish and leave nothing running | You need Trino, HBase, Flink or other `emr-7.x` applications |
| Load is spiky, and idle clusters are your main waste | You need SSH, bootstrap actions or node-level control |
| You want per-job cost figures without building chargeback | A shared cluster stays busy enough to beat per-job billing |
| Workers of up to 32 vCPU and 244 GB are enough | You want specific instance families or Spot task fleets |

The PySpark code in [Part 4](/blog/emr-spark-jdbc-database-extract/) and [Part 5](/blog/emr-iceberg-cdc-merge/) runs on either; the submission wrapper changes, and a Serverless application that reads a database in your VPC needs `--network-configuration` with subnet and security group IDs. Serverless also has a lower-cost **Flex** option for fault-tolerant batch jobs, covered in Part 7.

## Summary

- An EMR Serverless application fixes the type, release label and architecture; job runs supply the script, arguments and Spark settings through `start-job-run`.
- The job runtime role trusts `emr-serverless.amazonaws.com` with an `aws:SourceAccount` condition, and should reach only the buckets the job needs.
- Set driver and executor sizes, `executionTimeoutMinutes` and `spark.dynamicAllocation.maxExecutors` in the job request; read `billedResourceUtilization` after each run.
- Keep auto-stop on, size `maximumCapacity` as a multiple of the worker shape, and use pre-initialized capacity only when start time is worth paying for idle workers.
- On `emr-spark-8.2.0` the default scaling profile is `balanced`; set `spark.emr-serverless.scalingProfile` explicitly if a job needs faster scale-up.
- Package Python dependencies as a venv archive built for the same OS, Python version and architecture, or as a custom image from the matching base image.

Next, Part 4 covers pulling Oracle, PostgreSQL and MySQL tables into S3 with Spark JDBC on EMR.

Sources: [Getting started from the AWS CLI](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/gs-cli.html) · [Getting started (runtime role)](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/getting-started.html) · [Job runtime roles](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/security-iam-runtime-role.html) · [create-application CLI reference](https://docs.aws.amazon.com/cli/latest/reference/emr-serverless/create-application.html) · [Architecture options](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/architecture.html) · [Application behavior](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/app-behavior.html) · [Pre-initialized capacity](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/pre-init-capacity.html) · [Using Spark configurations](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/jobs-spark.html) · [Running jobs from the AWS CLI](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/jobs-cli.html) · [Job run states](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/job-states.html) · [GetJobRun](https://docs.aws.amazon.com/emr-serverless/latest/APIReference/API_GetJobRun.html) · [JobRun](https://docs.aws.amazon.com/emr-serverless/latest/APIReference/API_JobRun.html) · [Storing logs](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/logging.html) · [get-dashboard-for-job-run](https://docs.aws.amazon.com/cli/latest/reference/emr-serverless/get-dashboard-for-job-run.html) · [Using scaling profiles](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/scaling-profiles.html) · [Using Python libraries](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/using-python-libraries.html) · [Customizing an EMR Serverless image](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/application-custom-image.html) · [Amazon EMR 8.2 announcement](https://aws.amazon.com/about-aws/whats-new/2026/11/amazon-emr-8.2/) · [emr-spark-8.2.0 release notes](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark820-release.html) · [Amazon EMR pricing](https://aws.amazon.com/emr/pricing/)
