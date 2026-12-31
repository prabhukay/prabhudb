---
title: 'SQL mistakes that cost real money'
description: 'Nine everyday database habits that quietly raise a cloud bill: N+1 queries from ORMs, SELECT * on pay-per-scan warehouses, missing indexes, functions on indexed columns, OFFSET pagination, unbounded queries, unpooled connections, idle dev clusters and cross-region traffic. What each looks like, why it costs money, and the fix.'
pubDate: 2027-02-02
tags: ['sql-tuning', 'cloud']
draft: false
---

On your own hardware, a wasteful query costs you time. In the cloud, it costs you money, every time it runs, and the bill arrives a month later with no line item that says "this was the ORM loop in the checkout page."

Most expensive database bills do not come from one dramatic mistake. They come from small habits repeated millions of times: a query that reads ten times more than it needs, a connection opened for every request, a test cluster nobody turned off. Each one either burns compute you pay for by the hour, pushes you to a bigger instance, or is billed directly by the byte.

Here are nine of them, with what each looks like, why it costs money, and the fix. The examples use PostgreSQL syntax, but every mainstream database has the same problems.

## 1. The N+1 query

**What it looks like.** An ORM (object-relational mapper, the library that turns rows into objects) loads a list, then lazily loads a related record for each item. The [Rails guide](https://guides.rubyonrails.org/active_record_querying.html) has the textbook case:

```ruby
books = Book.limit(10)
books.each { |book| puts book.author.last_name }
```

That runs "1 (to find 10 books) + 10 (one per each book to load the author) = 11 queries." With 10 rows nobody notices. With 500 rows on a busy page, it is 501 round trips per page view.

**Why it costs money.** Each query has fixed overhead: a network round trip, parsing, planning, and a little CPU on the database. Multiply by every page view and you are paying for a bigger database instance to run tiny, identical queries.

**The fix.** Load related rows in one go. In Rails, `Book.includes(:author).limit(10)` runs two queries instead of 11, according to the same guide. Most ORMs have an equivalent eager-loading option. In plain SQL, it is a join or an `IN` list:

```sql
SELECT b.title, a.last_name
FROM   books b
JOIN   authors a ON a.author_id = b.author_id
ORDER  BY b.book_id
LIMIT  10;
```

Turn on query logging in development and count queries per request. A number that grows with the size of the page is an N+1.

## 2. SELECT * on a pay-per-scan warehouse

**What it looks like.** `SELECT * FROM events WHERE ... LIMIT 100` to "just have a look," or a dashboard query that pulls every column and uses three.

**Why it costs money.** Analytical warehouses store data by column, and several bill by the data read. BigQuery's [on-demand pricing](https://cloud.google.com/bigquery/pricing) charges for bytes processed, "according to the total data processed in the columns you select." `LIMIT` does not help: you are charged "even if you set an explicit LIMIT on the results." Amazon [Athena](https://aws.amazon.com/athena/pricing/) charges "for the number of bytes scanned per query", and so does [Redshift Spectrum](https://aws.amazon.com/redshift/pricing) for data it reads from S3.

On a wide table, `SELECT *` can read many times the bytes of a query that names only the columns it needs, and on these platforms the bill scales with the bytes.

**The fix.**

```sql
-- Pays for every column in the table
SELECT * FROM analytics.events WHERE event_date = '2027-01-04';

-- Pays for three columns
SELECT user_id, event_type, event_ts
FROM   analytics.events
WHERE  event_date = '2027-01-04';
```

Then add the guardrails the platforms provide. BigQuery's [cost best practices](https://docs.cloud.google.com/bigquery/docs/best-practices) recommend a dry run to estimate bytes before running, and a maximum-bytes-billed setting so that an oversized query "fails without incurring a charge." They also recommend table preview over exploratory queries, since preview is free. On Athena, store data in a columnar format such as Parquet, compressed and partitioned. In the pricing page's own worked example, doing that and reading one of four columns cuts the cost per query to a twelfth of the original.

For Redshift tables (as opposed to Spectrum), you pay for the cluster rather than per byte, but the same habit decides how long queries take; see [Redshift query tuning](/blog/redshift-query-tuning-explain/).

`SELECT *` costs in transactional databases too. It sends more bytes to the application, and in PostgreSQL an [index-only scan](https://www.postgresql.org/docs/current/indexes-index-only-scans.html) works only when "the query must reference only columns stored in the index." Ask for every column and that fast path is gone.

## 3. Missing indexes that buy you a bigger instance

**What it looks like.** A query filters a large table on a column with no index, so the database reads every row to find a handful. It is fast at launch, slower every month, and the usual response is "move to the next instance size."

**Why it costs money.** A full scan of a large table burns CPU and I/O on every call. Upsizing the instance hides the problem and doubles the hourly rate; the scan is still there, growing with the table.

**The fix.** Read the plan before you buy hardware.

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT order_id, total
FROM   orders
WHERE  customer_id = 42;
```

A sequential scan that reads the whole table to return a few rows is the signal. Add the index that matches the filter:

```sql
CREATE INDEX CONCURRENTLY orders_customer_id_idx ON orders (customer_id);
```

But not every column deserves one. Each index slows writes and takes space, so index for the queries that matter. The details are in [when to index in PostgreSQL](/blog/postgres-when-to-index/), [finding slow MySQL queries with EXPLAIN ANALYZE](/blog/mysql-explain-analyze-query-tuning/) and [choosing which Oracle columns deserve an index](/blog/oracle-indexing-strategy/).

## 4. Functions on indexed columns

**What it looks like.** There is an index on `email`, and the query still scans the table:

```sql
SELECT * FROM accounts WHERE lower(email) = 'pat@example.com';
SELECT * FROM orders   WHERE date(created_at) = '2027-01-04';
```

**Why it costs money.** A normal index stores the column's values, not `lower(email)` or `date(created_at)`. Wrap the column in a function and the database generally cannot use that index, so you are back to the full scan from mistake 3, with the extra confusion of an index that "should" work.

**The fix.** Either rewrite the condition so the column stands alone, or index the expression itself.

```sql
-- Rewrite a date function as a range on the raw column
SELECT order_id, total
FROM   orders
WHERE  created_at >= '2027-01-04'
AND    created_at <  '2027-01-05';

-- Or index the expression the query uses
CREATE INDEX accounts_lower_email_idx ON accounts (lower(email));
```

The PostgreSQL docs on [indexes on expressions](https://postgresql.org/docs/current/indexes-expressional.html) use this exact `lower()` case, and warn that such indexes "are relatively expensive to maintain" because the expression is computed on every insert. The range rewrite is usually the cheaper fix when it is possible.

## 5. OFFSET pagination

**What it looks like.** Page 1 is `LIMIT 50 OFFSET 0`. Page 2,000 is `LIMIT 50 OFFSET 99950`. Crawlers and "export everything" scripts love page 2,000.

**Why it costs money.** The database still produces every skipped row. The PostgreSQL [docs](https://www.postgresql.org/docs/18/queries-limit.html) put it plainly: "The rows skipped by an OFFSET clause still have to be computed inside the server; therefore a large OFFSET might be inefficient." Deep pages cost more with every page, and a script that walks all of them does work proportional to the square of the table size.

**The fix.** Keyset pagination (also called seek pagination): remember the last key you returned and ask for rows after it.

```sql
-- First page
SELECT order_id, created_at, total
FROM   orders
ORDER  BY created_at, order_id
LIMIT  50;

-- Next page: pass in the last (created_at, order_id) from the previous page
SELECT order_id, created_at, total
FROM   orders
WHERE  (created_at, order_id) > ('2027-01-04 10:15:00', 981234)
ORDER  BY created_at, order_id
LIMIT  50;
```

With an index on `(created_at, order_id)`, every page costs about the same. Note the tie-breaker column: the same docs stress using an `ORDER BY` that "constrains the result rows into a unique order."

## 6. Unbounded queries

**What it looks like.** A report with no date filter, a search box that sends an empty string, an admin endpoint that returns the whole table. Each works fine in development, where the table has 1,000 rows.

**Why it costs money.** On a provisioned database, one runaway query takes CPU and memory from everything else, and enough of them push you to a larger size. On a pay-per-scan warehouse, the cost is immediate and direct.

**The fix.** Put a limit on every query an application can issue, and a ceiling on the database as a backstop. In PostgreSQL, `statement_timeout` aborts "any statement that takes more than the specified amount of time." The [docs](https://www.postgresql.org/docs/current/runtime-config-client.html) advise against setting it in `postgresql.conf` because it would affect all sessions, so set it per role:

```sql
ALTER ROLE web_app   SET statement_timeout = '5s';
ALTER ROLE reporting SET statement_timeout = '5min';
```

On BigQuery, the maximum-bytes-billed setting from mistake 2 is the equivalent ceiling.

## 7. Chatty connections without a pool

**What it looks like.** Every request, function call or background job opens a fresh database connection, runs one query and closes it.

**Why it costs money.** Opening a connection is expensive. PostgreSQL uses a "[process per user](https://www.postgresql.org/docs/current/connect-estab.html)" model, so every connection is a server process with its own memory. Thousands of short-lived connections waste CPU on setup and teardown, and the memory they hold is a common reason to buy a larger instance than the queries need.

**The fix.** Use a connection pool, in the application, as a separate pooler, or as a managed service. AWS describes what [RDS Proxy](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-proxy.html) does this way: it "establishes a database connection pool and reuses connections in this pool," which "avoids the memory and CPU overhead of opening a new database connection each time." Size the pool to what the database can serve, not to the number of application workers.

## 8. Dev and test clusters left running

**What it looks like.** A staging database sized like production, running all weekend. A warehouse cluster created for one experiment in the spring.

**Why it costs money.** Provisioned databases bill by the hour whether or not anyone queries them.

**The fix.** Stop or pause what is not in use, on a schedule, and know what each option still charges.

| Service | Off switch | What you still pay for |
|---|---|---|
| Amazon RDS | [Stop the instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html) | Provisioned storage and backup storage. No instance hours. RDS starts it again automatically after seven consecutive days. |
| Redshift provisioned | [Pause the cluster](https://aws.amazon.com/redshift/pricing) | "only for backup storage" while paused |
| Redshift Serverless | Nothing to stop | Only the compute the warehouse consumes "when it is active" |

The RDS seven-day restart catches people out: a stopped dev database quietly comes back and starts billing again. Schedule the stop, not just the first one. And tag every non-production resource with an owner and an expiry date, so someone can be asked about it.

## 9. Cross-region and cross-zone traffic

**What it looks like.** The application runs in one region and reads from a database or replica in another. Or the app servers and the database sit in different availability zones in the same region, and nobody thought about it.

**Why it costs money.** Data moving between locations is billed. AWS's guide to [data transfer costs for managed databases](https://aws.amazon.com/blogs/architecture/exploring-data-transfer-costs-for-aws-managed-databases) lists replication to read replicas in other regions as a charge, and traffic between EC2 and RDS across availability zones in the same VPC as charged on both sides. Replication within a Multi-AZ deployment, and to read replicas in the same region, is not charged. A chatty application (see mistakes 1 and 2) multiplies whatever the per-gigabyte rate is.

**The fix.** Keep the application and the database it talks to in the same region, and where you can, the same zone. Use cross-region replicas for disaster recovery and for local reads in that region, not as a source the main application queries across the world. And send less data: naming columns and fixing N+1 loops cut the transfer bill along with the compute bill.

## The takeaway

None of these mistakes looks expensive in a code review. Each is a perfectly ordinary line of SQL or ORM code that becomes a cost only when it runs at scale, on a meter. The common fix is the same habit: before a query ships, ask what it reads, how often it runs, and where the data travels. Read the plan, count the queries per request, name the columns, and put a ceiling on everything. Your database will be faster, and your bill will finally reflect the work you actually needed done.
