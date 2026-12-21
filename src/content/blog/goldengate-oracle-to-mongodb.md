---
title: 'Oracle to MongoDB with GoldenGate: a complete setup, caveats and use cases'
description: 'A self-contained, hands-on guide to replicating Oracle Database tables into MongoDB collections with Oracle GoldenGate and its MongoDB handler: both installs, preparing Oracle and MongoDB, Extract, distribution path and Replicat, a gap-free initial load, how rows become documents, monitoring, every caveat in one place, and the use cases it fits best.'
pubDate: 2026-12-20
tags: ['goldengate', 'mongodb', 'replication', 'oracle']
---

The [GoldenGate series](/series/oracle-goldengate/) moved changes from one Oracle database to another. This guide keeps Oracle as the source and makes MongoDB the target: committed changes in Oracle tables arrive, a second or two later, as documents in MongoDB collections.

Everything you need to build it is on this page, from preparing the databases to proving that a row arrived. Where the series covers a topic in more depth there is a link, but you don't need it to follow along.

> **What was tested.** I wrote this from Oracle's and MongoDB's public documentation, linked throughout and listed at the end. I did not have an Oracle and MongoDB environment to run it against, so treat the commands and properties as a starting point for a test environment, not a verified runbook. Where I am interpreting rather than quoting the documentation, the text says so. These are independent notes, not official Oracle or MongoDB material.

## How it works

```text
Oracle Database ──redo──▶ Extract ──trail ea──▶ Distribution path
 (PDB pdbeast)           (GoldenGate for Oracle          │
                          deployment "east")             ▼
                                              Receiver Service
                                              (GoldenGate for DAA deployment "daa")
                                                         │ trail ea
                                                         ▼
                                              Replicat + MongoDB handler ──▶ MongoDB replica set
```

1. **Extract** reads the Oracle redo and writes each committed change to a **trail**, a set of files in GoldenGate's own format.
2. A **distribution path** sends the trail over the network to the target deployment's **Receiver Service**.
3. **Replicat** reads the trail and hands each record to the **MongoDB handler**, a Java module that turns it into a MongoDB insert, update or delete.

Two products are involved, each with its own deployment:

- **Oracle GoldenGate for Oracle** runs the Extract.
- **Oracle GoldenGate for Distributed Applications and Analytics (GG for DAA)**, once called GoldenGate for Big Data, runs the Replicat. Its documentation describes the Java delivery module as "loaded by the GoldenGate Replicat process", and the MongoDB handler ships with it.

Oracle's OCI quickstart for Autonomous Database to OCI Streaming uses the same layout: an Oracle deployment for the source, a Big Data deployment for the target, and a distribution path between them.

## Best use cases

This combination fits when the source of truth stays on Oracle and MongoDB needs a live, flat copy of some of its tables.

| Use case | Example | Why it fits |
|---|---|---|
| A new service on MongoDB reading Oracle data | A mobile API reads products and prices from MongoDB, while the ERP keeps writing them in Oracle. | Changes arrive in seconds, and the ERP does not change. |
| Offloading reads from Oracle | Order status lookups move from the Oracle OLTP database to MongoDB. | The read traffic leaves the database that takes the writes. |
| A gradual move of one domain off Oracle | The catalog moves to MongoDB first, while orders stay on Oracle for now. | The new store stays current until the application switches, and Oracle keeps running untouched. |
| Feeding search, personalization or AI features | Product descriptions and attributes flow into MongoDB, where Atlas Search or vector search indexes them. | The index follows the source within seconds, without nightly batch jobs. |
| An event history or audit store | Order status changes land in MongoDB for a customer-facing timeline. | Every committed change is captured from redo, including ones the application did not log. |

It is a weaker fit when you need documents shaped differently from the tables, two-way sync, or a one-time copy. The last section covers those.

## The lab in this guide

| Item | Name used here |
|---|---|
| Oracle database | Oracle AI Database 26ai, multitenant, source PDB `pdbeast`, schema `shop` |
| GoldenGate for Oracle | 26ai deployment `east` on host `east-host` |
| GG for DAA | 26ai deployment `daa` on host `daa-host` |
| MongoDB | Replica set `rs0` on `mongo1`, `mongo2` and `mongo3`, database `shop` |
| Trail | `ea` |
| Processes | Extract `exte`, distribution path `dpm`, Replicat `rmgo` |

