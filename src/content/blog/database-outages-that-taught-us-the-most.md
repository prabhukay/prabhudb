---
title: 'The database outages that taught us the most'
description: 'Six public database incidents, from GitLab''s 2017 data loss to Snowflake''s 13-hour outage in 2025: what happened, the root cause in plain words, the lesson, and what you can check on Monday.'
pubDate: 2026-12-31
tags: ['troubleshooting', 'backup-recovery', 'observability']
draft: false
---

A 43-second network blip cost one company 24 hours of degraded service. A routine database upgrade from a cloud provider cost another two and a half days of intermittent failures. Adding one empty column to a table took a third company's API down. None of these needed an exotic bug. Each one was an ordinary mechanism (a backup, a failover, a connection pool, a schema change) behaving exactly as built, in a situation nobody had tested.

The companies below published what went wrong, which is a gift to everyone else. Here are six of those writeups, each with what happened, the root cause in plain words, the lesson, and something you can check on Monday. All facts come from the company's own postmortem or, where none is public, from reputable reporting.

## GitLab, January 2017: the backups that weren't there

**What happened.** On January 31, 2017, replication from GitLab.com's primary PostgreSQL server to its secondary broke under heavy load. While rebuilding the secondary, an engineer ran the command to wipe the data directory on the primary by mistake. They stopped it within a second or two, but by then "around 300 GB of data had already been removed," according to [GitLab's postmortem](https://about.gitlab.com/blog/postmortem-of-database-outage-of-january-31/).

**Root cause.** The deletion was the trigger. The real damage came from the backups. The `pg_dump` backup job ran version 9.2 of the tool against a PostgreSQL 9.6 database, failed, and left the S3 bucket empty. Its failure emails were rejected by the receiving mail server, so nobody saw them. Azure disk snapshots were enabled for other servers but not for the database servers. What saved the day was a manual LVM snapshot (a copy of the disk taken at the storage layer) that happened to be about six hours old. GitLab estimated that the lost window affected roughly 5,000 projects, 5,000 comments and 700 user accounts, and the restore took roughly 18 hours because copying the data ran on slow disks.

**The lesson.** A backup job that reports success is not a backup. GitLab's own analysis found that nobody owned testing the backup procedure.

**What you can do Monday.** Restore last night's backup into a scratch instance and check a business fact, not just a row count. The [restore drill](/blog/backup-restore-drill/) on this site walks through one. Then make sure backup failure alerts reach a channel a human reads.

## GitHub, October 2018: a 43-second partition, a day of recovery

**What happened.** At 22:52 UTC on October 21, 2018, maintenance work cut the link between GitHub's US East Coast network hub and its primary East Coast data center. Connectivity came back after 43 seconds. In that window, [GitHub's post-incident analysis](https://github.blog/news-insights/company-news/oct21-post-incident-analysis/) explains, its failover tool, Orchestrator, reached consensus without the East Coast site and promoted MySQL primaries in the West Coast data center. Applications started writing there as soon as the network returned.

**Root cause.** The East Coast primaries held a small set of writes that had never replicated west, and the West Coast now had writes the East lacked. Neither side was complete, so a simple fail-back was impossible. One of the busiest clusters had 954 such writes. GitHub chose data integrity over speed: it restored from backups (taken every four hours, multiple terabytes, hours to transfer and prepare), paused webhooks and GitHub Pages builds, and worked through reconciling the stray writes. Service was degraded for 24 hours and 11 minutes.

**The lesson.** Automatic failover is a decision made for you in seconds. GitHub's first fix was to stop Orchestrator from promoting primaries across regional boundaries, and the post commits to testing failure assumptions before they reach users.

**What you can do Monday.** Write down exactly when your failover tooling will promote a replica, and to where. Then ask what happens to writes that reached the old primary but not the new one.

## Clerk, September 2025: a minor upgrade removes a hidden rate limiter

**What happened.** On September 14, 2025, Clerk's cloud provider automatically applied a minor-version PostgreSQL upgrade. From September 15 to 18, Clerk saw intermittent request failures and latency spikes, about 62 hours in total, per [its postmortem](https://clerk.com/blog/2025-09-18-database-incident-postmortem).

**Root cause.** Before the upgrade, PostgreSQL granted new connections slowly enough that it acted, in Clerk's words, as "a natural rate limiter." After the upgrade, large batches of connections could be granted almost at once. Every application container had a connection pool with the same fixed 15-minute connection lifetime. Under back pressure the containers fell into step, and every 15 minutes they all recycled connections together, a thundering herd that grew until the database ran out of connections. The fix was to add jitter (a small random offset) to the connection lifetimes. Diagnosis was slow partly because connection metrics sampled every 60 seconds missed events that lasted a few seconds.

**The lesson.** A setting that is harmless on one container becomes dangerous when hundreds share it, and an upgrade can remove a limit you never knew you relied on. Clerk asked the provider to roll back the upgrade, and the provider declined.

**What you can do Monday.** Look for fixed timers in your connection pools and scheduled jobs, and add jitter. Check how often your connection metrics are sampled.

## PostHog, November 2025: an engine limit nobody was watching

**What happened.** From November 11 to 15, 2025, ingestion on PostHog's US Cloud slowed down badly, with delays from 10 minutes to about two days, according to [its postmortem](https://posthog.com/handbook/company/post-mortems/2025-11-15-persons-db-migration.md). The postmortem says no data was lost.

**Root cause.** PostgreSQL stores large column values in a side table called TOAST, and each stored value needs an identifier (an OID) from a finite 32-bit space. PostHog's Persons table had accumulated so many large JSON values that free identifiers became sparse, and each write had to scan past long runs of used ones. Disk reads per write rose from about 10 KB to 15 MB, and query latency rose about 100 times. With scaling options exhausted, the team built a new partitioned table with a fresh TOAST space and migrated to it live.

**The lesson.** Every engine has hard limits, and performance can degrade well before you reach them. Finding the cause took about a day and a half, because nothing monitored TOAST growth or read amplification.

**What you can do Monday.** List the engine limits that apply to your biggest tables (identifier spaces, transaction ID wraparound, file and partition sizes) and put at least one metric on each.

## Railway, December 2025: one nullable column, one long query

**What happened.** Railway's backend API (dashboard, CLI, logins, deployments from GitHub) failed for several minutes while a schema change ran. [Railway's incident report](https://blog.railway.com/p/incident-report-december-8-2025) says running customer deployments stayed online.

**Root cause.** The migration added a nullable column to a heavily used table of about a billion rows. In PostgreSQL, a nullable column with no default needs no table rewrite, but `ALTER TABLE` still takes an `ACCESS EXCLUSIVE` lock "unless explicitly noted," per the [PostgreSQL documentation](https://www.postgresql.org/docs/current/sql-altertable.html). A long-running query held locks on the table, so the migration waited. Connection attempts piled up until PgBouncer, the connection pooler, exceeded the database's connection limit, and backend replicas failed their health checks. When the long query finished, the migration applied immediately and service recovered.

**The lesson.** The cost of a DDL statement is not just its own run time. A DDL waiting for its lock also blocks the queries that arrive behind it: as [this postgres.ai article](https://postgres.ai/blog/20210923-zero-downtime-postgres-schema-migrations-lock-timeout-and-retries) puts it, "it's blocking even read-only transactions." If you have debugged a blocking chain in Oracle with [HANGANALYZE](/blog/oracle-database-hang-hanganalyze/), this is the same shape.

**What you can do Monday.** Run migrations with a short `lock_timeout`, which aborts a statement that waits too long for a lock ([PostgreSQL docs](https://www.postgresql.org/docs/current/runtime-config-client.html)), and retry with backoff. Check for long-running transactions before you start.

## Snowflake, December 2025: a schema change across 10 regions

**What happened.** On December 16, 2025, Snowflake customers in 10 of its 23 regions could not run queries or load data for about 13 hours, [Network World reported](https://www.networkworld.com/article/4109595/snowflake-software-update-caused-13-hour-outage-across-10-regions-2.html). Queries failed with "SQL execution internal error" messages, and Snowpipe file ingestion was disrupted.

**Root cause.** Snowflake's incident report, as quoted by Network World, attributed the outage to a "backwards-incompatible database schema update" in its latest release. Earlier release packages still referenced the changed fields, which produced version-mismatch errors. Snowflake recommended failing over to unaffected regions for customers with replication enabled and said it would share a full root cause analysis within five working days.

**The lesson.** Regions protect you from a data center failure, not from a logical change that every region shares. An analyst quoted in the same article made the point that code can be rolled back quickly, but changed state is much harder to reverse.

**What you can do Monday.** Treat every schema change as a two-step release: first make the new schema work with old code, then ship the code that uses it, and remove old fields only after nothing reads them. Roll schema changes out one region or cell at a time.

## Patterns across all of them

| Pattern | Where it showed up | What to check |
|---|---|---|
| Untested backups | GitLab | A restore you actually ran, verified against a business fact |
| Silent failure alerts | GitLab, Clerk (coarse metrics) | Alerts reach people; metrics sampled finely enough to see short spikes |
| Failover surprises | GitHub | When automation promotes, to where, and what happens to unreplicated writes |
| Connection storms | Clerk, Railway | Pool limits versus database limits; jitter on timers; health checks that don't amplify a stall |
| Schema changes without compatibility | Snowflake, Railway | Old code works with new schema; `lock_timeout` and retries on DDL |
| Hidden engine limits | PostHog | One metric per hard limit on your largest tables |
| Changes you didn't make | Clerk | Who can upgrade or move your database, and whether you can roll back |

## The takeaway

Read these postmortems again and the shared thread is not bad engineers or bad databases. It is untested assumptions: that the backup works, that failover goes where you expect, that an upgrade changes nothing you rely on, that a small migration is small. Pick one assumption from the table this week and test it on purpose, before production tests it for you.
