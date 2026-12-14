---
title: 'Why I started PrabhuDB'
description: 'A home for practical writing on AI in database operations: what works in production, what to automate, and what still needs a human.'
pubDate: 2026-12-14
tags: ['ai-agents', 'autonomous-db', 'cloud']
---

Databases have always been run by people who read logs at 3 a.m. That is changing. Provisioning, patching, health checks and a growing share of incident triage can now be handled by software that watches telemetry, recognizes known failure patterns and acts on them.

The hard part is not getting an agent to do something. It is getting it to do the right thing, every time, on a production system that other people depend on.

## What you'll find here

This site is about that hard part. Expect posts on:

- **AI agents for database operations.** Automating the fixes you already know, escalating the failures you don't, and drawing a clear line between the two.
- **Autonomous databases.** Provisioning, sizing and lifecycle management without a human in the loop, and the guardrails that make that safe.
- **Health checks and anomaly detection.** Turning raw telemetry into baselines and alerts that mean something.
- **LLM-assisted SQL tuning.** Using models to suggest plans, indexes and rewrites, and how to verify their work before it ships.
- **DataOps.** Pipelines, compliance monitoring and the engineering discipline that keeps data trustworthy.
- **Cloud databases and migration.** Running databases on cloud infrastructure, and moving them there from on premises, with and without changing engines.

## Who it's for

DBAs, SREs and platform engineers who already know SQL and operations and want to know how AI fits into the work they do every day. The posts are vendor-neutral where they can be and specific where they need to be.

## A note on what you won't find

Nothing here describes any employer's internal systems, customers or data. Examples are generic or built from public, reproducible setups. Views are my own.

If that sounds useful, [subscribe](../../#nl-title) or add the [RSS feed](../../rss.xml) to your reader.
