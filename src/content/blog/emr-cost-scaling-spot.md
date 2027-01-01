---
title: 'EMR cost control: auto-termination, instance fleets, Spot, managed scaling and Graviton'
description: 'Part 7 of Amazon EMR, from first cluster to production. What an EMR bill is made of, how to stop paying for idle clusters, instance groups versus instance fleets, where Spot fits and what happens when it is reclaimed, managed scaling and Advanced Scaling, Graviton, EMR Serverless cost controls including Flex, and tagging for chargeback.'
pubDate: 2026-12-31
tags: ['emr', 'cloud', 'dataops']
---

Most EMR money is lost in a few predictable places: idle clusters, On-Demand capacity doing work Spot could do, clusters sized for the peak, and Serverless applications holding warm workers overnight. This part covers each lever with the commands to apply it, building on [Part 2](/blog/emr-first-cluster-ec2/) and [Part 3](/blog/emr-serverless-spark-jobs/).

## What you pay for

| Cost | EMR on EC2 | EMR Serverless |
|---|---|---|
| Compute | EC2 price plus the EMR price per instance, per second, one-minute minimum | vCPU-hours and memory GB-hours from when a worker is ready until it stops, per second, one-minute minimum |
| Disk | EBS volumes you attach | Disk beyond 20 GB per worker (shuffle-optimized disk: the whole size) |
| Storage and I/O | S3 storage and requests at standard rates | The same |
| Network | Data transfer and public IPv4 addresses at standard rates | The same |
| Idle time | Every second the cluster runs, busy or not | Pre-initialized workers while the application is started |

The EMR price is added to the EC2 price. The EC2 purchasing option you choose (On-Demand, Reserved Instances or Spot, which the pricing page describes as up to a 90% discount) applies to the EC2 part.

### A worked example

The Amazon EMR pricing page has an example based on US East (N. Virginia) pricing (read on December 31, 2026): a cluster of three `c4.2xlarge` nodes on On-Demand, at $0.105 per hour EMR and $0.398 per hour EC2 for each node. The page uses an older instance type; the arithmetic is what matters.

| Scenario | Hours per month | Cost per hour (3 nodes) | Compute cost |
|---|---|---|---|
| Always on, 100% of the month | 730 | 3 × ($0.105 + $0.398) = $1.509 | $1,101.57 |
| Transient, 2 hours a day for 30 days | 60 | $1.509 | $90.54 |

The transient cluster costs about 8% of the always-on one; EBS, S3 and data transfer come on top of both. For your own Region and instance types:

```text
EMR on EC2 = Σ over instances ( (EC2 price + EMR price) per hour × hours running )
             + EBS + S3 requests and storage + data transfer
```

For EMR Serverless the formula is per worker:

```text
EMR Serverless = Σ over workers ( vCPU × hours × vCPU-hour rate
                                 + memory GB × hours × GB-hour rate
                                 + (disk GB − 20) × hours × storage rate )
```

25 workers of 4 vCPU and 30 GB for 30 minutes, plus 50 more for 15 minutes, is 100 vCPU-hours and 750 GB-hours. Multiply by your Region's rates, or read `billedResourceUtilization` from `get-job-run`.

## Stop paying for idle clusters

A **transient cluster** is created for a job, runs its steps and terminates (`create-cluster --auto-terminate`). Use it for scheduled batch work. A **long-running cluster** serves notebooks, ad hoc queries or many small jobs, and needs an **auto-termination policy** so it shuts down when nobody uses it.

On releases 6.4.0 and later, EMR treats a cluster as idle when it has no active YARN applications, HDFS use is below 10%, there are no EMR notebook or EMR Studio connections, no on-cluster application UIs are in use and no steps are pending. Set the timeout in seconds; the minimum is 60, the maximum 604,800 (seven days), and the default is one hour.

```bash
# at creation
aws emr create-cluster ... --auto-termination-policy IdleTimeout=3600

# on an existing cluster
aws emr put-auto-termination-policy \
    --cluster-id j-2AXXXXXXGAPLF \
    --auto-termination-policy IdleTimeout=3600
```

Auto-termination is not supported with non-YARN applications such as Presto, Trino or HBase. A shell script on the primary node looks idle to EMR; on 6.4.0 and later, have it touch `/emr/metricscollector/isbusy` periodically. The console turns auto-termination on by default for new clusters from 6.4.0; with the CLI, put the option in every cluster template.

## Instance groups or instance fleets

You choose one model when you create the cluster, and it applies to all nodes for the cluster's lifetime.

