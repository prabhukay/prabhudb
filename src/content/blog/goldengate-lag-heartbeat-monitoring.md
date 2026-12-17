---
title: 'Measuring GoldenGate lag you can trust: heartbeat tables and GG_LAG'
description: 'Part 7 of Oracle GoldenGate, from migration to active-active. What process lag really measures, why it can look fine while data is hours behind, and how heartbeat tables give you end-to-end lag per path, with history you can alert on.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'observability']
---

"Is the target up to date?" is the question everybody asks about replication, and the `LAG` command is where most people look for the answer. It is a useful number, but it answers a narrower question than people think. This part explains what each lag number means and how to get an end-to-end figure you can put on a dashboard and alert on.

## What process lag measures

GoldenGate defines lag per process:

- **Extract lag** is the time between when Extract processed a record and the record's timestamp in the source.
- **Replicat lag** is the time between when Replicat last processed a record and that record's timestamp in the trail.

```text
LAG EXTRACT exte
LAG REPLICAT repe
INFO ALL
```

`LAG`, `SEND EXTRACT` and `SEND REPLICAT` give a current figure. `INFO` also shows a lag, but it is based on the last checkpoint, so the documentation calls it less accurate than `LAG`.

The catch is the phrase "last processed a record". If nothing changes on the source for ten minutes, there is nothing to process, and lag can look small while you have no evidence that the pipeline works at all. And if a distribution path is stopped, Replicat has nothing to read, its lag stays at whatever it was, and the target silently falls behind. Negative lag means the clocks on the two systems disagree.

## Heartbeat tables: a change you control

The fix is to send a known change through the pipeline on a schedule and timestamp it at every stage. That is what heartbeat tables do.

Create them on every source and target database, then restart the existing processes so they pick them up:

```text
-- source deployment
DBLOGIN USERIDALIAS ggeast DOMAIN OracleGoldenGate
ADD HEARTBEATTABLE

-- target deployment
DBLOGIN USERIDALIAS ggwest DOMAIN OracleGoldenGate
ADD HEARTBEATTABLE
```

On Oracle, this creates a scheduler job that updates the source heartbeat row every minute by default, and a purge job for history, which is kept for 30 days by default. Each heartbeat record travels through Extract, the distribution path and Replicat like any other change, and each process stamps it. On the target the record lands in the heartbeat table with all the timestamps, so you can see how long each stage took.

Keep the default frequency unless you have a reason not to, and use the same frequency on every database. The documentation recommends 30 to 60 seconds.

## Reading the lag

Query the views in the GoldenGate schema on the target (`ggadmin` in this series):

```sql
SELECT incoming_path,
       incoming_lag,             -- seconds, source heartbeat to arrival here
       incoming_heartbeat_age    -- seconds since the last heartbeat arrived
FROM   ggadmin.gg_lag;
```

Two numbers matter:

- **`INCOMING_LAG`**: how old the data was when it arrived. This is the end-to-end replication delay.
- **`INCOMING_HEARTBEAT_AGE`**: how long ago the last heartbeat arrived. This is the number that catches a stopped path or a hung process. If heartbeats are generated every minute and the age is twenty minutes, something stopped twenty minutes ago, whatever `LAG` says.

`GG_LAG_HISTORY` keeps the history, with lag broken down by stage, so you can see whether delay builds up in Extract, in the path or in Replicat. Check the exact stage column names in your database before you build reports on them.

In a one-way setup, only the target has lag information; the source's heartbeat table stays empty. In a bidirectional setup each side sees both incoming and outgoing lag. If the source and target databases have the same name, the outgoing columns are not populated, which matters for clones.

## When heartbeats stop

If heartbeat age keeps growing, first check that heartbeats are being generated at all. On Oracle the update runs as a scheduler job:

```sql
SELECT start_date, last_start_date, next_run_date
FROM   dba_scheduler_jobs
WHERE  job_name = 'GG_UPDATE_HEARTBEATS';
```

If `NEXT_RUN_DATE` is in the past, the job is not running. The documented common cause is `JOB_QUEUE_PROCESSES` set too low, often to 0, which also stops every other scheduler job in the database. If the job runs, walk the pipeline: `INFO ALL` on both deployments, `INFO DISTPATH`, then the Extract and Replicat reports.

## Alerts that are worth waking up for

| Alert | Condition | Why |
|---|---|---|
| Pipeline stopped | Heartbeat age above about five intervals | Catches stopped paths and hung processes even when nobody writes |
| Falling behind | Incoming lag above your target (say 5 minutes) for 15 minutes | Sustained, not one spike during a batch |
| Process down | Extract, path or Replicat not running | Direct and cheap |
| Abend | Any process in `ABENDED` | Needs a person; see Part 8 |
| Trail or archive space | Trail file system or archive log destination above a threshold | A full disk stops capture and can stop the database |

The Administration Service can also run a lag report task that checks lag every few minutes and writes a warning when it exceeds a threshold. Many teams also scrape the same numbers into their own monitoring.

## What lag cannot tell you

Lag tells you data is arriving on time. It does not tell you the data is right. A Replicat that discards errors keeps lag at zero while the target drifts away from the source. Watch the discard file and exception tables ([Part 8](/blog/goldengate-troubleshooting-replicat-errors/)), and compare content on a schedule.

## Summary

- `LAG` measures per-process delay since the last record processed, and can look fine when nothing flows.
- Heartbeat tables send a timestamped change through the whole pipeline on a schedule.
- Alert on heartbeat age for stopped pipelines and on incoming lag for slow ones.
- Low lag is not correctness; watch errors and compare data too.

Next, Part 8 is about what to do when Replicat stops with an error.

Sources: [Monitor lag](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/monitor-monitor-lag.html) · [ADD HEARTBEATTABLE](https://docs.oracle.com/en/database/goldengate/core/26/gclir/add-heartbeattable.html)
