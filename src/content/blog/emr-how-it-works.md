---
title: 'How Amazon EMR works: deployment options, releases, nodes, storage and billing'
description: 'Part 1 of Amazon EMR, from first cluster to production. The three ways to run EMR (on EC2, Serverless, on EKS), the emr-7.x and emr-spark-8.x release trains, primary, core and task nodes, why durable data lives in S3 and not HDFS, how each option is billed, and how to choose.'
pubDate: 2026-12-31
tags: ['emr', 'cloud', 'dataops']
---

Amazon EMR is AWS's managed platform for open-source data processing engines, Apache Spark above all. You pick a release, and EMR installs a tested set of applications on compute it provisions, runs your jobs, and can shut everything down afterwards. For a DBA or data engineer, it is the usual answer to "this transformation is too big for the database server" or "we need to land this data in S3 as tables".

This series takes EMR from first principles to production. This part covers the vocabulary and the choices you make before writing any code. Then come a first cluster on EC2 with the AWS CLI ([Part 2](/blog/emr-first-cluster-ec2/)), EMR Serverless applications and job runs ([Part 3](/blog/emr-serverless-spark-jobs/)), extracting Oracle, PostgreSQL and MySQL tables into S3 with Spark JDBC ([Part 4](/blog/emr-spark-jdbc-database-extract/)), Iceberg tables and `MERGE INTO` for change data ([Part 5](/blog/emr-iceberg-cdc-merge/)), Spark performance tuning ([Part 6](/blog/emr-spark-performance-tuning/)), cost, scaling and Spot ([Part 7](/blog/emr-cost-scaling-spot/)) and troubleshooting ([Part 8](/blog/emr-troubleshooting/)). The examples use the releases current in December 2026: `emr-spark-8.2.0` for Spark work and `emr-7.14.0` where an application needs the 7.x train.

## Three ways to run EMR

EMR is one service with three deployment options. They share release versions and the same Spark runtime, but they differ in who manages the compute and how you are billed.

| | EMR on EC2 | EMR Serverless | EMR on EKS |
|---|---|---|---|
| What you create | A **cluster** of EC2 instances | An **application** tied to a release and a runtime (Spark or Hive) | A **virtual cluster**: an EKS namespace that EMR is registered with |
| Unit of work | A **step**, or anything you run on the cluster yourself | A **job run** | A **job run** |
| Who manages the compute | You choose instance types and counts; EMR provisions and configures them | EMR picks and scales workers per job | Your EKS cluster, on EC2 or Fargate |
| Applications | Full release: Spark plus (on 7.x) Hive, Trino, Presto, Flink, HBase and more | Spark and Hive | Spark jobs on Kubernetes |
| Billing | EMR per-second charge added to EC2 (and EBS) | vCPU, memory and storage consumed by workers | vCPU and memory requested by each pod, added to EKS and compute costs |

**EMR on EC2** gives the most control: real instances you can SSH into, every application the release offers, and knobs for instance types, Spot, scaling and bootstrap scripts. You also own the idle time: a cluster in the `WAITING` state keeps running, and keeps generating charges, until something terminates it.

**EMR Serverless** removes the cluster. EMR "automatically determines the resources that the application needs, gets these resources to process your jobs, and releases the resources when the jobs finish". Each job run carries its own IAM runtime role, and for work that must start in seconds you can keep **pre-initialized capacity**, a warm pool of workers.

**EMR on EKS** runs EMR's Spark on a Kubernetes cluster you already operate. A virtual cluster maps to one namespace and creates no billable resources of its own. The API name is **EMR containers**, so the CLI commands are `aws emr-containers ...`.

## Releases: two trains

Everything EMR installs is decided by the **release label** you pass when you create a cluster or application. A release is "a set of open-source applications from the big-data ecosystem", packaged and tested together. You do not pick a Spark version; you pick a release, and it decides the Spark, Iceberg, Python and Java versions.

Since 2026 there are two release trains:

- **`emr-7.x`** labels such as `emr-7.14.0`: the full Hadoop-ecosystem release.
- **`emr-spark-8.x`** labels such as `emr-spark-8.2.0`: the "AWS runtime for Apache Spark", a Spark-only release. Note the label format. The release guide says "The release label is emr-spark-8.0.0, not emr-8.0.0", and the same pattern holds for 8.1 and 8.2.

| | `emr-7.14.0` | `emr-spark-8.2.0` |
|---|---|---|
| Released | September 8, 2026 | November 18, 2026 (Long Term Support) |
| Standard support until | September 8, 2028 | November 17, 2028 |
| Spark | 3.5.8 | 4.1.3 |
| Scala | 2.12 | 2.13 |
| Python | 3.9, 3.11 | 3.11, 3.13 |
| Java | Corretto 17 default for most applications | 17 default, 21 available |
| Table formats | Iceberg 1.10.1, Delta 3.3.2, Hudi 1.0.2 | Iceberg 1.11.0, Delta 4.2.0, Hudi 1.1.1 |
| Other applications | Hive 3.1.3, Trino 479, Presto, Flink 1.20, HBase 2.6, Phoenix, Tez, Pig, Oozie, Livy, JupyterHub, Zeppelin, Hue | Livy, JupyterEnterpriseGateway, CloudWatch agent |
| S3 access | S3A serves `s3://` paths since 7.10.0; EMRFS still ships | S3A only; EMRFS and S3 Select removed |
| Deployment options | EC2, EKS, Serverless | EC2, EKS, Serverless |