Replace the names with your own. In a lab you can run both GoldenGate deployments on one host; the commands are the same.

## Step 1: install both products and create the deployments

Install GoldenGate for Oracle on a host that can reach the Oracle database, and GG for DAA on a host that can reach MongoDB. Each install gets a deployment, created with the configuration assistant:

```bash
cd $OGG_HOME/bin
./oggca.sh
```

The assistant creates a Service Manager (Oracle recommends one per host) and a deployment with its Administration, Distribution, Receiver and Performance Metrics ports. Keep **Enable Security** selected, which is the default, and keep the Deployment Home outside the Software Home. Note the Receiver Service port of `daa`, because the distribution path in Step 6 needs it.

GG for DAA is a separate product with its own installer and license, so check the licensing with Oracle before you plan around it.

## Step 2: prepare the Oracle database

These are the settings Extract needs. [Part 2](/blog/goldengate-prepare-oracle-database/) explains each one in detail.

**Archive logging, forced logging and minimal supplemental logging**, in `CDB$ROOT`:

```sql
SELECT log_mode, force_logging, supplemental_log_data_min FROM v$database;

-- only if log_mode is NOARCHIVELOG (needs a restart, so schedule it):
SHUTDOWN IMMEDIATE
STARTUP MOUNT
ALTER DATABASE ARCHIVELOG;
ALTER DATABASE OPEN;

ALTER DATABASE FORCE LOGGING;
ALTER DATABASE ADD SUPPLEMENTAL LOG DATA SUBSET DATABASE REPLICATION;
ALTER SYSTEM SWITCH LOGFILE;
ALTER SYSTEM SET enable_goldengate_replication = TRUE SCOPE = BOTH;
```

Keep archived logs on disk long enough for Extract to recover from its longest likely stop, and make sure your backup tool's deletion policy knows that GoldenGate still needs them.

**A capture user** in the source PDB. On 26ai, the `OGG_CAPTURE` role carries the privileges:

```sql
ALTER SESSION SET CONTAINER = pdbeast;
CREATE TABLESPACE gg_data DATAFILE SIZE 1G AUTOEXTEND ON;
CREATE USER ggadmin IDENTIFIED BY "<strong password>"
  DEFAULT TABLESPACE gg_data QUOTA UNLIMITED ON gg_data;
GRANT CONNECT, RESOURCE TO ggadmin;
GRANT OGG_CAPTURE TO ggadmin;
```

On 21c and earlier, follow the user and privilege page for your release instead, because the roles are new in 26ai.

**The source table.** The running example is one table with a primary key:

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

**A credential alias and table-level supplemental logging.** Open the Admin Client and connect to the `east` deployment:

```text
adminclient
CONNECT https://east-host:<admin-port> DEPLOYMENT east AS <oggadmin> PASSWORD <password>
ALTER CREDENTIALSTORE ADD USER ggadmin@pdbeast ALIAS ggeast DOMAIN OracleGoldenGate
DBLOGIN USERIDALIAS ggeast DOMAIN OracleGoldenGate
ADD TRANDATA shop.orders ALLCOLS
INFO TRANDATA shop.orders
```

The Admin Client prompts for the database password, so it never lands in a file.

`ALLCOLS` logs every column, and for a MongoDB target that matters. MongoDB does not let you change `_id`, so the handler turns a primary key update into a delete of the old document and an insert of the new one, and Oracle's handler page recommends a complete before image for that insert. The page names the `GETUPDATEBEFORES` and `NOCOMPRESSUPDATES` parameters, but for an Oracle source the reference for `COMPRESSUPDATES` points to `LOGALLSUPCOLS` instead. `LOGALLSUPCOLS` is on by default for Oracle in 26ai and writes every supplementally logged column into the before image, so with `ALLCOLS` that image is the whole row. This mapping is my reading of the two pages, and Step 9 tests it.

If no application ever updates primary keys, plain `ADD TRANDATA shop.orders` (key columns only) is enough and writes less redo.

## Step 3: prepare MongoDB

**A replica set.** The handler writes to a replica set; sharded collections are listed as untested. For a lab, start each `mongod` with `--replSet rs0`, then initiate once from `mongosh`:

```javascript
rs.initiate({
  _id: "rs0",
  members: [
    { _id: 0, host: "mongo1.example.com:27017" },
    { _id: 1, host: "mongo2.example.com:27017" },
    { _id: 2, host: "mongo3.example.com:27017" }
  ]
})
```