| | Uniform instance groups | Instance fleets |
|---|---|---|
| Instance types | One type per group | Up to 5 per fleet, or up to 30 with the CLI or API and an allocation strategy |
| Task capacity | Up to 48 task groups | One task fleet |
| On-Demand and Spot | Chosen per group | A target for each per fleet; EMR fills them with any mix of the listed types |
| Capacity unit | Instance count | Weighted capacity units you assign per type (vCPU is a common choice) |
| Scaling | Managed scaling or custom automatic scaling | Managed scaling |

Fleets are the better default for cost: the more instance types EMR may choose from, the more Spot pools it can draw on. Allocation strategies:

- **On-Demand:** `lowest-price` (the default) or `prioritized`.
- **Spot:** `price-capacity-optimized` (recommended, and the default from release 6.10.0), `capacity-optimized`, `capacity-optimized-prioritized`, `diversified` and `lowest-price`.

A Spot timeout action (`SWITCH_TO_ON_DEMAND` or `TERMINATE_CLUSTER`) applies only while the cluster is provisioning, not to later resizes. This `fleets.json` puts primary and core on On-Demand and task nodes on Spot across five Graviton types, weighted by vCPU:

```json
[
  {
    "Name": "Primary",
    "InstanceFleetType": "MASTER",
    "TargetOnDemandCapacity": 1,
    "InstanceTypeConfigs": [{"InstanceType": "m7g.xlarge"}]
  },
  {
    "Name": "Core",
    "InstanceFleetType": "CORE",
    "TargetOnDemandCapacity": 8,
    "LaunchSpecifications": {
      "OnDemandSpecification": {"AllocationStrategy": "lowest-price"}
    },
    "InstanceTypeConfigs": [
      {"InstanceType": "m7g.xlarge",  "WeightedCapacity": 4},
      {"InstanceType": "m6g.xlarge",  "WeightedCapacity": 4}
    ]
  },
  {
    "Name": "Task",
    "InstanceFleetType": "TASK",
    "TargetSpotCapacity": 32,
    "LaunchSpecifications": {
      "SpotSpecification": {
        "AllocationStrategy": "price-capacity-optimized",
        "TimeoutDurationMinutes": 20,
        "TimeoutAction": "SWITCH_TO_ON_DEMAND"
      }
    },
    "InstanceTypeConfigs": [
      {"InstanceType": "m7g.2xlarge", "WeightedCapacity": 8},
      {"InstanceType": "m6g.2xlarge", "WeightedCapacity": 8},
      {"InstanceType": "r7g.2xlarge", "WeightedCapacity": 8},
      {"InstanceType": "c7g.2xlarge", "WeightedCapacity": 8},
      {"InstanceType": "m8g.2xlarge", "WeightedCapacity": 8}
    ]
  }
]
```

```bash
aws emr create-cluster \
    --name nightly-etl \
    --release-label emr-7.14.0 \
    --applications Name=Spark \
    --use-default-roles \
    --ec2-attributes SubnetIds=['subnet-ab12345c','subnet-de67890f'] \
    --instance-fleets file://fleets.json \
    --auto-termination-policy IdleTimeout=1800 \
    --tags team=data-eng app=nightly-etl
```

Weighted capacity can overshoot the target: if two units are missing and the only available type is worth eight, EMR still launches it.

## Spot: where it fits

The EMR guidelines rank nodes by what losing them costs:

- **Primary:** losing it ends the cluster. Use Spot only when the whole cluster is Spot and sudden termination is acceptable.
- **Core:** they hold HDFS, so losing one risks data loss. Use Spot only when partial HDFS loss is tolerable.
- **Task:** they hold no HDFS data, so losing one loses no data and has minimal effect on the cluster.

So: for long-running and data-critical clusters, primary and core On-Demand with Spot task nodes; for transient, cost-driven or test clusters where losing partial work is acceptable, everything on Spot. Pipelines that read from and write to S3, like the ones in this series, keep little in HDFS, which is what makes Spot task capacity safe for them. You cannot change a node's purchasing option while the cluster runs.

When a Spot task node is reclaimed, Spark reruns its tasks elsewhere, and EMR adds protections:

