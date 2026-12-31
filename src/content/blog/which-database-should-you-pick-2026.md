---
title: 'Which database should you pick? A plain guide for 2026'
description: 'A workload-first guide to choosing a database in 2026: PostgreSQL and MySQL for general relational work, Oracle and SQL Server in the enterprise, MongoDB for documents, DynamoDB for key-value at scale, CockroachDB for distributed SQL, Snowflake, Redshift, BigQuery and Databricks for analytics, SQLite and DuckDB for local work, and Redis as a cache. With a decision table and the questions to ask first.'
pubDate: 2027-01-26
tags: ['cloud', 'postgres', 'mysql', 'mongodb', 'dynamodb']
draft: false
---

Most database regrets don't come from picking a bad product. They come from picking a good product for the wrong job: a key-value store asked to run reports, a warehouse asked to serve a checkout page, a single-file database asked to take writes from a hundred servers. The product was fine. The fit wasn't.

This guide is organized by workload, not by brand: the questions that decide most choices, the main families and their leading products, and a table for your next design review. Every option here is the right answer for someone, so the trade-offs are stated plainly.

## Where the market stands

Two sources give a sense of what people use. The [Redgate Simple Talk review of 2026 data](https://www.red-gate.com/simple-talk/featured/what-are-the-top-database-platforms-in-2026-a-look-at-the-latest-data/) reports that DB-Engines' April 2026 ranking put Oracle, MySQL, SQL Server and PostgreSQL in the top four, an order it says "has been static for the past 12 months." It names MongoDB, Snowflake, Databricks, Redis, IBM Db2 and Apache Cassandra as the growing systems. Its own verdict: "don't expect to see major changes at the top for the time being."

Developers tell a similar story. In the [2026 Stack Overflow Developer Survey](https://survey.stackoverflow.co/2026/technology), PostgreSQL was the most used database at 57.9% of respondents, followed by SQLite (42.1%), MySQL (35.1%), Redis (28.3%) and Microsoft SQL Server (27.1%). MongoDB was at 19.0% and DynamoDB at 9.3%.

Popularity tells you that hiring, tooling and answers online will be easy to find. It doesn't tell you whether a database fits your workload. For that, ask questions.

## Questions to ask before choosing

**What shape is the data?** Tables with relationships between them (customers, orders, invoices) point to a relational database. Self-contained records that vary in structure (a product catalogue where every category has different attributes) may suit a document store. Huge volumes of simple lookups by key point to a key-value store. Large history you summarize and slice points to a warehouse.

**How much consistency do you need?** If two users must never buy the last seat, you need transactions that enforce it. Most relational databases and several NoSQL ones offer ACID transactions (atomic, consistent, isolated, durable: all of a change happens or none of it does). The question is how much work it takes to use them, and what they cost at your scale.

**What scale, really?** Be specific: rows today, rows in three years, reads and writes per second at peak, and whether users are in one region or many. A single well-run PostgreSQL or MySQL server goes a long way. Distributed systems solve real problems, but they also add new ones.

**Who will run it?** A self-managed database needs someone to tune, back up, restore and upgrade it. A managed service takes much of that away, at a price. Pick something your team can operate at 3 AM.

**How does it charge?** Per server, per hour of compute, per request, per byte scanned or per licence core. The cheapest option at small scale is not always the cheapest at large scale.

**How hard is it to leave?** Standard SQL on an open source engine is easy to move. A proprietary API, a cloud-only service or heavy use of vendor-specific features is not. Lock-in can be a fair price for less operational work. Just pay it knowingly.

## General relational: PostgreSQL and MySQL

For most new applications, start here. Both are open source and both handle transactions, joins and constraints.

**PostgreSQL** is the default many teams reach for, as the survey numbers above suggest, and it keeps improving: the [PostgreSQL 19 release](https://www.postgresql.org/about/news/3449/) in November 2026 added non-blocking table rebuilds, plan stabilization and read-your-writes on replicas. The trade-off is that it rewards understanding: vacuum, statistics and connection handling all matter at scale. The [PostgreSQL tuning series](/blog/postgres-tuning-101/) covers them.

**MySQL** with its default InnoDB engine is the other widely used open source choice. In the [MySQL 8.4 manual's words](https://dev.mysql.com/doc/refman/8.4/en/innodb-introduction.html), InnoDB "balances high reliability and high performance", with ACID transactions, row-level locking and foreign keys. It stores each table in primary key order, which makes key lookups fast and makes your primary key choice important. [How InnoDB works](/blog/mysql-innodb-how-it-works/) explains why.

Between the two, pick the one your team knows.

## Enterprise: Oracle and SQL Server

**Oracle Database** and **Microsoft SQL Server** are the commercial heavyweights, and both sit in the DB-Engines top four. They are usually chosen because an organization already runs them, already has the licences and the skills, or buys software that requires them.

The trade-off is cost and lock-in: licensing is a real line item, and applications built around vendor-specific features are hard to move. Both have free entry points for learning and small projects. [Oracle AI Database 26ai Free](https://www.oracle.com/database/free/) allows up to 2 CPUs, 2 GB of RAM and 12 GB of user data. [SQL Server 2025 Express](https://learn.microsoft.com/en-us/sql/sql-server/editions-and-components-of-sql-server-2025) is free, with a maximum relational database size of 50 GB.

If you inherit an Oracle system, [Oracle tuning 101](/blog/oracle-tuning-101/) is a good place to start.

## Documents: MongoDB

[MongoDB](https://www.mongodb.com/docs/v8.3/introduction/) stores each record as a document of field and value pairs, similar to a JSON object. Related data can live inside one document, and its docs say "embedded documents and arrays reduce need for expensive joins." Documents in one collection can have different structures. It supports multi-document ACID transactions, replication with automatic failover, and sharding to spread data across machines.

It fits well when your data is naturally document-shaped and is usually read as a whole: catalogues, content, user profiles, event payloads. It fits less well when the data is highly relational and you need many joins across collections. A flexible schema is a convenience, not a substitute for design.

## Key-value at scale: DynamoDB

[Amazon DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html) is, in AWS's words, "a serverless, fully managed, distributed NoSQL database with single-digit millisecond performance at any scale." It supports key-value and document models, ACID transactions and multi-Region global tables. You choose on-demand or provisioned capacity.

The catch is that you design the table around your access patterns, up front. Lookups by key are fast and predictable. Questions you didn't plan for are awkward or expensive. [DynamoDB for relational people](/blog/dynamodb-data-modeling-keys/) walks through that way of thinking. DynamoDB is a strong choice for high-volume applications on AWS with well-known query patterns, and a poor one for exploratory analysis. It is also an AWS-only service.

## Distributed SQL: CockroachDB

Distributed SQL databases aim to give you SQL and transactions across many nodes, so one machine's failure or one region's outage doesn't take you down. [CockroachDB](https://docs.cockroachlabs.com/docs/stable/developer-basics.md) replicates every record across nodes, supports the PostgreSQL wire protocol and "most PostgreSQL syntax and features", and uses SERIALIZABLE isolation by default.

The trade-off is physics. Keeping several replicas in agreement on every write adds network round trips, and under contention transactions may need retrying (CockroachDB retries automatically where it can). It earns its keep when you truly need horizontal write scaling, or survival of node or region failures. [How CockroachDB stores your data](/blog/cockroachdb-architecture-ranges-raft/) explains ranges, Raft and leaseholders. If one server with a replica is enough, it is simpler to run.

## Analytics and warehouses: Snowflake, Redshift, BigQuery, Databricks

Analytical workloads scan millions or billions of rows to answer questions like "revenue by region by month." These systems are built for that scan-and-aggregate work, not for the many small reads and writes of a live application. Don't run such queries against your production transactional database, and don't serve your checkout page from them.

- **[Snowflake](https://docs.snowflake.com/en/user-guide/intro-key-concepts)** separates storage and compute. Each virtual warehouse is "an independent compute cluster", so a heavy data load doesn't slow the analysts' dashboards.
- **Amazon Redshift** comes as provisioned clusters or as Serverless, which [bills compute in RPU-hours per second](https://docs.aws.amazon.com/redshift/latest/mgmt/serverless-billing-on-demand.html) only while queries run, with a 60-second minimum. It suits teams already on AWS. See [Redshift architecture for DBAs](/blog/redshift-architecture-for-dbas/).
- **Google BigQuery** offers two ways to pay for queries. Under [on-demand pricing](https://cloud.google.com/bigquery/pricing) you pay for the bytes each query processes ($6.25 per TiB, with the first 1 TiB each month free). Under capacity pricing you pay for compute slots over time instead. Either way, a careless query over a huge table shows up on the bill.
- **[Databricks](https://docs.databricks.com/aws/en/lakehouse/)** builds a "lakehouse" that "combines the benefits of data lakes and data warehouses", with data kept in standard formats in cloud object storage and Delta Lake adding ACID transactions. It suits teams that mix SQL analytics with data engineering and machine learning.

Choose by where your data already lives, which cloud you use, and which cost model your query patterns favour.

## Embedded and local: SQLite and DuckDB

Not every database needs a server.

**SQLite** runs inside your application and keeps the database in an ordinary file. [Its own docs](https://sqlite.org/whentouse.html) put it well: "SQLite does not compete with client/server databases. SQLite competes with fopen()." It suits devices and IoT, application file formats, tests and demos, and modest websites (the docs say a site with fewer than 100K hits a day "should work fine"). Its limit is write concurrency: it allows many readers but only one writer at a time. If many clients write to one database over a network, use a client/server database.

**[DuckDB](https://duckdb.org/why_duckdb)** is SQLite's analytical cousin: it runs inside your process with "no DBMS server software to install, update, and maintain", and uses a columnar, vectorized engine built for analytical queries. It can query Parquet files, which makes it handy for data science and for querying exports on a laptop before reaching for a warehouse.

## Cache: Redis

[Redis](https://redis.io/tutorials/what-is-redis/) keeps its data in memory as keys mapped to typed values (strings, hashes, lists, sets, sorted sets and more), so operations typically finish in under a millisecond. It is the usual answer for caching, sessions, rate limits, leaderboards and lightweight queues.

Treat it as a fast layer in front of your system of record, not as the system of record. Its [persistence options](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) range from none at all to snapshots and an append-only log, and with snapshots alone the docs say you "should be prepared to lose the latest minutes of data" after a crash. That's fine for a cache. It isn't fine for orders.

## The decision table

| Workload | Start with | Also consider | Watch out for |
|---|---|---|---|
| General app data with relationships | PostgreSQL | MySQL | Vacuum, indexing and connection limits as you grow |
| Existing enterprise estate, packaged apps | What you already run | Oracle, SQL Server | Licence cost, lock-in |
| Varied, self-contained records | MongoDB | PostgreSQL with JSON columns | Many cross-collection joins |
| Very high-volume lookups by key on AWS | DynamoDB | Redis in front of a relational database | Access patterns you didn't plan for |
| SQL across nodes or regions, survive failures | CockroachDB | A managed primary with replicas, if that's enough | Write latency, transaction retries |
| Analytics over large history | Snowflake, BigQuery, Redshift, Databricks | DuckDB for smaller data | Cost per query, data movement |
| On-device, in-app, tests | SQLite | DuckDB for analysis | Many concurrent writers |
| Cache, sessions, counters | Redis | Your database's own caching | Treating it as the source of truth |

Many real systems combine two or three of these: a relational system of record, Redis in front, a warehouse behind. That's normal, but every extra database is another thing to secure, back up and keep in sync, so each one should earn its place.

## The takeaway

Start from the workload, not the brand. If you don't know yet, a managed PostgreSQL or MySQL is a safe default that will carry most applications a long way. Move to a specialized system when you can name the problem it solves for you: a document shape, a key-value scale, a multi-region requirement, an analytical load or a latency budget. And answer the boring questions (who runs it, how it charges, how you would leave) before you commit, because those are the ones that hurt later.