**A user for GoldenGate** that can write to the target database and nothing else:

```javascript
use admin
db.createUser({
  user: "ogg_apply",
  pwd: passwordPrompt(),
  roles: [ { role: "readWrite", db: "shop" } ]
})
```

**Indexes before data.** MongoDB creates a collection on its first insert, with only the `_id` index. Create the indexes your readers need before the initial load, so you don't build them later on a busy collection:

```javascript
use shop
db.createCollection("orders")
db.orders.createIndex({ order_id: 1 }, { unique: true })
db.orders.createIndex({ customer_id: 1, created_at: -1 })
```

**TLS.** Use TLS between GG for DAA and MongoDB, and put the CA certificate in a Java trust store on the `daa` host for Step 7.

## Step 4: give GG for DAA the MongoDB driver

The MongoDB Java driver is not bundled. GG for DAA ships a dependency downloader that fetches it from Maven Central:

```bash
cd $OGG_HOME/opt/DependencyDownloader
./mongodb.sh <driver-version>
# libraries land in dependencies/mongodb_<driver-version>/
```

The version has to exist in Maven Central. GG for DAA 21.8 and later uses the 4.x driver (the handler page lists 4.6.0), and the dependency table lists MongoDB 5.x as the supported server line. Note the directory the script prints, because `gg.classpath` will point at it.

## Step 5: add the Extract

On the `east` deployment, still logged in with `DBLOGIN`:

```text
REGISTER EXTRACT exte DATABASE
ADD EXTRACT exte, INTEGRATED TRANLOG, BEGIN NOW
ADD EXTTRAIL ea, EXTRACT exte
EDIT PARAMS exte
```

```text
EXTRACT exte
USERIDALIAS ggeast DOMAIN OracleGoldenGate
EXTTRAIL ea
TABLE shop.orders;
```

- `REGISTER` creates the logmining session in the database that feeds the Extract.
- `BEGIN NOW` captures from this moment. Anything committed earlier is the initial load's job (Step 8).
- Because the Extract connects to the PDB, `TABLE` takes two-part names. Add one `TABLE` line per table, or `TABLE shop.*;` for the whole schema.

Don't start it yet. Step 8 sets the order.

## Step 6: add the distribution path

The Distribution Service on `east` sends trail `ea` to the Receiver Service on `daa`:

```text
ADD DISTPATH dpm SOURCE trail://localhost:<east-distribution-port>/services/v2/sources?trail=ea
                 TARGET wss://daa-host:<daa-receiver-port>/services/v2/targets?trail=ea
```

- `wss://` encrypts the trail in transit.
- The path must also log in to the `daa` deployment. `ADD DISTPATH` takes an `AUTHENTICATION` clause for that (a credential alias, a certificate or OAuth). Set it up the way your security team expects, not with a shared admin password.
- If the `daa` network accepts no incoming connections, create a receiver path on `daa` that pulls the trail instead.

## Step 7: add the Replicat with the MongoDB handler

**The web UI is the easiest way.** On the `daa` deployment's Administration Service, choose Add Replicat, a classic Replicat, trail `ea`, and **MongoDB** as the target. The UI writes a properties file with the handler's settings and marks what you must change with `TODO`. Oracle's page for a MongoDB Replicat offers classic and coordinated Replicats; the parallel Replicat that [Part 6](/blog/goldengate-choosing-replicat/) recommends for database targets is not among the choices. Start with classic.

**From the Admin Client**, the same thing looks like this:

```text
CONNECT https://daa-host:<admin-port> DEPLOYMENT daa AS <oggadmin> PASSWORD <password>
ADD REPLICAT rmgo, EXTTRAIL ea
EDIT PARAMS rmgo
```

```text
REPLICAT rmgo
TARGETDB LIBFILE libggjava.so SET property=/u02/Deployment/etc/conf/ogg/rmgo.properties
GROUPTRANSOPS 1000
SOURCECATALOG pdbeast
MAP shop.orders, TARGET "shop"."orders";
```

- `TARGETDB LIBFILE libggjava.so` loads the Java delivery module and names its properties file. Oracle's Add Replicat page shows this line for a coordinated Replicat; use your own deployment's configuration directory in the path.
- `SOURCECATALOG pdbeast` names the source PDB once, so the `MAP` can use two-part names.
- The quoted target pins the MongoDB database and collection, in lower case.
- `GROUPTRANSOPS` sets how many operations go in one bulk write.

