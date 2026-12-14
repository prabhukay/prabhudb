---
title: 'Anomaly detection on database telemetry that does not cry wolf'
description: 'Why static thresholds and mean-plus-three-sigma fail on database metrics, and how to build robust, seasonal baselines with median and MAD in plain SQL, plus the persistence and floor rules that keep pages meaningful.'
pubDate: 2026-12-14
tags: ['observability', 'autonomous-db']
draft: true
---

Every automated remediation, every AI incident assistant and every capacity forecast starts with the same question: *is this normal?* Get that wrong and everything downstream inherits the error. An agent that reacts to noise does damage. An agent that misses real problems is pointless.

Most database alerting still answers "is this normal?" with one of two tools: a fixed threshold or a mean plus three standard deviations. Both break on real database telemetry, for reasons that are easy to fix once named. This post builds a better baseline in plain SQL, and you can try the same method on your own numbers with the [telemetry anomaly baseline calculator](/prabhudb/tools/anomaly-baseline/).

## Why the usual approaches fail

**Fixed thresholds** ("alert when average active sessions exceed 20") ignore that the same value means different things at different times. Twenty is a quiet Monday morning on a busy OLTP database and a crisis at 3 a.m. You end up choosing between paging every Monday and missing every night-time incident.

**Mean plus three sigma** sounds statistical but assumes roughly normal, symmetric data. Database metrics are neither:

- They are **skewed**. Latency and wait time have a floor near zero and a long tail.
- They are **spiky**. A single batch job or cache flush produces values far from the centre.
- Those spikes **inflate the standard deviation**, which raises the threshold, which hides the next spike. The method gets less sensitive precisely when the data gets more interesting.
- They are **seasonal**. Business hours, nightly batch, month-end and weekly backups all shift the normal level.

## The fix, part one: median and MAD

Replace the mean with the **median** and the standard deviation with the **median absolute deviation (MAD)**: the median of each point's distance from the median. A handful of extreme values barely moves either.

Each point then gets a **modified z-score**:

```text
robust_z = 0.6745 × (value − median) / MAD
```

The constant 0.6745 scales MAD so the score is comparable to an ordinary z-score on normal data. A widely used starting threshold is `robust_z > 3.5`.

## The fix, part two: seasonality by hour of week

Compute a separate median and MAD for each **hour of the week** (168 buckets: Monday 00:00 through Sunday 23:00). Now 9 a.m. Tuesday is compared with previous Tuesdays at 9 a.m., not with an all-day average. If your workload has a strong monthly cycle, such as month-end close, add a calendar flag for those days and baseline them separately.

You need enough history for each bucket to be meaningful. Six to eight weeks gives six to eight samples per hour-of-week bucket, which is a reasonable minimum for a median.

## Building it in SQL

Assume metrics land in a simple table, one row per sample:

```sql
CREATE TABLE db_metrics (
  ts      timestamptz      NOT NULL,
  db_name text             NOT NULL,
  metric  text             NOT NULL,   -- 'aas', 'p95_latency_ms', 'wal_bytes_per_s', ...
  value   double precision NOT NULL
);
```

Build the baseline from the last eight weeks, rolled up to hourly values first so that a single noisy sample does not dominate:

```sql
SET TIME ZONE 'America/Los_Angeles';  -- bucket by the workload's local time

CREATE TABLE metric_baseline AS
WITH hourly AS (
  SELECT db_name, metric,
         date_trunc('hour', ts)                                          AS hour,
         extract(isodow FROM ts)::int * 24 + extract(hour FROM ts)::int  AS how,
         avg(value)                                                      AS value
  FROM   db_metrics
  WHERE  ts >= now() - interval '8 weeks'
  GROUP  BY 1, 2, 3, 4
),
med AS (
  SELECT db_name, metric, how,
         percentile_cont(0.5) WITHIN GROUP (ORDER BY value) AS median,
         count(*)                                            AS samples
  FROM   hourly
  GROUP  BY 1, 2, 3
)
SELECT m.db_name, m.metric, m.how, m.median, m.samples,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY abs(h.value - m.median)) AS mad
FROM   med m
JOIN   hourly h USING (db_name, metric, how)
GROUP  BY m.db_name, m.metric, m.how, m.median, m.samples;
```

