---
title: 'Oracle to MongoDB with GoldenGate: Extract, a trail and the MongoDB handler'
description: 'A hands-on guide to replicating Oracle Database tables into MongoDB collections with Oracle GoldenGate and its MongoDB handler: the architecture, the properties, how rows become documents, a gap-free initial load, the data type traps, monitoring, and when another tool fits better.'
pubDate: 2026-12-20
tags: ['goldengate', 'mongodb', 'replication', 'oracle']
---

The [GoldenGate series](/series/oracle-goldengate/) moved changes from one Oracle database to another. This article keeps the same source and swaps the target: committed changes in Oracle tables arrive, a second or two later, as documents in MongoDB collections. Typical reasons are a new service that reads MongoDB while the system of record stays on Oracle, a read model for an API, or a gradual move of one domain off Oracle.

The capture side is exactly what the series built. What changes is the apply side: the Replicat no longer talks SQL to a database. It loads a Java handler that turns each trail record into a MongoDB write.

> **What was tested.** I wrote this from Oracle's and MongoDB's public documentation, linked throughout and listed at the end. I did not have an Oracle and MongoDB environment to run it against, so treat the commands and properties as a starting point for a test environment, not a verified runbook. Where I am interpreting rather than quoting the documentation, the text says so.

## The architecture

```text
Oracle Database ──redo──▶ Extract ──trail ea──▶ Distribution path
 (pdbeast)               (Oracle GoldenGate          │
                          deployment)                ▼
                                          Receiver Service
                                          (GoldenGate for DAA deployment)
                                                     │ trail ea
                                                     ▼
                                          Replicat + MongoDB handler ──▶ MongoDB
```

Two products are involved:

- **Oracle GoldenGate for Oracle** runs the Extract, as in [Part 3](/blog/goldengate-first-replication/). It reads redo and writes a trail.
- **Oracle GoldenGate for Distributed Applications and Analytics (GG for DAA)**, the product once called GoldenGate for Big Data, runs the Replicat. Oracle's documentation describes its Java delivery module as "loaded by the GoldenGate Replicat process", and the MongoDB handler is one of the targets it ships with.

Each product has its own deployment. The trail moves between them the way it did in Part 3: a distribution path on the Oracle deployment sends it to the Receiver Service on the GG for DAA deployment. Oracle's OCI quickstart for Autonomous Database to OCI Streaming uses this same pattern, with an Oracle deployment for the source and a Big Data deployment for the target, and the receiver path created automatically by the distribution path.

GG for DAA is a separate product and install, so check its licensing with Oracle before you plan around it.

## Versions and prerequisites

| Piece | What the documentation says |
|---|---|
| GG for DAA | Release 26ai is current. The handler pages linked here are from the 26ai documentation. |
| MongoDB server | The dependency table lists MongoDB 5.x for the handler. Decimal128 needs 3.4 or later, and `enableTransactions` needs 4.0 or later. |
| MongoDB Java driver | Not bundled. GG for DAA 21.8 and later uses the 4.x driver (the handler page lists 4.6.0). Fetch it with the dependency downloader script `mongodb.sh`. |
| MongoDB topology | A replica set. Sharded collections are listed as untested. |
| Oracle source | Prepared exactly as in [Part 2](/blog/goldengate-prepare-oracle-database/): archive logging, force logging, the GoldenGate user and supplemental logging. |

The dependency downloader lives in the GG for DAA install:

```bash
cd $OGG_HOME/opt/DependencyDownloader
./mongodb.sh <driver-version>
# libraries land in dependencies/mongodb_<driver-version>/
```

The version has to exist in Maven Central. Note the directory it prints, because `gg.classpath` will point at it.

## Step 1: the source table and its supplemental logging

The running example is one table:

```sql
CREATE TABLE shop.orders (
  order_id     NUMBER(12)    PRIMARY KEY,
  customer_id  NUMBER(10)    NOT NULL,
  status       VARCHAR2(20)  NOT NULL,
  amount       NUMBER(12,2),
  created_at   TIMESTAMP(6)  DEFAULT SYSTIMESTAMP,
  notes        VARCHAR2(4000)
);
```

