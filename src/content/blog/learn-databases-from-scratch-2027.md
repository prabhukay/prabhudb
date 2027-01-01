---
title: 'How I''d learn databases from scratch in 2027'
description: 'A New Year roadmap in nine stages, from your first SELECT to vector search and AI agents. For each stage: what to learn, one small project, and how you know you are done. Free tools and official learning material only.'
pubDate: 2026-12-31
tags: ['postgres', 'python', 'sql-tuning']
draft: false
---

If I had to start over with databases this January, I would not begin with AI, the cloud or a list of fifty products. I would begin with one table on my own laptop and a question I wanted answered. Everything else in this field, from query tuning to replication to AI agents that write SQL, sits on a small set of ideas that have barely changed in decades. Learn those well and new tools become easy to judge. Skip them and every new tool looks like magic, which is the worst position to be in when it is wrong.

After more than twenty years working with databases, this is the order I would follow. It is written for students, career switchers and developers who use a database every day but treat it as a black box. Each stage has three parts: what to learn, one small project, and how you know you are done. Go at your own pace; the order matters more than the calendar.

## Before you start: pick your tools

You need two databases, both free:

- **PostgreSQL** as your main database. It is released under the [PostgreSQL License](https://www.postgresql.org/about/license), a liberal open source license, and its documentation is some of the best in the industry.
- **SQLite** for quick experiments. The SQLite site describes it as ["an in-process library that implements a self-contained, serverless, zero-configuration, transactional" SQL database engine](https://sqlite.org/about.html), and a whole database lives in one ordinary file. Its code is in the public domain.

For theory, bookmark the [CMU Database Group's course list](https://db.cs.cmu.edu/courses/). Its 15-445/645 Intro to Database Systems course covers [data models, storage, query languages, indexes, transactions, recovery and query processing](https://15445.courses.cs.cmu.edu/fall2024). It is demanding, and you will want it by stage 3.

## Stage 1: SQL fundamentals

**Learn:** `CREATE TABLE`, `INSERT`, `SELECT`, `WHERE`, `ORDER BY`, joins, `GROUP BY` with aggregates, `UPDATE` and `DELETE`. Then views, subqueries and window functions. Learn what `NULL` means, because it trips up everyone: in the [docs' words](https://www.postgresql.org/docs/19/functions-comparison.html), ordinary comparisons with a null "yield null (signifying 'unknown'), not true or false", so you test for it with `IS NULL`, never `= NULL`.

**Where:** the official [PostgreSQL tutorial](https://postgresql.org/docs/19/tutorial.html). It runs from installation through tables, joins, aggregates, foreign keys, transactions and window functions, and it assumes, in its own words, "no particular Unix or programming experience".

**Project:** model something you already track: books you have read, your running log, household expenses. Load a few hundred rows and write ten questions in plain English first ("which month did I spend the most on food?"), then answer each one in SQL.

**You are done when** you can write a three-table join with a `GROUP BY` without looking anything up, and you can predict how many rows a query returns before you run it.

## Stage 2: data modeling and normalization

**Learn:** primary keys, foreign keys, `NOT NULL`, `UNIQUE` and `CHECK` constraints, one-to-many and many-to-many relationships, and normalization. Microsoft's long-standing [description of normalization basics](https://learn.microsoft.com/en-us/previous-versions/troubleshoot/microsoft-365/microsoft-365-apps/access/database-normalization-description) gives the two goals plainly: remove redundant data, and make sure each fact lives in the table it depends on. It also notes that third normal form "is considered the highest level necessary for most applications."

The PostgreSQL docs on [constraints](https://www.postgresql.org/docs/19/ddl-constraints.html) show why this matters: a foreign key makes it impossible to insert an order for a product that does not exist, and a primary key automatically creates a unique index. The database enforces your rules even when the application forgets to.

**Project:** design a small library or shop schema on paper first, then build it. Try to break it: insert a duplicate, an orphan row, a negative price. Every insert that should fail must fail.

**You are done when** you can explain why a customer's address belongs in one table and not copied onto every order, and when your schema rejects bad data on its own.

## Stage 3: indexes and query plans

**Learn:** what an index is, what it costs and how to read a plan. The docs' [introduction to indexes](https://www.postgresql.org/docs/19/indexes-intro.html) puts it simply: without an index, the database "would have to scan the entire" table, "row by row"; with one, it "might only have to walk a few levels deep into a search tree." The same page warns that every index has to be kept in sync with the table, which adds overhead to every write.

Then learn `EXPLAIN` and `EXPLAIN ANALYZE`. [The docs](https://www.postgresql.org/docs/19/using-explain.html) explain that `EXPLAIN` shows the plan without running the query, while `EXPLAIN ANALYZE` "actually executes the query" and shows true row counts and timing. The thing to look for first is whether the estimated rows are close to the actual rows.

**Project:** generate a table with a million rows. Time a lookup by a non-indexed column, add an index, time it again, and read both plans. Then add five more indexes and time a bulk insert.

**You are done when** you can look at a plan and say why the database chose a sequential scan, and when "add an index" is no longer your answer to every slow query. My [PostgreSQL tuning series](/blog/postgres-tuning-101/) and the post on [when to index, and when not to](/blog/postgres-when-to-index/) go further.

## Stage 4: transactions, isolation and locking

**Learn:** what `BEGIN`, `COMMIT` and `ROLLBACK` guarantee, what ACID means, and what happens when two sessions touch the same row. In PostgreSQL, [Read Committed is the default isolation level](https://www.postgresql.org/docs/19/transaction-iso.html): each statement sees data committed before it began. Learn [row locks and `SELECT ... FOR UPDATE`](https://www.postgresql.org/docs/19/explicit-locking.html), and how deadlocks happen. The docs' advice on avoiding them is worth memorizing: make every part of the application take locks "in a consistent order."

**Project:** open two `psql` windows side by side and run this in both, one step at a time:

```sql
BEGIN;
UPDATE accounts SET balance = balance - 100 WHERE id = 1;
-- switch to the other window and try the same UPDATE
COMMIT;
```

Watch the second window wait. Then cause a deadlock on purpose by updating two rows in opposite orders, and read the error.

**You are done when** you can explain why the second session waited, what it saw after the first committed, and why one of the deadlocked sessions was rolled back. For the same ideas on another engine, read [how InnoDB works](/blog/mysql-innodb-how-it-works/) and its part on [locking and deadlocks](/blog/mysql-locking-deadlocks/).

## Stage 5: backup, recovery and replication

**Learn:** the PostgreSQL docs list [three fundamentally different approaches to backup](https://www.postgresql.org/docs/19/backup.html): SQL dump, file system level backup and continuous archiving. Start with `pg_dump`, which produces a consistent snapshot as of the moment it started and, [per the docs](https://www.postgresql.org/docs/19/backup-dump.html), does not block other operations while it runs (most forms of `ALTER TABLE` are the exception). Then learn replication. The docs state that [streaming replication is asynchronous by default](https://www.postgresql.org/docs/19/warm-standby.html), so if the primary crashes, transactions not yet sent to the standby can be lost.

**Project:** dump your stage 1 database, drop it, restore it into a new database, and prove that a specific row came back. Then write down how much data you would lose if the dump ran nightly and the disk died at 6 PM.

**You are done when** you trust a backup only after a restore. A backup that has never been restored is a hope, not a plan. [The backup job succeeded. Can you restore the last order?](/blog/backup-restore-drill/) is a short drill on exactly this.

## Stage 6: one NoSQL model, properly

**Learn:** one non-relational model in depth rather than five on the surface. A document database is a good choice. MongoDB's guide on [embedding versus references](https://mongodb.com/docs/manual/data-modeling/concepts/embedding-vs-references/) shows the core trade-off: embed data that the application reads and updates together, and reference data that grows without bounds or has many items on one side. The lesson carries over to every NoSQL system: you design around how the application reads and writes, not around the shape of the data alone.

**Project:** take your stage 2 schema and redesign it as documents for one specific screen of an app. Write down which query got easier and which got harder.

**You are done when** you can say, for a given workload, why you would or would not move it off a relational database. If key-value stores interest you more, [DynamoDB for relational people](/blog/dynamodb-data-modeling-keys/) walks through the same exercise.

## Stage 7: cloud managed databases

**Learn:** what a managed service does for you and what it does not. AWS's [overview of Amazon RDS](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Welcome.html) lays it out in a table: AWS handles backups, patching, hardware and high availability, while query tuning and application optimization stay with you. [Automated backups](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_WorkingWithAutomatedBackups.html) let you recover to any point in time within the retention period you choose.

**Project:** if you have access to a cloud account, create the smallest managed PostgreSQL instance you can, load your stage 1 data, restore it to a point in time, and then delete everything. Watch the bill.

**You are done when** you can explain which of the stages above the cloud provider did for you, and which ones are still your job. Most of them still are.

## Stage 8: Python and databases

**Learn:** how a program talks to a database: connections, cursors, parameters and transactions. Python's standard-library [`sqlite3` module](https://docs.python.org/3/library/sqlite3.html) has a tutorial and one rule worth tattooing somewhere: "Always use placeholders instead of string formatting to bind Python values to SQL statements, to avoid SQL injection attacks." For PostgreSQL, [Psycopg 3](https://psycopg.org/psycopg3/docs/basic/usage.html) uses `%s` placeholders, and a `with` block around the connection commits the transaction on a clean exit and rolls it back if an exception is raised.

**Project:** write a small command-line tool that imports a CSV into your stage 2 schema inside one transaction. Make it fail halfway on purpose and confirm that nothing was half-loaded.

**You are done when** you never build SQL by pasting strings together, and you know exactly where each transaction in your code begins and ends.

## Stage 9: AI and databases

**Learn:** three things, in this order.

1. **Vector search.** [pgvector](https://github.com/pgvector/pgvector) adds "open-source vector similarity search for Postgres," with exact search by default and approximate search through HNSW or IVFFlat indexes. It lets you find rows by meaning instead of exact words, and it lives inside the database you already know.
2. **Text-to-SQL.** A model turns a question into SQL. The hard parts are not the model: they are the schema it can see, the permissions it runs with and how often the answer is wrong. See [Text-to-SQL in production](/blog/text-to-sql-in-production/).
3. **Agents.** A model that can call tools, such as running a query, in a loop. Build one with guardrails it cannot talk its way past, as in [Build a read-only SQL agent in Python](/blog/python-sql-agent-tool-calling/).

**Project:** build a read-only agent over your stage 1 data. Ask it ten questions whose answers you already know from stage 1, and score it.

**You are done when** you catch the agent being wrong and can say why. This is where every earlier stage pays off. An AI tool will suggest an index, a rewrite or a setting with complete confidence. Stage 3 tells you whether the index helps, stage 4 whether the rewrite is safe under concurrency, stage 5 whether you can undo it. [How to evaluate an AI-generated SQL recommendation](/blog/evaluating-ai-sql-recommendations/) turns that judgment into a checklist.

## The takeaway

Databases look like a field that changes every year, but most of what changes is packaging. Tables, keys, indexes, transactions, logs and replicas have been the core for a long time, and AI tools now sit on top of them rather than replacing them. Learn the core in order, read the official docs before anyone's blog (this one included), break things on purpose, and in 2027 you will be the person who can tell when the confident answer is wrong.

Sources: [PostgreSQL License](https://www.postgresql.org/about/license) · [About SQLite](https://sqlite.org/about.html) · [CMU Database Group courses](https://db.cs.cmu.edu/courses/) · [CMU 15-445/645](https://15445.courses.cs.cmu.edu/fall2024) · [PostgreSQL tutorial](https://postgresql.org/docs/19/tutorial.html) · [Database normalization basics](https://learn.microsoft.com/en-us/previous-versions/troubleshoot/microsoft-365/microsoft-365-apps/access/database-normalization-description) · [Comparison operators](https://www.postgresql.org/docs/19/functions-comparison.html) · [PostgreSQL constraints](https://www.postgresql.org/docs/19/ddl-constraints.html) · [Introduction to indexes](https://www.postgresql.org/docs/19/indexes-intro.html) · [Using EXPLAIN](https://www.postgresql.org/docs/19/using-explain.html) · [Transaction isolation](https://www.postgresql.org/docs/19/transaction-iso.html) · [Explicit locking](https://www.postgresql.org/docs/19/explicit-locking.html) · [Backup and restore](https://www.postgresql.org/docs/19/backup.html) · [SQL dump](https://www.postgresql.org/docs/19/backup-dump.html) · [Log-shipping standby servers](https://www.postgresql.org/docs/19/warm-standby.html) · [MongoDB embedding vs references](https://mongodb.com/docs/manual/data-modeling/concepts/embedding-vs-references/) · [What is Amazon RDS?](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Welcome.html) · [RDS automated backups](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_WorkingWithAutomatedBackups.html) · [Python sqlite3](https://docs.python.org/3/library/sqlite3.html) · [Psycopg 3 basic usage](https://psycopg.org/psycopg3/docs/basic/usage.html) · [pgvector](https://github.com/pgvector/pgvector)