Then score recent hours against their bucket:

```sql
WITH recent AS (
  SELECT db_name, metric,
         date_trunc('hour', ts)                                          AS hour,
         extract(isodow FROM ts)::int * 24 + extract(hour FROM ts)::int  AS how,
         avg(value)                                                      AS value
  FROM   db_metrics
  WHERE  ts >= now() - interval '6 hours'
  GROUP  BY 1, 2, 3, 4
)
SELECT r.db_name, r.metric, r.hour, r.value, b.median,
       0.6745 * (r.value - b.median)
         / greatest(b.mad, 0.05 * abs(b.median), 0.1)  AS robust_z
FROM   recent r
JOIN   metric_baseline b USING (db_name, metric, how)
WHERE  b.samples >= 6
ORDER  BY robust_z DESC;
```

Rebuild the baseline daily or weekly. Exclude known incident windows from the history if you record them, so last month's outage does not become part of "normal".

The same logic works in any engine with a percentile function: `PERCENTILE_CONT ... WITHIN GROUP` exists in Oracle and SQL Server, and `MEDIAN` is available in Oracle as a shorthand.

## Three rules that make it page-worthy

The statistics above find unusual points. Three extra rules turn unusual points into alerts a human will thank you for.

### 1. Put a floor under MAD

On a very stable metric, MAD can be tiny, and then any wobble produces an enormous z-score. The scoring query above divides by `greatest(mad, 0.05 * abs(median), 0.1)`: the larger of the measured spread, 5% of the typical level, and an absolute minimum that makes sense for the metric's units. Choose the absolute floor per metric. A 0.1 change in average active sessions is noise, while 0.1 seconds of replication lag might not be.

### 2. Require persistence

One unusual hour, or one unusual five-minute sample, is often a backup, a report or a deploy. Fire only when the condition holds for several consecutive intervals, for example three of the last four five-minute samples. You trade a few minutes of detection delay for a large drop in one-sample blips. For metrics where a single sample really is an emergency (errors, failed logins, replication stopped), keep a separate fixed rule.

### 3. Direction matters

For most performance metrics only *high* is bad. For throughput metrics such as transactions per second or rows ingested, *low* is the signal: a sudden drop to a fraction of normal at a busy hour is often the earliest sign that the application cannot reach the database. Score each metric in the direction that matters for it.

## Which metrics to baseline

Start with a small set that together describe health from the outside in:

| Metric | Why |
|---|---|
| Average active sessions (or DB time per second) | One number for load; rises with both demand and contention |
| p95 or p99 statement latency for key statements | What users feel |
| Transactions or calls per second | Drops reveal upstream or connectivity problems |
| Error and rollback rate | Separates "slow" from "failing" |
| WAL or redo generation rate | Unexpected write volume from runaway jobs or bulk changes |
| Replication or apply lag | Recovery point at risk |

Wait-class breakdowns (I/O, lock, CPU) are better used for *diagnosis* once an alert fires than as alerts themselves.

## Measure the alerts, not just the metrics

Record every alert and whether a human judged it real. Over a month this gives you precision (the share of alerts that were real) and, if you also record incidents found another way, a rough recall. Tune `k`, the floor and the persistence rule per metric against those numbers rather than by feel. If precision is low, raise `k` or lengthen persistence. If incidents are being found by customers first, lower `k` for the metric that would have caught them.

## Why this matters for AI in operations

An AI agent or incident assistant consumes these signals. If the baseline is noisy, the agent either acts on noise or learns to ignore alerts, exactly like a tired human. A robust, seasonal, persistence-filtered baseline is the cheapest improvement you can make to any automated operations system, and it needs no model at all. Get "is this normal?" right first. Everything clever comes after.