For a MongoDB target, log **all columns**:

```text
DBLOGIN USERIDALIAS ggeast DOMAIN OracleGoldenGate
ADD TRANDATA shop.orders ALLCOLS
INFO TRANDATA shop.orders
```

Here is why. MongoDB does not let you change `_id`, so the handler turns a primary key update into a delete of the old document and an insert of the new one, and Oracle's handler page recommends a complete before image for that insert. The page names the `GETUPDATEBEFORES` and `NOCOMPRESSUPDATES` parameters, but for an Oracle source the reference for `COMPRESSUPDATES` says to use `LOGALLSUPCOLS` instead. `LOGALLSUPCOLS` is on by default for Oracle in 26ai and writes every supplementally logged column into the before image, so with `ALLCOLS` that image is the whole row. This mapping is my reading of the two pages; check it with a primary key update in your test (Step 7).

If you never update primary keys, the default key-only logging from Part 2 works for inserts, updates and deletes. `ALLCOLS` costs some redo, so decide per table.

## Step 2: Extract and the distribution path

This is Part 3 unchanged, run against the Oracle deployment:

```text
REGISTER EXTRACT exte DATABASE
ADD EXTRACT exte, INTEGRATED TRANLOG, BEGIN NOW
ADD EXTTRAIL ea, EXTRACT exte
```

```text
EXTRACT exte
USERIDALIAS ggeast DOMAIN OracleGoldenGate
EXTTRAIL ea
TABLE shop.orders;
```

```text
ADD DISTPATH dpm SOURCE trail://localhost:<east-distribution-port>/services/v2/sources?trail=ea
                 TARGET wss://daa-host:<daa-receiver-port>/services/v2/targets?trail=ea
START DISTPATH dpm
```

Don't start the Extract with real data until you have read Step 5. The order of operations for the initial load matters more here than it did with an Oracle target.

## Step 3: the Replicat and its properties

Oracle's page for adding a MongoDB Replicat offers classic and coordinated Replicats; the parallel Replicat that [Part 6](/blog/goldengate-choosing-replicat/) recommends for database targets is not among the choices. Start with classic. In the GG for DAA web UI: Administration Service, Add Replicat, choose the trail `ea`, and pick **MongoDB** as the target. The UI fills in a properties file with the handler's settings and marks what you must change with `TODO`.

The parameter file is short, because the target is described in properties, not in a `TARGETDB` login:

```text
REPLICAT rmgo
GROUPTRANSOPS 1000
SOURCECATALOG pdbeast
MAP shop.orders, TARGET "shop"."orders";
```

The properties file (`rmgo.properties`):

```properties
gg.handlerlist=mongodb
gg.handler.mongodb.type=mongodb
gg.handler.mongodb.clientURI=mongodb://ogg_apply@mongo1.example.com:27017,mongo2.example.com:27017,mongo3.example.com:27017/?replicaSet=rs0&authSource=admin&authMechanism=SCRAM-SHA-256&tls=true
gg.handler.mongodb.WriteConcern={"w": "majority", "wtimeout": "10000"}
gg.handler.mongodb.bulkWrite=true
gg.handler.mongodb.CheckMaxRowSizeLimit=true
gg.handler.mongodb.upsert=false
gg.handler.mongodb.enableDecimal128=true

gg.schema.normalize=lowercase
gg.classpath=/u01/ogg_daa/opt/DependencyDownloader/dependencies/mongodb_<driver-version>/*
jvm.bootoptions=-Xms512m -Xmx2048m -Djavax.net.ssl.trustStore=/u01/ogg_daa/certs/truststore.jks -Djavax.net.ssl.trustStorePassword=<from-your-secrets-store>
```

What each line is for:

