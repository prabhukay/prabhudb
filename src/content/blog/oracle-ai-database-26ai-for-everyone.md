---
title: 'Oracle AI Database 26ai for people who don''t run Oracle'
description: 'A plain-language tour of Oracle AI Database 26ai for developers and architects who live in PostgreSQL, MySQL or MongoDB: what the release is, what AI Vector Search, Select AI and JSON Relational Duality actually do, short SQL for each, how to try it for free, and what the skeptics say.'
pubDate: 2026-12-31
tags: ['oracle', 'ai-agents', 'autonomous-db']
draft: false
---

If you work with PostgreSQL, MySQL or MongoDB, Oracle probably reaches you as a headline rather than a tool. Over the last year the headline has been "26ai": a database with "AI" in its name, a long list of features, and claims that it does everything in one engine. It is hard to tell from the outside what is new, what is renamed, and what any of it means for someone who does not run Oracle.

This post is a neutral tour for that reader: what 26ai is, the features worth understanding, a few lines of SQL for each, how to try it for free, and the criticism worth knowing. Everything comes from Oracle's public documentation and from press coverage linked inline.

## What 26ai is

Oracle announced Oracle AI Database 26ai on 14 October 2025. The [announcement post](https://blogs.oracle.com/database/oracle-announces-oracle-ai-database-26ai) says it "replaces Oracle Database 23ai", and Oracle's [26ai product page](https://www.oracle.com/database/ai-native-database-26ai/) calls it a long-term support release.

The detail that surprises people is how you get it. You do not migrate from 23ai to 26ai the way you would move between major PostgreSQL versions. According to Oracle, a 23ai database becomes 26ai by applying the October 2025 release update, with "no database upgrade or application recertification required." In practice, 26ai is best read as the new name and continuing line of the 23ai code base, with more features added on top. If you have read about 23ai features such as vector search or the `BOOLEAN` type, they are in 26ai too.

It reached the cloud first, including Oracle's database services inside Azure, Google Cloud and AWS. The on-premises Enterprise Edition for Linux x86-64 followed in January 2026, as version 23.26.1, according to an update on the same post. That version number is worth noticing: the "26" in the product name and the "23" in the version string refer to the same release.

## AI Vector Search: similarity search inside the database

The feature that gives the release its name is AI Vector Search. If you have used [pgvector](/blog/pgvector-runbook-agent-postgresql/) or [MongoDB Vector Search](/blog/mongodb-vector-search-runbook-agent/), the idea is the same.

A quick refresher:

- An **embedding** is a list of numbers that a machine learning model produces from a piece of text, an image or other content. Content with similar meaning gets similar numbers.
- A **vector** is the database's name for that list of numbers.
- **Similarity search** finds the stored vectors closest to a query vector, which in practice means finding the content closest in meaning to a question.

Oracle stores vectors in a column of type `VECTOR`. The [table documentation](https://docs.oracle.com/en/database/oracle/oracle-database/26/vecse/create-tables-using-vector-data-type.html) shows the declaration with an optional number of dimensions and an optional number format (`INT8`, `FLOAT32`, `FLOAT64` or `BINARY`):

```sql
CREATE TABLE support_articles (
  id        NUMBER PRIMARY KEY,
  title     VARCHAR2(200),
  body      CLOB,
  embedding VECTOR(384, FLOAT32)
);
```

The dimension count has to match the model that produces the embeddings. Oracle's [overview page](https://docs.oracle.com/en/database/oracle/oracle-database/26/vecse/overview-ai-vector-search.html) gives examples: 384 dimensions for the open-source all-MiniLM-L6-v2 model, 1,024 for Cohere's embed-english-v3.0, 3,072 for OpenAI's text-embedding-3-large.

You can create embeddings outside the database and insert them, as you would with any other vector store. Oracle also runs ONNX-format models inside the database, so a SQL function, `VECTOR_EMBEDDING`, can turn text into a vector without leaving SQL. The [reference page](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/vector_embedding.html) shows it with a model that has been imported first:

```sql
SELECT TO_VECTOR(VECTOR_EMBEDDING(model USING 'hello' AS data)) AS embedding;
```

(Yes, a `SELECT` with no `FROM`. 26ai allows it.)

### Searching

A similarity query is an ordinary `ORDER BY` on the `VECTOR_DISTANCE` function, with a row limit. This is the exact version, which the [documentation](https://docs.oracle.com/en/database/oracle/oracle-database/23/vecse/perform-exact-similarity-search.html) describes as comparing the query vector "against every other vector":

```sql
SELECT id, title
FROM   support_articles
ORDER  BY VECTOR_DISTANCE(embedding, :query_vector, COSINE)
FETCH  EXACT FIRST 5 ROWS ONLY;
```

Exact search gives perfect results and gets slower as the table grows, because every row is measured. For large tables you build a **vector index**, which groups similar vectors so a query can look at a small part of the data. Oracle offers two kinds, and the names will be familiar if you know pgvector:

- **HNSW**, a multi-layer graph of neighbors held in memory. Oracle's [vector index page](https://docs.oracle.com/en/database/oracle/oracle-database/26/nfcoa/vector-indexes.html) calls it "the fastest vector search index that Oracle offers", and notes that it lives in a vector memory pool inside the database's shared memory.
- **IVF**, which divides vectors into partitions and searches only the most promising ones.

The [HNSW syntax page](https://docs.oracle.com/en/database/oracle/oracle-database/23/vecse/hierarchical-navigable-small-world-index-syntax-and-parameters.html) gives this form:

```sql
CREATE VECTOR INDEX support_articles_hnsw
  ON support_articles (embedding)
  ORGANIZATION INMEMORY NEIGHBOR GRAPH
  DISTANCE COSINE
  WITH TARGET ACCURACY 95;
```

The IVF version replaces the organization clause with `ORGANIZATION NEIGHBOR PARTITIONS`, as shown on the [IVF page](https://docs.oracle.com/en/database/oracle/oracle-database/26/vecse/approximate-search-using-ivf.html). The query then asks for an approximate answer:

```sql
SELECT id, title
FROM   support_articles
WHERE  title NOT LIKE 'DRAFT%'
ORDER  BY VECTOR_DISTANCE(embedding, :query_vector, COSINE)
FETCH  APPROX FIRST 5 ROWS ONLY;
```

Two things differ from what you may be used to. First, **target accuracy** is a setting you state in SQL, either on the index or on the query, rather than tuning a search parameter and measuring the result. Second, the distance metric in the query has to match the one the index was built with. The [index guidelines](https://docs.oracle.com/en/database/oracle/oracle-database/26/vecse/guidelines-using-vector-indexes.html) are explicit that if they differ, the index is not used. pgvector has the same rule with operator classes, and it catches people on both systems.

The practical pitch for doing this inside a general-purpose database is the `WHERE` clause. The vector search sits in the same query as the relational filters, joins and security rules, so there is no second system to keep in sync. Oracle's announcement calls this "Unified Hybrid Vector Search", combining vectors with relational, text, JSON, graph and spatial conditions. PostgreSQL with pgvector makes the same argument for itself, so this is less a unique feature than a design choice: keep vectors next to the business data, rather than in a separate vector database.

## Select AI: asking in English, getting SQL

Select AI turns a natural-language question into SQL using a large language model (LLM) that you choose and configure. The [Select AI overview](https://docs.oracle.com/en/database/oracle/oracle-database/26/selai/select-ai-about.html) lists it on Oracle's Autonomous cloud services and on Oracle AI Database 26ai and Oracle Database 19c. You bring your own account with an AI provider.

Setting it up has two steps: a **profile** that names the provider and the tables the model may know about, and a session setting that turns the profile on. Adapted from Oracle's [examples page](https://docs.oracle.com/en-us/iaas/autonomous-database-serverless/doc/select-ai-examples.html):

```sql
BEGIN
  DBMS_CLOUD_AI.CREATE_PROFILE(
    profile_name => 'GENAI',
    attributes   => '{"provider": "oci",
                      "credential_name": "GENAI_CRED",
                      "object_list": [{"owner": "SH", "name": "customers"},
                                      {"owner": "SH", "name": "countries"}]}');
END;
/

EXEC DBMS_CLOUD_AI.SET_PROFILE('GENAI');

SELECT AI showsql how many customers in San Francisco are married;
```

The word after `SELECT AI` is the action. `runsql` (the default) generates and runs the query, `showsql` returns the SQL without running it, `explainsql` adds an explanation, and `narrate` answers in prose.

Two details matter if you are judging this as an outsider.

**What leaves the database.** For SQL generation, the overview says the prompt is augmented with schema definitions and comments, and that the database "does not provide table or view contents" to the model. The `narrate` action is different: it sends query results, which are your data, to the provider.

**How often it is right.** Oracle's own examples page runs the same question through different providers and gets different counts. The overview warns that models can produce "SQL queries that produce inaccurate results." That is not an Oracle-specific weakness; it is the nature of text-to-SQL. The production advice is the same everywhere: start with `showsql`, give the model a curated set of tables, and measure accuracy on known questions. I covered that design in [Text-to-SQL in production](/blog/text-to-sql-in-production/).

Per an Oracle [post on Select AI by release](https://blogs.oracle.com/machinelearning/select-ai-by-release-a-quick-guide-to-26ai-and-19c-capabilities), its retrieval-augmented generation (RAG) feature is 26ai-only, because it needs AI Vector Search.

## JSON Relational Duality: one copy of data, two shapes

This one is easiest to explain to MongoDB users. A **JSON-relational duality view** shows rows from normal tables as JSON documents, and lets you write documents back. The [overview](https://docs.oracle.com/en/database/oracle/oracle-database/26/jsnvu/overview-json-relational-duality-views.html) puts it this way: the data is "stored relationally", a document is "automatically assembled from the table data", and when you write one, "its parts are automatically disassembled and stored in the relevant tables."

The example from that page:

```sql
CREATE JSON RELATIONAL DUALITY VIEW dept_dv AS
  SELECT JSON {'_id'      : d.deptno,
               'deptName' : d.dname,
               'location' : JSON {'zipcode' : d.code,
                                   'country' : d.country}}
    FROM dept_tab d WITH UPDATE INSERT DELETE;
```

An application can read a department as a document, change a field, and save the document. A reporting query can join `dept_tab` like any table. Both are looking at the same rows.

The problem it addresses is real: teams often keep a document store for the application and a relational copy for reporting, and fight to keep them in step. Because a view like this needs a relational model under it, it fits data with a clear structure better than free-form documents.

## Agents and MCP

The newest part of the release is about AI agents, programs in which an LLM decides which tools to call to complete a task. The announcement lists Select AI Agent for defining and running agents in the database, a no-code "Private Agent Factory", and support for the Model Context Protocol (MCP), the open standard that lets an AI assistant call external tools. The [new features guide](https://docs.oracle.com/en/database/oracle/oracle-database/26/nfcoa/all-nfg.html) lists a `DBMS_CLOUD_AI_AGENT` package for building and running agents.

Separately, Oracle's SQLcl command-line tool can run as an MCP server. Its [documentation](https://docs.oracle.com/en/database/oracle/sql-developer-vscode/25.3/sqdnx/sqlcl-mcp-server.html) says it lets an AI client "execute SQL queries, invoke PL/SQL procedures, and run SQLcl-specific commands" over saved connections. Whatever database you run, connect an assistant like this with a least-privilege account, not your own.

## Everything else, briefly

The [new features guide](https://docs.oracle.com/en/database/oracle/oracle-database/26/nfcoa/all-nfg.html) is long. A few items that will feel familiar to PostgreSQL and MySQL users:

| Feature | What it means |
|---|---|
| `BOOLEAN` data type | A real true/false column type |
| `SELECT` without `FROM` | No more `FROM dual` for expressions |
| `GROUP BY` alias or position | Group by a column alias or by column number |
| `IF [NOT] EXISTS` | `CREATE`/`DROP` that does not fail if the object exists or is missing |
| Direct joins for `UPDATE`/`DELETE` | Join to another table in an update or delete |
| Operational property graphs | Graph queries over existing tables in SQL |

On cost, Oracle says advanced AI features such as AI Vector Search are "included at no additional charge." That statement is about the features; it does not make the database itself free.

## Trying it for free

There are three no-cost routes, per Oracle's [Free page](https://www.oracle.com/database/free/):

- **Oracle AI Database Free**, a local install or container image for Linux, Windows and Mac. It is limited to 2 CPUs, 2 GB of RAM and 12 GB of user data, which is plenty for learning.
- **Always Free Autonomous AI Database** on Oracle Cloud, which is where Select AI is easiest to try.
- **FreeSQL** (freesql.com), a browser sandbox for running SQL with nothing to install.

## The skeptics

When the on-premises release arrived, [The Register](https://www.theregister.com/2026/02/02/oracles_on_prem_ai_database/) reported a cool reception from two third-party support specialists, companies that offer support for Oracle software outside Oracle. Martin Biggs of Spinnaker said many users are happy with 19c because its support runs longer: the article gives Premier Support to the end of 2029 and Extended Support to the end of 2032, against a Premier Support end for 26ai slated for 2031. He also suggested some users could consider moving to another database, such as PostgreSQL. Mark Smith of Support Revolution warned about lock-in, saying "we expect the associated costs will increase once customers are locked into the model." The article also notes that it was unclear when 26ai would come to platforms other than Linux, such as Windows.

Those are opinions from firms with their own business interests, but the questions are fair ones for any architect. Does putting vectors, documents and agents inside one database simplify your system, or concentrate it with one vendor? And does the AI tooling solve a problem you have, or one you were sold?

## The takeaway

Take away the branding, and 26ai is a mature relational database that has absorbed three things other engines also offer: vector similarity search with HNSW and IVF indexes, a natural-language-to-SQL layer, and a way to treat relational rows as JSON documents. If you understand pgvector's distance operators, Oracle's `VECTOR_DISTANCE` will make sense in five minutes; if you have shipped text-to-SQL, you already know Select AI's failure modes.

What is distinctive is the bet on doing it all in one engine, with vector search in the same query as joins, filters and access control. If that bet fits your system, the free edition is a low-cost way to test it against your own data. If it does not, nothing in 26ai is a reason to change databases.
