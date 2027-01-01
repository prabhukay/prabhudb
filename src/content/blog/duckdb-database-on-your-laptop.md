---
title: 'DuckDB: the database on your laptop that''s changing small-data analytics'
description: 'What DuckDB is, why analysts and Python users reach for it, how to query CSV, Parquet and S3 files with plain SQL, how it works with pandas and Polars, and when a warehouse, SQLite or PostgreSQL is still the better choice.'
pubDate: 2026-12-31
tags: ['python', 'sql-tuning', 'sqlite']
draft: false
---

Someone hands you a folder of Parquet files and a CSV export and asks a simple question: which customers bought the most last quarter? The traditional answer is to load everything into a database or a warehouse first. That means a server, a schema, a load job and an afternoon. With DuckDB, the answer is one SQL statement run against the files where they sit, on your laptop, with nothing to install but a library.

That is why DuckDB has spread so quickly among analysts and data engineers. This post explains what it is, how to use it from SQL and Python, and where it stops being the right tool.

## What DuckDB is

DuckDB is an analytical database that runs inside your program. Its own [Why DuckDB](https://duckdb.org/why_duckdb) page describes three properties that matter:

- **In-process.** There is no server to install or connect to. DuckDB "does not run as a separate process but is completely embedded within a host process": your Python script, your notebook or the `duckdb` command-line tool.
- **Columnar and vectorized.** It stores and processes data column by column, using a "columnar-vectorized query execution engine." A query that sums one column out of fifty reads only that column, and the engine works on batches of values at a time instead of one row at a time.
- **Built for analytics.** It is designed for analytical workloads, also called OLAP (online analytical processing): scans, joins and aggregations over large parts of the data, rather than many small inserts and updates.

It has no external dependencies and is released under the MIT License. People often call it "SQLite for analytics." A [PostHog comparison of the two](https://posthog.com/blog/duckdb-vs-sqlite) says that is "mostly" true: SQLite is "row-oriented, keeping each row's fields together," while DuckDB is "columnar, keeping each column's values together." Both live in a single file and run in-process, but they are built for opposite jobs.

The project is busy. The `duckdb/duckdb` repository passed [40,000 GitHub stars](https://duckdb.org/2026/08/05/github-40k-stars.html) in August 2026, and the same post reports more than 50 million monthly downloads from PyPI, the Python package index. According to the [release calendar](https://duckdb.org/release_calendar.html), the current release is 2.0.1, a long-term support (LTS) release from November 20, 2026. The [2.0 announcement](https://duckdb.org/2026/10/21/announcing-duckdb-200) added an optional server mode, but DuckDB remains, in the team's words, "an in-process database since day one."

## Querying files directly with SQL

The most useful thing DuckDB does is treat a file as a table. You can name a CSV or Parquet file in the `FROM` clause, and DuckDB works out the format. Parquet is a columnar file format common in data lakes. CSV is the plain text format every tool exports.

```sql
-- Look at a CSV file; DuckDB detects the delimiter, header and column types
SELECT * FROM 'orders.csv' LIMIT 10;

-- Profile every column: min, max, approximate distinct count, nulls, quartiles
SUMMARIZE SELECT * FROM 'orders.csv';
```

The CSV reader uses a "sniffer" to detect the file's settings, per the [CSV documentation](https://duckdb.org/docs/2.0/data/csv/overview.html). When detection guesses wrong, you can set options yourself with `read_csv`. Each option you set overrides only that part of the detection:

```sql
SELECT *
FROM read_csv('orders.csv',
    delim = '|',
    header = true);
```

`SUMMARIZE`, described in the [docs](https://duckdb.org/docs/2.0/guides/meta/summarize.html), returns min, max, average, standard deviation, approximate quartiles, approximate distinct counts and the percentage of nulls for every column. It is the fastest way to get a feel for a file you have never seen.

Parquet works the same way, and a glob pattern reads a whole folder as one table ([Parquet documentation](https://duckdb.org/docs/2.0/data/parquet/overview.html)):

```sql
SELECT customer_id, sum(amount) AS total
FROM read_parquet('sales/2026/*.parquet')
GROUP BY customer_id
ORDER BY total DESC
LIMIT 10;
```

With Parquet, DuckDB reads only the columns the query needs and pushes filters into the scan, so it can skip chunks of a file that cannot match when the file carries the statistics to tell. You can also join a CSV to a folder of Parquet files in one statement, because both are just tables to the query.

To keep results, write them back out. Converting a large CSV to Parquet is a one-liner, and Snappy compression is the default:

```sql
COPY (SELECT * FROM read_csv('orders.csv'))
    TO 'orders.parquet'
    (FORMAT parquet);
```

Or load the file into a DuckDB table once and query it repeatedly:

```sql
CREATE TABLE orders AS
    SELECT * FROM read_csv('orders.csv');
```

DuckDB can also attach an existing SQLite file and query it with the same SQL, using `ATTACH 'app.db' (TYPE sqlite);` ([SQLite extension docs](https://duckdb.org/docs/2.0/core_extensions/sqlite.html)). That attachment supports writes too, so if an AI agent or a script should only read, set that up deliberately, as in [this tech bite on read-only SQLite connections](/blog/bite-sqlite-read-only/).

## Reading from S3

Files do not have to be local. The `httpfs` extension reads over HTTP(S) and from S3-compatible object storage, and it is "autoloaded on first use," according to the [httpfs documentation](https://duckdb.org/docs/2.0/core_extensions/httpfs/overview.html). For a private bucket, create a secret first. The `credential_chain` provider, which comes from the `aws` extension, "automatically fetches credentials using the AWS SDK," so it can use the profile or role you already have ([S3 API documentation](https://duckdb.org/docs/2.0/core_extensions/httpfs/s3api.html)):

```sql
CREATE OR REPLACE SECRET secret (
    TYPE s3,
    PROVIDER credential_chain
);

SELECT count(*)
FROM read_parquet('s3://your-bucket/*.parquet');

-- Writing back to S3 uses the same COPY statement
COPY (SELECT * FROM 'orders.csv') TO 's3://your-bucket/orders.parquet' (FORMAT parquet);
```

Remember that the data a query needs still crosses the network. DuckDB is fast at scanning, but a query over a large amount of remote data is limited by your bandwidth as much as by the engine.

## Using DuckDB from Python

In Python, DuckDB is one package (`pip install duckdb`) and, per the [Python client docs](https://duckdb.org/docs/2.0/clients/python/overview.html), needs Python 3.11 or newer. Its best trick is that a pandas DataFrame in scope can be queried by its variable name, as if it were a table ([SQL on pandas](https://duckdb.org/docs/2.0/guides/python/sql_on_pandas.html)):

```python
import duckdb
import pandas as pd

orders = pd.read_csv("orders.csv")

top = duckdb.sql("""
    SELECT customer_id, sum(amount) AS total
    FROM orders
    GROUP BY customer_id
    ORDER BY total DESC
    LIMIT 10
""").df()          # back to a pandas DataFrame
```

The same works with Polars DataFrames, and `.pl()` returns a Polars DataFrame instead. The [Polars guide](https://duckdb.org/docs/2.0/guides/python/polars.html) notes that the conversion needs the `pyarrow` library. Other result methods include `.fetchall()` for plain Python objects and `.to_arrow_table()` for Arrow.

`duckdb.sql()` uses an in-memory database that disappears when the script ends. To keep tables between runs, connect to a file:

```python
con = duckdb.connect("analytics.duckdb")
con.sql("CREATE TABLE orders AS SELECT * FROM read_csv('orders.csv')")
```

In practice, many analysts use DuckDB for the heavy steps (reading, joining, aggregating) and pandas or Polars for the last mile of plotting and modeling.

## When DuckDB beats a warehouse, and when it doesn't

If you have worked with a cloud warehouse such as [Amazon Redshift](/blog/redshift-architecture-for-dbas/), the columnar ideas will be familiar. DuckDB applies them on one machine, with no cluster to start or pay for. PostHog's comparison describes it as "extremely fast at medium-size data sets (e.g. 5M-50M rows)," and DuckDB can go further than memory allows: the docs say it has an "out-of-core query engine that can spill to disk for larger-than-memory processing" ([out-of-memory guide](https://duckdb.org/docs/2.0/guides/troubleshooting/oom_errors.html)).

DuckDB is a good fit for:

- Exploring and cleaning files before they go anywhere else.
- Notebook analysis on data that fits on one machine's disk.
- Converting and reshaping data (CSV to Parquet, joining sources) in pipelines.
- Tests and CI jobs that need real SQL without a database server.

It is the wrong tool when many users or services must write at once. The [concurrency documentation](https://duckdb.org/docs/2.0/connect/concurrency.html) is explicit: one process can read and write a database file, with many threads inside it, or several processes can open it read-only. If two threads edit the same row at once, "the second thread to attempt the edit will fail with a conflict error." For writes from multiple processes, the docs point to the new Quack remote protocol or to DuckLake with a PostgreSQL catalog. A shared warehouse also still wins on governance (permissions, auditing, one agreed copy of the numbers) and on data that outgrows a single machine.

It is also not a replacement for a transactional database behind an application. That job belongs to SQLite or PostgreSQL.

## DuckDB vs SQLite vs PostgreSQL

| | DuckDB | SQLite | PostgreSQL |
|---|---|---|---|
| Runs as | Library inside your process | Library inside your process | Separate server; [client/server model](https://www.postgresql.org/docs/current/tutorial-arch.html) |
| Built for | Analytics: scans, joins, aggregations | Transactional local storage for one application | Transactional workloads for many clients |
| Storage | Columnar | Row-oriented | Server-managed data files |
| Writers | One read-write process, many threads | "One writer at any instant in time" ([SQLite docs](https://www.sqlite.org/whentouse.html)) | Many concurrent connections, one server process each |
| Typical home | Notebooks, pipelines, local analysis | Mobile, desktop and embedded apps | Application back ends |

## The wider ecosystem

Two related projects are worth knowing by name. [DuckLake](https://ducklake.select/2026/04/13/ducklake-10/), which reached 1.0 in April 2026, is a lakehouse format that keeps table metadata in a SQL database (SQLite, PostgreSQL or DuckDB) and data on object storage. [MotherDuck](https://motherduck.com/blog/announcing-ducklake-1-0-on-motherduck) is a commercial service "powered by DuckDB" that runs it in the cloud with serverless compute. Neither is needed to get value from DuckDB on a laptop.

## The takeaway

For a large share of everyday analysis, the data fits on one machine and the expensive part is the setup, not the query. DuckDB removes the setup: no server, no load step, just SQL over the files you already have. Try it the next time you reach for a spreadsheet or spin up a cluster for a one-off question, and keep the warehouse for the shared, governed, many-writer work it is built for.