| Property | Why it is set this way |
|---|---|
| `clientURI` | A replica set URI with SCRAM-SHA-256 and TLS, which Oracle's page lists as the recommended method. Keep the password out of the file: the page shows how to store the URI in the GoldenGate credential store instead, under 256 characters. X.509, LDAP and Kerberos are documented too. |
| `WriteConcern` | Only `w` and `wtimeout` are accepted. `majority` means a primary failover cannot roll the write back. If `wtimeout` expires, MongoDB returns an error but [does not undo the write](https://www.mongodb.com/docs/manual/reference/write-concern/), so a retry after that error must be safe to repeat. |
| `bulkWrite` | The default and Oracle's recommendation. Operations are cached until the commit and sent in one request; `GROUPTRANSOPS` sets the batch size. The handler ignores the usual `gg.handler.<name>.mode=op|tx` setting. |
| `CheckMaxRowSizeLimit` | Checks each document against MongoDB's [16 MiB limit](https://www.mongodb.com/docs/manual/core/document/#document-size-limit) before sending it. Over the limit, Replicat abends with a clear reason instead of a confusing server error. It costs a little throughput. |
| `upsert` | Off. With it on, an update for a missing document creates one, which hides initial load mistakes (see the data type section). |
| `enableDecimal128` | On by default. Source types that need exact decimals map to Decimal128 instead of 64-bit doubles. Leave it on for money. |
| `gg.schema.normalize` | Oracle column names arrive in upper case. This setting writes them as lower-case field names, which is what MongoDB developers expect. |
| `jvm.bootoptions` | The trust store for TLS. A missing trust store shows up as `PKIX path building failed`. |

The handler page spells the bulk write property both `bulkWrite` and `BulkWrite`; check the properties file the UI generates for your release and keep its spelling.

`enableTransactions=true` makes the handler write each source transaction as a MongoDB multi-document transaction (MongoDB 4.0 or later). Without it, a bulk write is not atomic across documents, and a reader can see half of a source transaction for a moment. Turn it on if readers would act on that partial state; expect lower throughput.

## How rows become documents

One table maps to one collection, one row to one document. After the insert `INSERT INTO shop.orders VALUES (1042, 77, 'NEW', 129.95, SYSTIMESTAMP, NULL)` you can expect a document shaped like this:

```javascript
{
  _id: "1042",
  order_id: 1042,
  customer_id: 77,
  status: "NEW",
  amount: Decimal128("129.95"),
  created_at: ISODate("2026-12-20T18:04:11.123Z"),
  notes: null
}
```

The shape is my expectation from the documentation, not captured output. The `_id` rule is documented, the type of each field is not, so check it (Step 7).

**Names.** MongoDB only has two-part names, database and collection. If you let the target default, the handler joins the source catalog and schema with an underscore, so `PDBEAST.SHOP.ORDERS` becomes database `pdbeast_shop`, collection `orders` (or the upper-case version). An explicit quoted target in the `MAP` statement, as above, avoids surprises. MongoDB names are case-sensitive, so `ORDERS` and `orders` are two collections.

**`_id`.** The handler builds `_id` from the primary key values joined by colons: `value1:value2:value3` for a three-column key. MongoDB requires `_id` to be [unique and immutable](https://www.mongodb.com/docs/manual/core/document/#the-_id-field). Consequences:

- Applications that look documents up by `_id` must use the handler's format. Query by `order_id`, with its own index, if you can.
- Every source row must be unique by its key. A table with no primary key and duplicate rows makes Replicat abend with a duplicate key error. Give such tables a key, or define one with `KEYCOLS` in the Extract.
- A composite key whose values can contain a colon could, in principle, produce the same `_id` for two different rows (`'a:b','c'` and `'a','b:c'`). That is my inference from the documented format, so check your key data if it allows colons.

**Operations.**

| Source operation | What happens in MongoDB |
|---|---|
| `INSERT` | A new document. |
| `UPDATE` | The matching document is updated. With `upsert=true`, a missing document is inserted. |
| `UPDATE` of the primary key | A delete of the old `_id` and an insert of the new one. |
| `DELETE` | The document with that `_id` is deleted. |
| `TRUNCATE` | Not supported by the handler. Extract's default, `IGNORETRUNCATES`, does not capture them anyway, so the collection keeps its documents. |
| DDL | Not propagated. A new column shows up as a new field in documents written after it; existing documents do not get it. A dropped column stays in old documents. |

Plan for truncates explicitly. If a batch job on Oracle truncates a staging table every night, either keep that table out of replication or agree with the application team on who clears the collection.

## Step 4: the data type traps

GG for DAA documents these BSON types for the handler: 32-bit and 64-bit integers, Double, Date, String, binary data, and Decimal128 when `enableDecimal128` is on. It does not publish a column-by-column Oracle mapping, and the [What's Supported](https://docs.oracle.com/en/database/goldengate/big-data/26/gadbd/overview-articles.html) section lists the limits that matter most:

| Oracle | Expect in MongoDB | Trap |
|---|---|---|
| `NUMBER(p,s)` with decimals | Decimal128 | With `enableDecimal128=false` it becomes a Double, and 0.1 + 0.2 stops being 0.3. |
| `NUMBER` integers | Integer or Decimal128 | Check which. MongoDB compares numbers across types, but application code with typed models usually expects one. |
| `DATE`, `TIMESTAMP` | Date | Millisecond precision only. `TIMESTAMP(6)` and `TIMESTAMP(9)` values are truncated to milliseconds. |
| `TIMESTAMP WITH TIME ZONE` | Not supported | Convert to UTC on the source side (a virtual column, or a column the application writes) and replicate that. |
| `VARCHAR2`, `CHAR` | String | `CHAR` padding comes along. |
| `CLOB`, `BLOB`, `RAW` | String or binary data | Any row whose document would exceed 16 MiB cannot be replicated at all. |

Time zones deserve a test of their own. Oracle `DATE` and `TIMESTAMP` have no zone, BSON Date is UTC, and GoldenGate processes default to GMT unless the Replicat sets `SETENV (TZ=...)`. Insert a row with a known local time and confirm the instant MongoDB stores is the one you meant.

One more limit from the same list is easy to miss: **missed updates and deletes are not detected; they are ignored.** With a database target, an update for a missing row abends Replicat with `ORA-01403` ([Part 8](/blog/goldengate-troubleshooting-replicat-errors/)), which at least tells you something is wrong. Here the update simply does nothing. That makes the initial load the place where correctness is won or lost.

## Step 5: an initial load without gaps or duplicates

[Part 4](/blog/goldengate-initial-load-instantiation/) used Data Pump. Data Pump cannot write to MongoDB, so use GoldenGate's own **initial load Extract**, which reads the tables and writes their rows to a trail as inserts. Oracle documents this as precise instantiation for Oracle sources and lists heterogeneous loads as a use case. The same MongoDB handler then applies those inserts.

1. **Start CDC capture first.** Register and start `exte` (Step 2) and its distribution path. Do not start `rmgo` yet.
2. **Pick the instantiation SCN.** Wait for transactions that were open before registration to finish, then take the SCN. Oracle's procedure checks open transactions with `gv$transaction` and uses this query when none are open:

   ```sql
   SELECT MIN(scn) AS instantiation_scn
     FROM (SELECT MIN(start_scn) AS scn FROM gv$transaction
           UNION ALL
           SELECT current_scn FROM gv$database);
   ```

   The instantiation SCN must be later than the Extract's registration SCN.
3. **Run the initial load Extract** on the Oracle deployment, reading the table as of that SCN:

   ```text
   ADD EXTRACT extinit SOURCEISTABLE
   ```

   ```text
   EXTRACT extinit
   USERIDALIAS ggeast DOMAIN OracleGoldenGate
   EXTFILE il MEGABYTES 2000 PURGE
   TABLE shop.orders, SQLPREDICATE "AS OF SCN 1624963";
   ```

   Send trail `il` to the GG for DAA deployment with a second distribution path.
4. **Apply it with a second Replicat** (`rmgoil`) that uses the same properties as `rmgo` and reads `il`. Let it finish, check the counts (Step 7), and stop it.
5. **Start the CDC Replicat at the SCN:**

   ```text
   START REPLICAT rmgo ATCSN 1624963
   ```

Oracle's procedure uses `ATCSN`, while Part 4's Data Pump method used `AFTERCSN` with `FLASHBACK_SCN`. The difference only matters if a transaction committed at exactly that SCN, and against MongoDB the symptom would be a duplicate key error on its insert. Test this boundary before you rely on it.

Oracle's own MongoDB-to-Autonomous migration recipe runs the CDC Replicat with `HANDLECOLLISIONS` until it catches up. With an Oracle source you can avoid that, for the reasons Part 4 gives: `HANDLECOLLISIONS` hides real errors as well as overlap.

If you change your mind about `upsert=true`, remember what it does with this source: an Oracle update carries the key and the changed columns, so an upsert against a missing document creates a document with only those fields. It looks like data and is wrong.

## Step 6: monitoring

The process commands from the series work against the GG for DAA deployment:

```text
INFO REPLICAT rmgo, DETAIL
STATS REPLICAT rmgo, TABLE pdbeast.shop.orders
LAG REPLICAT rmgo
VIEW REPORT rmgo
```

The report file and the handler's log are where handler errors show up: connection failures, authentication, document size and duplicate keys.

The heartbeat tables from [Part 7](/blog/goldengate-lag-heartbeat-monitoring/) need a target database table, so they do not carry over directly. A simple substitute is a probe row:

```sql
CREATE TABLE shop.gg_probe (id NUMBER PRIMARY KEY, ts TIMESTAMP);
INSERT INTO shop.gg_probe VALUES (1, SYSTIMESTAMP);
COMMIT;
-- a scheduler job runs this every minute:
UPDATE shop.gg_probe SET ts = SYSTIMESTAMP WHERE id = 1;
COMMIT;
```

Replicate it like any table, and measure end-to-end lag in MongoDB:

```javascript
db.gg_probe.aggregate([
  { $project: { lag_seconds: { $divide: [{ $subtract: ["$$NOW", "$ts"] }, 1000] } } }
])
```

Alert when it grows. Allow for the time zone handling from Step 4 when you read the number.

## Step 7: prove it works

Run these in a test environment before anything else, and keep the output.

```sql
-- Oracle
INSERT INTO shop.orders (order_id, customer_id, status, amount, notes)
  VALUES (1042, 77, 'NEW', 129.95, NULL);
COMMIT;
UPDATE shop.orders SET status = 'PAID' WHERE order_id = 1042;
COMMIT;
UPDATE shop.orders SET order_id = 1043 WHERE order_id = 1042;   -- primary key update
COMMIT;
DELETE FROM shop.orders WHERE order_id = 1043;
COMMIT;
```

After each commit, look at the collection:

```javascript
use shop
db.orders.find({ order_id: { $in: [1042, 1043] } })
db.orders.aggregate([
  { $limit: 1 },
  { $project: { id: { $type: "$_id" }, order_id: { $type: "$order_id" },
                amount: { $type: "$amount" }, created_at: { $type: "$created_at" } } }
])
```

The second query shows the BSON type of each field, which settles the mapping questions in Step 4 for your release. After the initial load, compare `SELECT COUNT(*) FROM shop.orders` with `db.orders.countDocuments()` at a quiet moment, and spot-check the newest rows field by field.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Replicat abends with a duplicate key error | A table without a unique key, a key collision in `_id`, or an initial load that overlaps CDC. |
| `ClassNotFoundException` at start | `gg.classpath` does not point at the driver, or the driver is too old for Decimal128. |
| `PKIX path building failed` | The JVM does not trust the MongoDB certificate. Fix the trust store in `jvm.bootoptions`. |
| Abend on document size | A row larger than 16 MiB, usually a LOB. Exclude the column or store it elsewhere. |
| `BulkWriteException` in the log | One operation in a batch failed. The handler's undo is best effort; if it fails, reconcile the collection by hand. |
| Updates "missing" in MongoDB, no error | The documents were never there. Recheck the initial load. |
| Fields in upper case | `gg.schema.normalize=lowercase` is missing. |

## When to choose this, and when not to

**Choose GoldenGate with the MongoDB handler** when you already run GoldenGate on the Oracle side, you want committed changes in MongoDB with low lag, and a flat copy is fine: one table to one collection, one row to one document.

**Look elsewhere when:**

- **You want nested documents**, for example orders with their lines embedded. The handler does not join tables. You can replicate flat collections and build the nested shape inside MongoDB with an aggregation that writes to another collection, or stream through Kafka and reshape there.
- **You want an open-source stack.** The [Debezium Oracle connector](https://debezium.io/documentation/reference/stable/connectors/oracle.html) captures changes into Kafka, and the [MongoDB Kafka sink connector's CDC handlers](https://www.mongodb.com/docs/kafka-connector/current/sink-connector/fundamentals/change-data-capture/) apply Debezium events to MongoDB. You run Kafka in exchange.
- **It is a one-time copy with remodeling.** [MongoDB Relational Migrator](https://www.mongodb.com/docs/relational-migrator/jobs/sync-jobs/) maps relational tables to embedded documents. Its documentation now says it offers snapshot jobs only, with no continuous sync.
- **The application only needs a MongoDB API over Oracle data.** Oracle Database's API for MongoDB lets MongoDB drivers talk to Oracle directly, with no second copy to keep in sync. The same handler can also write to that API when the target is Oracle JSON collections.

## Summary

- Extract runs on the Oracle deployment as in the series; GG for DAA runs the Replicat with the MongoDB handler, and a distribution path joins them.
- `_id` is the primary key values joined by colons, so every row needs a unique key, and key updates become a delete plus an insert.
- Truncate and DDL are not replicated, dates stop at milliseconds, zoned timestamps are not supported, and documents cap at 16 MiB.
- Missed updates and deletes are silently ignored, so get the initial load exactly right: initial load Extract `AS OF SCN`, then CDC from that SCN, without `HANDLECOLLISIONS`.
- Test a primary key update, the field types and the time zones before you trust it.

Sources: [MongoDB handler (GG for DAA 26)](https://docs.oracle.com/en/database/goldengate/big-data/26/gadbd/mongodb-handler.html) · [GG for DAA overview, What's Supported and Dependency Downloader](https://docs.oracle.com/en/database/goldengate/big-data/26/gadbd/overview-articles.html) · [Add Replicat (GG for DAA 26)](https://docs.oracle.com/en/database/goldengate/big-data/26/gadbd/add-replicat.html) · [Add a Replicat for MongoDB (OCI GoldenGate)](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/replicate/add-a-replicat-for-mongodb.html) · [Replicate from Autonomous AI Transaction Processing to OCI Streaming](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/quickstarts/replicate-data-from-atp-to-oci-streaming.html) · [Precise instantiation using initial load Extract](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/instantiate-add-initial-load-extract-using-admin-client.html) · [COMPRESSUPDATES](https://docs.oracle.com/en/database/goldengate/core/26/reference/compressupdates-nocompressupdates.html) · [UPDATERECORDFORMAT](https://docs.oracle.com/en/database/goldengate/core/26/reference/updaterecordformat.html) · [GETTRUNCATES](https://docs.oracle.com/en/database/goldengate/core/26/reference/gettruncates-ignoretruncates.html) · [MongoDB documents and `_id`](https://www.mongodb.com/docs/manual/core/document/) · [MongoDB write concern](https://www.mongodb.com/docs/manual/reference/write-concern/)