- **YARN ApplicationMasters on core nodes.** A running job's ApplicationMaster then cannot be lost with a task node. EMR 5.19.0 and later 5.x releases did this with YARN node labels by default; on 6.x the feature is disabled by default, and the guidelines give the `yarn-site` settings `yarn.node-labels.enabled: true` and `yarn.node-labels.am.default-node-label-expression: 'CORE'` to turn it on. Check the behavior of the release you run.
- **Spark decommissioning**, all on by default: `spark.blacklist.decommissioning.enabled` stops new tasks on decommissioning nodes, `spark.resourceManager.cleanupExpiredHost` unregisters their cached and shuffle blocks, and `spark.stage.attempt.ignoreOnDecommissionFetchFailure` keeps their fetch failures from failing stages.

Shuffle output on the reclaimed node is still lost and its stages are recomputed, so shuffle-heavy jobs run longer. Diversifying instance types limits how many executors one reclamation takes.

## EMR managed scaling

Managed scaling (releases 5.30.0 and later, except 6.0.0) resizes core and task capacity from YARN application and executor demand. It works with instance groups and fleets, and only with YARN applications such as Spark, Hive and Flink. You give it limits in `ComputeLimits`:

| Parameter | Meaning |
|---|---|
| `UnitType` | `InstanceFleetUnits` for fleet clusters; `Instances` or `VCPU` for instance groups |
| `MinimumCapacityUnits` | Lower bound for core plus task capacity |
| `MaximumCapacityUnits` | Upper bound for core plus task capacity |
| `MaximumOnDemandCapacityUnits` | Optional. On-Demand ceiling; capacity above it is Spot. Defaults to the maximum |
| `MaximumCoreCapacityUnits` | Optional. Core ceiling; capacity above it goes to task nodes. Defaults to the maximum |

The primary node is never scaled. For the fleet cluster above:

```bash
aws emr put-managed-scaling-policy \
    --cluster-id j-2AXXXXXXGAPLF \
    --managed-scaling-policy '{
        "ComputeLimits": {
            "UnitType": "InstanceFleetUnits",
            "MinimumCapacityUnits": 8,
            "MaximumCapacityUnits": 160,
            "MaximumOnDemandCapacityUnits": 16,
            "MaximumCoreCapacityUnits": 16
        }
    }'
```

EMR applies the limits in order. It scales core nodes until core reaches 16 units, using On-Demand until On-Demand reaches 16 units, and adds the rest as Spot task capacity up to 160. This keeps HDFS on a small, stable On-Demand core and puts the elastic part on Spot. On scale-down, task nodes go first, then core, never below the minimum.

Scale-down is where Spark jobs get hurt. From 5.34.0 and 6.4.0, managed scaling tries, for up to 30 minutes and without guarantee, not to remove nodes holding shuffle data of an active Spark application's current and previous stage, or running its ApplicationMaster. From 7.4.0 the documentation recommends graceful decommissioning that waits for shuffle data:

```json
[
  {"Classification": "yarn-site",
   "Properties": {"yarn.resourcemanager.decommissioning-nodes-watcher.wait-for-shuffle-data": "true"}},
  {"Classification": "spark-defaults",
   "Properties": {"spark.dynamicAllocation.enabled": "true",
                  "spark.shuffle.service.removeShuffle": "true"}}
]
```

### Advanced Scaling

On 7.0 and later, add `"ScalingStrategy": "ADVANCED"` and `UtilizationPerformanceIndex` (1, 25, 50, 75 or 100) to the policy. Low values favor utilization and cost, high values job speed; the documentation suggests starting at 50. It suits batch workloads (keep the default strategy for SQL warehousing and streaming) and is ignored when node labels are configured. To revert, put the policy without the two fields.

### Custom automatic scaling

The older model attaches CloudWatch-alarm rules (for example, add one instance when `YARNMemoryAvailablePercentage` falls below 15%) to individual instance groups. It works only with instance groups, needs an automatic scaling role such as `EMR_AutoScaling_DefaultRole` set when the cluster is created, and should have a scale-in rule alongside each scale-out rule. Reach for it only when you must scale on a custom metric; otherwise managed scaling needs no rule tuning and also works with fleets.

## Graviton

On the `emr-7.x` train, Graviton families including `m6g`, `m7g`, `m8g`, `c7g`, `c8g`, `r7g` and `r8g` are supported from 7.0.0 in US East (N. Virginia); check the supported instance types page for your Region. On EMR Serverless, the documentation states that arm64 costs less than x86 for the same size; set `--architecture ARM64` as in Part 3. For EC2, compare the EMR and EC2 hourly prices of the Graviton and x86 types in your Region, run the job on both, and check that third-party libraries, especially Python packages with native code, have arm64 builds.

## EMR Serverless cost controls