The 8.x train is not a drop-in upgrade. The release notes list the changes that break existing jobs:

- **ANSI SQL mode is on by default.** Some implicit casts that used to succeed now raise errors, which is closer to what Oracle or PostgreSQL do with a bad cast.
- **Scala 2.13.** Custom JARs built against Scala 2.12 must be rebuilt.
- **AWS SDK for Java v1 is removed.** Use SDK v2.
- **EMRFS and S3 Select are removed.** Use the S3A connector for S3.
- **Not included:** Hive server applications, Trino, Presto, Flink, HBase, Phoenix, Tez, Pig, Oozie, JupyterHub, Zeppelin and Hue. For Flink, HBase, Phoenix, Tez, Trino and Presto, the documentation says to use EMR 7.x.

The rule this series follows: new Spark work goes on `emr-spark-8.2.0`; anything that needs Hive, Trino, Flink or HBase on the same cluster goes on `emr-7.x`. New releases reach AWS Regions over several days, so the newest label may not be in your Region on its release date.

## Nodes on EMR on EC2

An EMR on EC2 cluster is a set of EC2 instances, each called a **node**, in one of three roles.

**Primary node.** Every cluster has one. It "manages the cluster and typically runs the primary components of distributed applications": the YARN ResourceManager, which hands out CPU and memory to applications, and the HDFS NameNode, which tracks where each block of HDFS data lives. In MPP database terms it is the coordinator: it holds the metadata and the scheduler, not the bulk of the data. For high availability you can launch three primary nodes (EMR 5.23.0 and later), and EMR fails over to a standby if one fails.

**Core nodes.** These run the HDFS DataNode daemon, so they store HDFS data, and the YARN NodeManager, so they run work such as Spark executors. Because they hold HDFS blocks, the documentation warns that terminating core nodes "risks data loss", so take care with Spot Instances here.