**The properties file**, `rmgo.properties`:

```properties
gg.handlerlist=mongodb
gg.handler.mongodb.type=mongodb
gg.handler.mongodb.clientURI=mongodb://ogg_apply:<password>@mongo1.example.com:27017,mongo2.example.com:27017,mongo3.example.com:27017/?replicaSet=rs0&authSource=admin&authMechanism=SCRAM-SHA-256&tls=true
gg.handler.mongodb.WriteConcern={"w": "majority", "wtimeout": "10000"}
gg.handler.mongodb.bulkWrite=true
gg.handler.mongodb.CheckMaxRowSizeLimit=true
gg.handler.mongodb.upsert=false
gg.handler.mongodb.enableDecimal128=true

gg.schema.normalize=lowercase
gg.classpath=/u01/ogg_daa/opt/DependencyDownloader/dependencies/mongodb_<driver-version>/*
jvm.bootoptions=-Xms512m -Xmx2048m -Djavax.net.ssl.trustStore=/u01/ogg_daa/certs/truststore.jks -Djavax.net.ssl.trustStorePassword=<trust-store-password>
```

| Property | Why it is set this way |
|---|---|
| `clientURI` | A replica set URI with SCRAM-SHA-256 and TLS, the method Oracle's page recommends. The password sits in this file, so restrict the file to the GoldenGate OS user. Oracle's page also shows storing a URI in the GoldenGate credential store (under 256 characters) for X.509, and documents LDAP and Kerberos. |
| `WriteConcern` | Only `w` and `wtimeout` are accepted. `majority` means a primary failover cannot roll the write back. If `wtimeout` expires, MongoDB returns an error but [does not undo the write](https://www.mongodb.com/docs/manual/reference/write-concern/), so a retry must be safe to repeat. |
| `bulkWrite` | The default and Oracle's recommendation. Operations are cached until the commit and sent in one request. |
| `CheckMaxRowSizeLimit` | Checks each document against MongoDB's [16 MiB limit](https://www.mongodb.com/docs/manual/core/document/#document-size-limit) before sending it, so an oversized row stops Replicat with a clear reason. It costs a little throughput. |
| `upsert` | Off, so initial load mistakes are not hidden (see the caveats). |
| `enableDecimal128` | On by default. Source types that need exact decimals become Decimal128 instead of doubles. Leave it on for money. |
| `gg.schema.normalize` | Writes the upper-case Oracle column names as lower-case field names. |
| `gg.classpath` | The driver directory from Step 4. |
| `jvm.bootoptions` | Memory for the handler's JVM and the TLS trust store. A missing trust store shows up as `PKIX path building failed`. |

Optionally, `gg.handler.mongodb.enableTransactions=true` writes each source transaction as a MongoDB multi-document transaction (MongoDB 4.0 or later). Without it, readers can briefly see part of a source transaction. Turn it on if they would act on that partial state, and expect lower throughput.

## Step 8: start it, in the right order

**If the tables are empty**, start everything:

```text
-- on east
START EXTRACT exte
START DISTPATH dpm
-- on daa
START REPLICAT rmgo
```

**If the tables already hold data**, MongoDB needs a copy of that data first, and the ongoing replication has to pick up exactly where the copy ends. Every change must be in the copy or in the trail, never in both and never in neither. [Part 4](/blog/goldengate-initial-load-instantiation/) explains why. Here it matters even more, because the MongoDB handler ignores updates for missing documents instead of failing.

Data Pump cannot write to MongoDB, so use GoldenGate's **initial load Extract**. It reads the tables as of one SCN and writes their rows to a trail as inserts. Oracle documents this as precise instantiation for Oracle sources and lists heterogeneous loads as a use case.

1. **Start capture first.** Run `START EXTRACT exte` and `START DISTPATH dpm`, and leave `rmgo` stopped.
2. **Pick the instantiation SCN.** Wait until transactions that were open before the Extract was registered have finished, then take the SCN. Oracle's procedure uses this query:

   ```sql
   SELECT MIN(scn) AS instantiation_scn
     FROM (SELECT MIN(start_scn) AS scn FROM gv$transaction
           UNION ALL
           SELECT current_scn FROM gv$database);
   ```

   The SCN must be later than the Extract's registration SCN.
3. **Run the initial load Extract** on `east`, reading the table as of that SCN:

   ```text
   ADD EXTRACT extinit SOURCEISTABLE
   EDIT PARAMS extinit
   ```

   ```text
   EXTRACT extinit
   USERIDALIAS ggeast DOMAIN OracleGoldenGate
   EXTFILE il MEGABYTES 2000 PURGE
   TABLE shop.orders, SQLPREDICATE "AS OF SCN 1624963";
   ```

   ```text
   START EXTRACT extinit
   ```

   Add a second distribution path that sends trail `il` to `daa`.
4. **Apply it with a second Replicat**, `rmgoil`, that reads `il` and uses a copy of `rmgo.properties`. Let it finish, compare counts (Step 9), and stop it.
5. **Start the ongoing Replicat at the SCN:**

   ```text
   START REPLICAT rmgo ATCSN 1624963
   ```

Oracle's procedure uses `ATCSN`, while Part 4's Data Pump method used `AFTERCSN`. The difference only matters for a transaction that committed at exactly that SCN. Against MongoDB, replaying its insert would stop Replicat with a duplicate key error, so test this boundary before you rely on it. Leave `HANDLECOLLISIONS` out, because it hides real errors along with the overlap.

## Step 9: prove it works

Run this on Oracle one statement at a time, and look at MongoDB after each commit:

```sql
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

```javascript
use shop
db.orders.find({ order_id: { $in: [1042, 1043] } })
db.orders.aggregate([
  { $limit: 1 },
  { $project: { id: { $type: "$_id" }, order_id: { $type: "$order_id" },
                amount: { $type: "$amount" }, created_at: { $type: "$created_at" } } }
])
```

The second query shows the BSON type of each field, which settles the type questions below for your release. Then ask GoldenGate what it did:

```text
STATS EXTRACT exte, TABLE shop.orders          -- on east
STATS REPLICAT rmgo, TABLE pdbeast.shop.orders  -- on daa
```

If Extract counted the operations and Replicat did not, look at the distribution path and the Replicat report. If neither counted them, look at the Extract report and the supplemental logging. After an initial load, compare `SELECT COUNT(*) FROM shop.orders` with `db.orders.countDocuments()` at a quiet moment, and spot-check the newest rows field by field.

## How rows become documents

One table becomes one collection, and one row becomes one document. After the insert in Step 9 you can expect something like this:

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

That shape is my expectation from the documentation, not captured output. The `_id` rule is documented, but the type of each field is not, which is why Step 9 checks it.

**`_id`.** The handler builds `_id` from the primary key values joined by colons, `value1:value2:value3` for a three-column key. MongoDB requires `_id` to be [unique and immutable](https://www.mongodb.com/docs/manual/core/document/#the-_id-field).

**Names.** MongoDB has only two-part names, database and collection. Without an explicit target, the handler joins the source catalog and schema with an underscore, so `PDBEAST.SHOP.ORDERS` would land in a database called `pdbeast_shop`. The quoted target in the `MAP` statement avoids that. MongoDB names are case-sensitive, so `ORDERS` and `orders` are two different collections.

**Operations.**

| Source operation | What happens in MongoDB |
|---|---|
| `INSERT` | A new document. |
| `UPDATE` | The matching document is updated. With `upsert=true`, a missing document is inserted. |
| `UPDATE` of the primary key | A delete of the old `_id` and an insert of the new one. |
| `DELETE` | The document with that `_id` is deleted. |
| `TRUNCATE` | Not supported. Extract's default, `IGNORETRUNCATES`, does not capture truncates anyway, so the collection keeps its documents. |
| DDL | Not propagated. A new column shows up as a new field in documents written after it; older documents do not get it. A dropped column stays in older documents. |

**Data types.** GG for DAA lists these BSON types for the handler: 32-bit and 64-bit integers, Double, Date, String, binary data, and Decimal128 when `enableDecimal128` is on. It does not publish a column-by-column Oracle mapping, so treat this table as what to expect, and then check it:

| Oracle | Expect in MongoDB | Watch for |
|---|---|---|
| `NUMBER(p,s)` with decimals | Decimal128 | With `enableDecimal128=false` it becomes a Double and loses exactness. |
| `NUMBER` integers | Integer or Decimal128 | Check which. MongoDB compares numbers across types, but application code with typed models usually expects one. |
| `DATE`, `TIMESTAMP` | Date | Millisecond precision only. |
| `TIMESTAMP WITH TIME ZONE` | Not supported | Convert to UTC on the source side and replicate that. |
| `VARCHAR2`, `CHAR` | String | `CHAR` padding comes along. |
| `CLOB`, `BLOB`, `RAW` | String or binary data | A row whose document passes 16 MiB cannot be replicated. |

## Monitoring

The usual commands work against the `daa` deployment:

```text
INFO REPLICAT rmgo, DETAIL
LAG REPLICAT rmgo
VIEW REPORT rmgo
```

Handler errors (connection, authentication, document size, duplicate keys) show up in the report file and the handler's log.

The heartbeat tables from [Part 7](/blog/goldengate-lag-heartbeat-monitoring/) need a target database table, so they don't carry over. A probe row measures end-to-end lag instead:

```sql
CREATE TABLE shop.gg_probe (id NUMBER PRIMARY KEY, ts TIMESTAMP);
INSERT INTO shop.gg_probe VALUES (1, SYSTIMESTAMP);
COMMIT;
-- a scheduler job runs this every minute:
UPDATE shop.gg_probe SET ts = SYSTIMESTAMP WHERE id = 1;
COMMIT;
```

Add `shop.gg_probe` to the Extract and to the Replicat `MAP`, then read the lag in MongoDB:

```javascript
db.gg_probe.aggregate([
  { $project: { lag_seconds: { $divide: [{ $subtract: ["$$NOW", "$ts"] }, 1000] } } }
])
```

Alert when it grows, and allow for the time zone caveat below when you read the number.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Replicat abends with a duplicate key error | A table without a unique key, two keys that build the same `_id`, or an initial load that overlaps the ongoing replication. |
| `ClassNotFoundException` at start | `gg.classpath` does not point at the driver, or the driver is too old for Decimal128. |
| `PKIX path building failed` | The JVM does not trust the MongoDB certificate. Fix the trust store in `jvm.bootoptions`. |
| Authentication failed | Wrong `authSource` or mechanism in the URI, or the user lacks `readWrite` on the target database. |
| Abend on document size | A row larger than 16 MiB, usually a LOB. Exclude the column or store it elsewhere. |
| `BulkWriteException` in the log | One operation in a batch failed. The handler's undo is best effort; if it fails, reconcile the collection by hand. |
| Updates missing in MongoDB, with no error | The documents were never there. Recheck the initial load. |
| Extract counts the change, Replicat does not | The distribution path is stopped or failing, or the `MAP` does not match the table name. |
| Field names in upper case | `gg.schema.normalize=lowercase` is missing. |

## Caveats

Everything that can surprise you, in one place. Most come from Oracle's What's Supported list and the handler page. The ones marked *(inferred)* are my reading.

**Correctness**

- **Missed updates and deletes are silently ignored.** An update for a document that is not there does nothing and raises no error. With an Oracle target you would get `ORA-01403` ([Part 8](/blog/goldengate-troubleshooting-replicat-errors/)); here you get nothing. The initial load must be exact.
- **Every row needs a unique key.** A table with no primary key and duplicate rows makes Replicat abend with a duplicate key error. Give such tables a key, or define one with `KEYCOLS`.
- **`_id` is the key values joined by colons.** Applications that look documents up by `_id` must use that format, so query by the original key column where you can. A composite key whose values can contain a colon could build the same `_id` for two rows, such as `'a:b','c'` and `'a','b:c'` *(inferred from the documented format)*.
- **`upsert=true` can create partial documents.** An Oracle update carries the key and the changed columns, so an upsert against a missing document creates one with only those fields *(inferred)*.
- **Bulk writes are not atomic across documents** unless `enableTransactions` is on, and the handler's undo after a failed batch is best effort.
- **The `ATCSN` boundary** in the initial load needs a test, as Step 8 explains.

**What is not replicated**

- **No `TRUNCATE` and no DDL.** Decide who clears a collection when Oracle truncates a table, and expect old documents to keep dropped columns and lack new ones.
- **No nested documents.** One row becomes one flat document. The handler does not join tables or embed child rows.
- **One direction only.** Changes made in MongoDB do not flow back to Oracle in this setup, so treat the collections as read-only copies.

**Data types and size**

- **Dates stop at milliseconds.** `TIMESTAMP(6)` and `TIMESTAMP(9)` values are truncated.
- **`TIMESTAMP WITH TIME ZONE` is not supported.**
- **Time zones need a test.** Oracle `DATE` and `TIMESTAMP` carry no zone, BSON Date is UTC, and GoldenGate processes default to GMT unless the Replicat sets `SETENV (TZ=...)`. Insert a known local time and check the instant MongoDB stores.
- **16 MiB per document.** Large LOBs can make a row impossible to replicate.
- **No column-by-column type mapping is published**, so check the types in Step 9.

**Platform and operations**

- **Two products, two deployments, two licenses.** GG for DAA is separate from GoldenGate for Oracle.
- **Sharded MongoDB collections are listed as untested.** Other clouds' MongoDB-compatible APIs are a separate question; check Oracle's certification matrix before assuming they behave the same.
- **No parallel Replicat** for this target, only classic or coordinated. A coordinated Replicat must not send changes for the same documents down different threads.
- **The documentation has small inconsistencies.** The bulk write property is spelled both `bulkWrite` and `BulkWrite`, and the driver versions differ between paragraphs. Keep the spelling the UI generates for your release.
- **No heartbeat tables.** Use a probe row to measure lag.

## When another tool fits better

- **You want nested documents**, for example orders with their lines embedded. Replicate flat collections and build the nested shape inside MongoDB with an aggregation that writes to another collection, or stream through Kafka and reshape there.
- **You want an open-source stack.** The [Debezium Oracle connector](https://debezium.io/documentation/reference/stable/connectors/oracle.html) captures changes into Kafka, and the [MongoDB Kafka sink connector's CDC handlers](https://www.mongodb.com/docs/kafka-connector/current/sink-connector/fundamentals/change-data-capture/) apply Debezium events to MongoDB. You run Kafka in exchange.
- **It is a one-time copy with remodeling.** [MongoDB Relational Migrator](https://www.mongodb.com/docs/relational-migrator/jobs/sync-jobs/) maps relational tables to embedded documents. Its documentation says it offers snapshot jobs only, with no continuous sync.
- **The application only needs a MongoDB API over Oracle data.** Oracle Database's API for MongoDB lets MongoDB drivers talk to Oracle directly, with no second copy to keep in sync.

## Summary

- Extract runs on a GoldenGate for Oracle deployment, GG for DAA runs the Replicat with the MongoDB handler, and a distribution path joins them.
- Prepare Oracle as for any GoldenGate source and log all columns if keys can change. Give MongoDB a replica set, a `readWrite` user and its indexes before the data arrives.
- `_id` is the primary key values joined by colons, and key updates become a delete plus an insert.
- Load existing data with an initial load Extract `AS OF SCN`, then start the ongoing Replicat at that SCN, without `HANDLECOLLISIONS`.
- Read the caveats before production: missed updates are ignored, truncate and DDL are not replicated, dates stop at milliseconds and documents at 16 MiB.

Sources: [MongoDB handler (GG for DAA 26)](https://docs.oracle.com/en/database/goldengate/big-data/26/gadbd/mongodb-handler.html) · [GG for DAA overview, What's Supported and Dependency Downloader](https://docs.oracle.com/en/database/goldengate/big-data/26/gadbd/overview-articles.html) · [Add Replicat (GG for DAA 26)](https://docs.oracle.com/en/database/goldengate/big-data/26/gadbd/add-replicat.html) · [Add a Replicat for MongoDB (OCI GoldenGate)](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/replicate/add-a-replicat-for-mongodb.html) · [Replicate from Autonomous AI Transaction Processing to OCI Streaming](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/quickstarts/replicate-data-from-atp-to-oci-streaming.html) · [Add a deployment with OGGCA](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/deploy-add-deployment.html) · [Precise instantiation using initial load Extract](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/instantiate-add-initial-load-extract-using-admin-client.html) · [COMPRESSUPDATES](https://docs.oracle.com/en/database/goldengate/core/26/reference/compressupdates-nocompressupdates.html) · [UPDATERECORDFORMAT](https://docs.oracle.com/en/database/goldengate/core/26/reference/updaterecordformat.html) · [GETTRUNCATES](https://docs.oracle.com/en/database/goldengate/core/26/reference/gettruncates-ignoretruncates.html) · [MongoDB documents and `_id`](https://www.mongodb.com/docs/manual/core/document/) · [MongoDB write concern](https://www.mongodb.com/docs/manual/reference/write-concern/)