- **Maximum capacity** at application level and `spark.dynamicAllocation.maxExecutors` per job bound what a runaway job can spend.
- **Scaling profiles** on `emr-spark-8.2.0`: `balanced` is the default; `cost-optimized` adds the fewest executors and caps them at 100 unless you set `maxExecutors`.
- **Pre-initialized capacity** is billed while the application is started, even when idle. `billedResourceUtilization` on a job does not include idle pre-initialized workers, so a per-job sum understates the bill when warm pools are large. Keep auto-stop on and the warm pool small.
- **Flex** runs a Spark batch job's executors on spare capacity at a fixed discounted rate, with the driver on a Standard worker. Enable it per run with `start-job-run --flex-execution '{"enabled": true}'`. Workers get two minutes' notice before reclamation and Spark retries their tasks. A run fails if no executor joins within 20 minutes, with no automatic fallback, so have your orchestrator resubmit without Flex. It excludes Hive, streaming, interactive sessions and 1 or 2 vCPU executors. Use it for nightly ETL and backfills, not jobs with deadlines.

## Tagging and chargeback

On EMR on EC2, tags given to `create-cluster --tags` are applied to every EC2 instance in the cluster, so one key links the EMR and EC2 lines of the bill. Pick a short, enforced set of keys, such as `team`, `app` and `env`, and turn them on as cost allocation tags in the Billing console so Cost Explorer can group by them.

On EMR Serverless, costs land on the application by default. For per-job chargeback, turn on **job-level cost allocation**, which is off by default and can only be changed while the application is `CREATED` or `STOPPED`:

```bash
aws emr-serverless update-application \
    --application-id 00fabc123example \
    --job-level-cost-allocation-configuration '{"enabled": true}'
```

Costs are then attributed to job run IDs and job run tags in Cost Explorer and the Cost and Usage Report, from that point forward only. Because costs no longer roll up to the application, tag every job run with the application name. Flex usage appears as separate line items.

## Summary

- EMR on EC2 costs EC2 plus a per-instance EMR charge, per second, plus EBS, S3 and data transfer; idle time is the largest avoidable cost.
- Use transient clusters for scheduled jobs and an auto-termination policy (60 to 604,800 seconds) on every long-running cluster.
- Prefer instance fleets with several instance types, `price-capacity-optimized` Spot for task nodes and On-Demand for primary and core.
- Set managed scaling with `MaximumCoreCapacityUnits` and `MaximumOnDemandCapacityUnits` so core stays On-Demand and growth comes from Spot; try Advanced Scaling on batch clusters.
- On Serverless, cap capacity, keep warm pools small with auto-stop, consider Flex for non-urgent batch, and turn on job-level cost allocation with consistent job tags.

Next, Part 8 covers troubleshooting: failed steps, where logs live, YARN memory kills, S3 503s, bootstrap failures, and CloudWatch metrics and alarms.

Sources: [Amazon EMR pricing](https://aws.amazon.com/emr/pricing/) · [Auto-termination policy](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-auto-termination-policy.html) · [create-cluster CLI reference](https://docs.aws.amazon.com/cli/latest/reference/emr/create-cluster.html) · [Instance fleets](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-instance-fleet.html) · [Instance fleets or uniform instance groups](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-instance-group-configuration.html) · [Instance types and Spot best practices](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-plan-instances-guidelines.html) · [Configure Spark (decommissioning)](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark-configure.html) · [Managed scaling](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-managed-scaling.html) · [Node allocation strategy and scenarios](https://docs.aws.amazon.com/emr/latest/ManagementGuide/managed-scaling-allocation-strategy.html) · [ComputeLimits](https://docs.aws.amazon.com/emr/latest/APIReference/API_ComputeLimits.html) · [ManagedScalingPolicy](https://docs.aws.amazon.com/emr/latest/APIReference/API_ManagedScalingPolicy.html) · [Advanced Scaling](https://docs.aws.amazon.com/emr/latest/ManagementGuide/managed-scaling-allocation-strategy-optimized.html) · [Custom automatic scaling](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-automatic-scaling.html) · [Supported instance types](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-supported-instance-types.html) · [EMR Serverless architecture options](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/architecture.html) · [Pre-initialized capacity](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/pre-init-capacity.html) · [JobRun](https://docs.aws.amazon.com/emr-serverless/latest/APIReference/API_JobRun.html) · [Using scaling profiles](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/scaling-profiles.html) · [Flex](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/jobs-flex-execution.html) · [Job-level cost allocation](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/jobs-job-level-cost-allocation.html) · [Tag EMR resources for billing](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-plan-tags-billing.html)