**Task nodes.** These are optional and add compute only. They run executors but no DataNode, so they are safe to add and remove and a natural home for Spot Instances. To keep jobs alive when task nodes disappear, EMR keeps YARN application masters (in Spark's cluster mode, the driver runs inside one) off them, using YARN node labels; in EMR 7.x you can restrict application masters to On-Demand nodes.

### Instance groups or instance fleets

You choose one of two ways to describe the nodes, once, at cluster creation. The choice "applies for the lifetime of the cluster, and instance fleets and instance groups cannot coexist in a cluster."

- **Uniform instance groups** are the simpler setup: one primary group, one core group and up to 48 task groups, each scaled by adding or removing instances.
- **Instance fleets** list several instance types per node type (up to five, or up to 30 through the CLI or API with an allocation strategy) with separate On-Demand and Spot **target capacities**, and EMR picks any mix of the listed types to meet them.

Part 2 uses instance groups; Part 7 covers fleets and Spot.

## Storage: why durable data lives in S3

EMR on EC2 gives you three kinds of storage:

| Storage | Scheme | Lifetime | Use it for |
|---|---|---|---|
| HDFS | `hdfs://` (or no prefix) | Reclaimed when the cluster terminates | Intermediate results between steps, caches |
| Amazon S3 | `s3://`, `s3a://` | Independent of any cluster | Input data, output tables, scripts, logs |
| Local disk (instance store or EBS) | No prefix | The life of the instance | Scratch space, shuffle and spill files; HDFS sits on it |

The termination guide puts it plainly: "HDFS data is lost when the cluster is terminated." Treat HDFS like a temporary tablespace: fast and useful during a job, but never the only copy of anything. Durable data belongs in S3, which outlives every cluster and every Serverless job run.

That separation of storage and compute is what makes EMR economical. Because the cluster holds nothing you need to keep, you can create it for one job, size it for that job and terminate it afterwards, the opposite of how you treat a database server.

S3 is reached through a Hadoop file system connector. Before EMR 7.10.0, `s3://` paths went through EMRFS, EMR's own connector. From 7.10.0, `s3://`, `s3a://` and `s3n://` paths go through **S3A**, the open-source connector, and on the 8.x train S3A is the only option. Your code keeps using `s3://amzn-s3-demo-bucket/...` paths; what changes is which connector settings apply.

Table metadata usually lives in the **AWS Glue Data Catalog**, the data dictionary for tables whose files sit in S3 (Part 5).

## How work runs

On EMR on EC2 you give the cluster work as **steps**, either defined at creation (the cluster can terminate when they finish, the "transient cluster" pattern) or submitted later with `aws emr add-steps`, or you SSH to the primary node and work interactively. A step is usually one `spark-submit`. Steps run one after another and move through `PENDING`, `RUNNING` and `COMPLETED`, or `FAILED` and `CANCELLED`. Each step has an `ActionOnFailure` setting that decides what a failure does to the rest of the cluster:

| `ActionOnFailure` | Effect |
|---|---|
| `CONTINUE` | Ignore the failure and run the next step |
| `CANCEL_AND_WAIT` | Cancel the remaining steps and leave the cluster running |
| `TERMINATE_CLUSTER` | Terminate the cluster |

The cluster moves through `STARTING` (provisioning instances), `BOOTSTRAPPING` (running bootstrap actions), `RUNNING` (steps running), `WAITING` (idle), then `TERMINATING` and `TERMINATED`. A failure ends in `TERMINATED_WITH_ERRORS` and deletes data stored on the cluster, unless termination protection is on.

Inside a Spark job, on any deployment option, the **driver** plans the work much like a query coordinator building an execution plan, and **executors** run tasks on partitions of the data in parallel. When rows with the same key must meet (a join, a `GROUP BY`, a sort), Spark redistributes them between executors in a **shuffle** that writes to local disk and crosses the network. It is the closest relative of a hash join or sort spilling to temp, and where most tuning effort goes (Part 6).

## How billing works

**EMR on EC2.** "You pay a per-second rate for every second you use, with a one-minute minimum." The EMR charge is added to the EC2 price of each instance, and attached EBS volumes are billed separately. EC2 purchasing options (On-Demand, Reserved Instances, Savings Plans, Spot) change the EC2 part of the bill, not the EMR charge. The cost driver is time the cluster is up, busy or not. **Auto-termination** ends a cluster after an idle period between one minute and seven days. On EMR 6.4.0 and later the console turns it on by default with a one-hour timeout; with the CLI you set `--auto-termination-policy` yourself. A transient cluster created with `--auto-terminate` ends when its last step finishes.

**EMR Serverless.** "You pay for the amount of vCPU, memory, and storage resources consumed by your applications", metered from the time workers are ready until they stop, rounded up to the nearest second with a one-minute minimum. The first 20 GB of ephemeral storage per worker is included by default. There is also a lower-cost **Flex** option for Spark batch jobs "that do not have strict completion time requirements".

**EMR on EKS.** The EMR charge is based on the vCPU and memory requested by each job's pods, rounded up to the nearest second, and it is added to what you already pay for EKS and the EC2 or Fargate capacity underneath.

## Choosing a deployment option

- **EMR on EC2** when you need applications beyond Spark (Hive, Trino, Flink, HBase on 7.x), SSH access, long-lived interactive clusters, or control of Spot and instance mixes.
- **EMR Serverless** for scheduled Spark or Hive batch jobs where you would rather not size or terminate clusters, and for spiky workloads where idle clusters waste money.
- **EMR on EKS** when your team already runs EKS and wants Spark to share that capacity and tooling.

This series starts on EC2, where you can see how Spark behaves on real nodes, then moves to Serverless.

## Summary

- EMR installs and runs a tested set of open-source engines; the release label decides every version.
- There are two release trains: `emr-7.x` for the full Hadoop ecosystem and `emr-spark-8.x` (Spark 4.1.3 in `emr-spark-8.2.0`, an LTS release) for Spark-only work with ANSI mode, Scala 2.13 and S3A.
- On EC2, the primary node coordinates, core nodes store HDFS and compute, and task nodes only compute.
- HDFS disappears with the cluster; durable data, scripts and logs belong in S3, with the Glue Data Catalog holding table metadata.
- EC2 clusters bill per second while they exist, Serverless bills for resources consumed by workers, and EKS bills for pod requests; idle clusters are the most common waste.

Next, Part 2 creates a first cluster on EMR on EC2 with the AWS CLI, runs a PySpark job as a step, and finds its logs and Spark UI.

Sources: [Amazon EMR release emr-spark-8.2.0](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark820-release.html) · [emr-spark-8.0.0 release notes](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark800-release.html) · [emr-spark-8.1.0 release notes](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark810-release.html) · [Amazon EMR 8.2 announcement](https://aws.amazon.com/about-aws/whats-new/2026/11/amazon-emr-8.2/) · [Amazon EMR release 7.14.0](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-7140-release.html) · [About Amazon EMR releases](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-release-components.html) · [Node types](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-master-core-task-nodes.html) · [Instance fleets or uniform instance groups](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-instance-group-configuration.html) · [Storage and file systems](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-plan-file-systems.html) · [Cluster overview and lifecycle](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-overview.html) · [Terminate a cluster](https://docs.aws.amazon.com/emr/latest/ManagementGuide/UsingEMR_TerminateJobFlow.html) · [Auto-termination policy](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-auto-termination-policy.html) · [What is EMR Serverless?](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/emr-serverless.html) · [EMR on EKS concepts](https://docs.aws.amazon.com/emr/latest/EMR-on-EKS-DevelopmentGuide/emr-eks-concepts.html) · [Amazon EMR pricing](https://aws.amazon.com/emr/pricing/)
