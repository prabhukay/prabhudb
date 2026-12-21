---
title: 'On-premises Oracle to the cloud with GoldenGate: a live move to Autonomous AI Database'
description: 'Part 1 of Database migrations with Oracle GoldenGate. Move a running on-premises Oracle database to Oracle Autonomous AI Database on OCI: where to run Extract and Replicat, the network, preparing both ends, a consistent Data Pump copy through Object Storage, the Replicat settings Autonomous needs, the cutover and the way back.'
pubDate: 2026-12-21
tags: ['goldengate', 'replication', 'cloud', 'oracle', 'autonomous-db']
---

This series is about moving a database with GoldenGate while the application keeps running. The [ten-part GoldenGate series](/series/oracle-goldengate/) explains the moving parts and has a general [zero-downtime migration runbook](/blog/goldengate-zero-downtime-migration/). Each part here takes one concrete move and covers what is different about it: the network, the target's rules, the data types and the traps.

The first move is the most common one: an Oracle database in your own data center goes to **Oracle Autonomous AI Database** on Oracle Cloud Infrastructure (OCI), with the **OCI GoldenGate** service doing the apply.

> **What was tested.** I wrote this from Oracle's public documentation for GoldenGate 26ai, OCI GoldenGate and Autonomous AI Database, linked throughout and listed at the end. I did not run it against a real on-premises database or an Autonomous instance, so treat the commands as a starting point for a rehearsal, not a verified runbook. Where I am interpreting rather than quoting the documentation, the text says so. These are independent notes, not official Oracle material.

## When this is the right tool

| Situation | Why GoldenGate fits |
|---|---|
| The database is too big to copy during an outage window | The copy happens while users work; the outage is only the switch. |
| The target is a different version or platform | Autonomous runs the current release on Exadata. A logical copy does not care about the source's version, operating system or byte order. |
| The business needs a way back | Reverse replication keeps the old database current after the switch. |
| You want to test the cloud copy with real data for weeks first | Replication keeps it current while you test reads against it. |

If an outage of a few hours is acceptable, a plain Data Pump export and import is simpler and needs no GoldenGate license. If the target is a database you manage yourself in OCI (Base Database Service or Exadata Database Service) at the same version, a physical method with Data Guard may also be an option. [When another tool fits better](#when-another-tool-fits-better) covers both.

## The shape of the move

There are two ways to place GoldenGate. Both end with a Replicat in OCI GoldenGate writing to Autonomous.

```text
Option A: everything in OCI GoldenGate
 on-prem Oracle ──redo (SQL*Net over VPN/FastConnect)──▶ Extract ─▶ trail ─▶ Replicat ──▶ Autonomous AI Database
                                                        (OCI GoldenGate deployment)

Option B: Extract on premises, Replicat in OCI
 on-prem Oracle ──▶ Extract ─▶ trail ─▶ distribution path ══ HTTPS 443 ══▶ Receiver ─▶ trail ─▶ Replicat ──▶ Autonomous
                   (on-prem GoldenGate 26ai)                                (OCI GoldenGate deployment)
```

**Option A** is simpler: one deployment, managed by Oracle, with no GoldenGate software in your data center. Integrated Extract runs remotely, because the logmining server lives inside the source database and Extract only connects to it. The catch is the network. OCI GoldenGate's connectivity page says Extract performance may suffer once latency to the source exceeds 80 ms, and Replicat once latency to the target exceeds 5 ms. Extract also pulls redo-sized volumes across the link.

**Option B** keeps Extract close to the source and sends trails, which OCI's page says are typically 30 to 40 percent of the redo volume and compress well. It needs a GoldenGate Microservices install on premises and an outbound HTTPS connection to OCI. Oracle's quickstart for sending data from an on-premises GoldenGate to OCI GoldenGate notes that it applies only to Microservices, because OCI GoldenGate accepts only SSL connections.

Pick A when the data center is in or near the OCI region and you have FastConnect or a site-to-site VPN. Pick B when the link is long or busy, or when the source network does not accept connections from outside. The rest of this guide uses **Option B**, because it has more moving parts. For Option A, skip the on-premises install and create the Extract in the OCI deployment.

## The lab in this guide

| Item | Name used here |
|---|---|
| Source | Oracle Database 19c on premises, PDB `pdbonp`, schema `sales` |
| On-premises GoldenGate | 26ai Microservices deployment `dc1` |
| OCI GoldenGate | Deployment `ocigg`, technology Oracle, in the same region as the target |
| Target | Autonomous AI Transaction Processing `salesadb`, private endpoint |
| Trails | `sa` on premises, `sa` again in OCI |
| Processes | Extract `exsa`, distribution path `dpoci`, Replicat `rpsa` |

## Step 1: assess before you build

Autonomous is a managed database, so some things that work on premises are not allowed there. Find them first.

- **Run the Cloud Premigration Advisor Tool (CPAT)** against the source, with Autonomous as the target type. It reports objects and features that will not move as they are. Oracle's Zero Downtime Migration (ZDM) runs it for you if you go that way.
- **Check data types.** GoldenGate's Autonomous page points to its list of non-supported Oracle data types and to Autonomous's own data type restrictions. Columns of those types need a plan before any replication starts.
- **Find tables without a primary key or unique index**, as in [GoldenGate series Part 2](/blog/goldengate-prepare-oracle-database/). Give them a key or a `KEYCOLS` clause.
- **List what is not table data**: database links, directories, external tables, scheduler jobs, grants. Write down how each one gets to the target.
- **Measure redo per hour at peak.** It sizes the network link, the trail storage and how long the target needs to catch up after the copy.

## Step 2: connect the networks

Everything in OCI GoldenGate sits behind a private endpoint in a subnet you choose. With Autonomous on a private endpoint too:

1. Put the GoldenGate deployment and the Autonomous private endpoint in the same VCN, or route between them.
2. Add security rules so the deployment's **ingress IPs**, listed on each connection's details page, can reach Autonomous on port **1522**.
3. For Option B, give the deployment a public endpoint (OCI creates a load balancer on port 443) or route your data center to its private IP over FastConnect or a VPN. Allow outbound HTTPS from the on-premises GoldenGate host to it.
4. For Option A, route from the deployment's subnet to the on-premises listener over FastConnect or a VPN, and allow the ingress IPs through your firewall on the listener port.

Make sure the hostnames resolve from where they are used. OCI's connectivity page leaves DNS for a shared endpoint to you.

## Step 3: prepare the source

The source needs the usual GoldenGate settings. [GoldenGate series Part 2](/blog/goldengate-prepare-oracle-database/) explains each one; in short, in `CDB$ROOT`:

```sql
ALTER DATABASE FORCE LOGGING;
ALTER DATABASE ADD SUPPLEMENTAL LOG DATA;
ALTER SYSTEM SET enable_goldengate_replication = TRUE SCOPE = BOTH;
```

Then, in the PDB, a capture user. On a 19c source the 26ai roles do not exist, so follow the user and privilege page for your database release (typically `DBMS_GOLDENGATE_AUTH.GRANT_ADMIN_PRIVILEGE` for capture). Archive logging must be on, and archived logs must stay on disk long enough for Extract to recover from its longest likely stop.

On the `dc1` deployment, create the credential alias and add schema-level supplemental logging:

```text
CONNECT https://dc1-host:<admin-port> DEPLOYMENT dc1 AS <oggadmin> PASSWORD <password>
ALTER CREDENTIALSTORE ADD USER ggadmin@pdbonp ALIAS ggonp DOMAIN OracleGoldenGate
DBLOGIN USERIDALIAS ggonp DOMAIN OracleGoldenGate
ADD SCHEMATRANDATA sales
INFO SCHEMATRANDATA sales
```

## Step 4: prepare Autonomous

**Unlock `ggadmin`.** Autonomous ships with a locked `ggadmin` user that already has the privileges Replicat needs and holds GoldenGate's checkpoint and heartbeat objects. Connected as `ADMIN`:

```sql
ALTER USER ggadmin IDENTIFIED BY "<strong password>" ACCOUNT UNLOCK;
```

**Create the application schema owner** and its grants, the same way you would for any Autonomous user. The Data Pump import in Step 7 creates the tables.

**Connect OCI GoldenGate to it.** In OCI GoldenGate, create an **Autonomous AI Database** connection and assign it to the `ocigg` deployment. Choose the database from the list, enter `ggadmin` and its password, and pick the **`_low`** service; GoldenGate's own Autonomous page recommends `_low` for replication. Once assigned, the connection shows up in the deployment console's DB Connections page, where you log in to it and refer to it from the Replicat. This guide calls it `salesadb`.

If you run your own GoldenGate instead of the OCI service, the documentation describes the manual way: download the wallet, unzip it into a directory on the GoldenGate host, point `sqlnet.ora` at it with `WALLET_LOCATION`, and add a credential for `ggadmin@<dbname>_low`.

## Step 5: the Extract on premises

On `dc1`:

```text
REGISTER EXTRACT exsa DATABASE
ADD EXTRACT exsa, INTEGRATED TRANLOG, BEGIN NOW
ADD EXTTRAIL sa, EXTRACT exsa
EDIT PARAMS exsa
```

```text
EXTRACT exsa
USERIDALIAS ggonp DOMAIN OracleGoldenGate
EXTTRAIL sa
TABLE pdbonp.sales.*;
```

Start it now, before the copy. Extract has to be capturing before the export begins, or the changes in between are lost. That is the first rule of [GoldenGate series Part 4](/blog/goldengate-initial-load-instantiation/).

```text
START EXTRACT exsa
```

## Step 6: the distribution path to OCI

Oracle's quickstart for this model has three parts:

1. **Trust OCI's certificate.** Download the root certificate that signs the OCI GoldenGate console's certificate (the quickstart shows DigiCert Global Root G2) and add it under Certificate Management in the on-premises Service Manager.
2. **Create a user in OCI GoldenGate** for the path, with the **Operator** role, in the deployment console's User Administration page.
3. **Store that user on premises** as a path connection (Administration Service, Path Connections), under an alias such as `ocipath`.

Then add the distribution path on `dc1`: source Extract `exsa`, trail `sa`; target host `<domain>.deployment.goldengate.<region>.oci.oraclecloud.com`, port **443**, trail `sa`, alias `ocipath`. Create and run it. The trail starts arriving in `ocigg`.

## Step 7: the initial copy through Object Storage

The target needs the existing data as of one SCN, and the Replicat has to start exactly after it. [GoldenGate series Part 4](/blog/goldengate-initial-load-instantiation/) explains both documented methods. With Autonomous, the classic one with a single SCN is the easiest to reason about.

1. **Wait for old transactions.** Transactions that were open when `exsa` was registered must finish first. Then take the SCN:

   ```sql
   SELECT current_scn FROM v$database;   -- say 48210557
   ```

2. **Export as of that SCN** on premises:

   ```bash
   expdp system@pdbonp SCHEMAS=sales FLASHBACK_SCN=48210557 DIRECTORY=dp_dir \
         DUMPFILE=sales_%U.dmp FILESIZE=5G PARALLEL=4 LOGFILE=sales_exp.log
   ```

   `FLASHBACK_SCN` needs enough undo to cover the export's run time. An `ORA-01555` halfway means starting again, so size undo retention first.

3. **Upload the dump files** to an OCI Object Storage bucket in the target region, with the OCI CLI or the console.

4. **Import into Autonomous** straight from the bucket. Create a credential once with `DBMS_CLOUD.CREATE_CREDENTIAL` (an OCI user and auth token, or a resource principal), then run `impdp` from any client that can reach the database:

   ```bash
   impdp admin@salesadb_high DIRECTORY=data_pump_dir CREDENTIAL=obj_cred \
         DUMPFILE=https://objectstorage.<region>.oraclecloud.com/n/<namespace>/b/<bucket>/o/sales_%U.dmp \
         PARALLEL=4 LOGFILE=sales_imp.log
   ```

   Autonomous's import page lists further recommended parameters and the objects it skips; follow it for your release.

5. **Before the Replicat starts**, disable triggers and scheduler jobs on the target that would act on replicated rows, and keep foreign keys that cascade from doing their work twice. GoldenGate series Part 4 has the list.

## Step 8: the Replicat in OCI GoldenGate

In the `ocigg` console, add a checkpoint table on the Autonomous connection (`ggadmin.ckpt`), then add the Replicat:

```text
ADD REPLICAT rpsa, PARALLEL, EXTTRAIL sa, CHECKPOINTTABLE ggadmin.ckpt
EDIT PARAMS rpsa
```

```text
REPLICAT rpsa
USERIDALIAS salesadb DOMAIN OracleGoldenGate
SOURCECATALOG pdbonp
MAP sales.*, TARGET sales.*;
```

```text
START REPLICAT rpsa, AFTERCSN 48210557
```

- **Which Replicat.** GoldenGate's Autonomous pages allow classic, coordinated and parallel Replicat, and say integrated Replicat is not supported. One page also lists parallel Replicat in integrated mode as supported, which reads as a contradiction, so I use parallel in its default non-integrated mode. [GoldenGate series Part 6](/blog/goldengate-choosing-replicat/) explains the choice.
- **`AFTERCSN`** skips everything the export already holds and applies everything after it.
- **Idle disconnects.** Autonomous disconnects a Replicat that has been idle for more than 60 minutes. The documentation recommends an `AUTORESTART` profile so the Replicat comes back on its own. Set one on every Replicat that writes to Autonomous.

## Step 9: run in parallel, then validate

Leave replication running for days, through a full business cycle, before the switch. While it runs:

- **Measure real lag** with heartbeat tables, as in [GoldenGate series Part 7](/blog/goldengate-lag-heartbeat-monitoring/). `ADD HEARTBEATTABLE` on both ends shows the end-to-end delay including the network.
- **Compare content**, not just counts. Hash the quiet tables, or use GoldenGate Veridata, which OCI GoldenGate offers as a data verification deployment.
- **Read the Replicat report.** Every apply error before the switch is a data difference after it. [GoldenGate series Part 8](/blog/goldengate-troubleshooting-replicat-errors/) covers the usual ones.
- **Point read-only tests and reports** at Autonomous. Nothing may write to it yet.

## Step 10: switch, and keep the way back

The cutover follows the runbook in [GoldenGate series Part 5](/blog/goldengate-zero-downtime-migration/): stop writes on premises, let Extract reach the end of the redo, let the path and Replicat drain, check, move sequences forward, enable triggers and jobs on Autonomous, and reconnect the application.

The way back is reverse replication from Autonomous to the old database. Prepare it before the cutover and start it at the switch:

- **Capture from Autonomous** is supported, and the GoldenGate documentation has a separate prerequisites page for it. Follow that page and build the Extract in `ocigg`.
- **Apply on premises** with a Replicat on `dc1`, fed by a distribution path from `ocigg` to `dc1`, or by a receiver path on `dc1` if the data center accepts no incoming connections. Oracle has a matching quickstart for sending data from OCI GoldenGate to an on-premises GoldenGate.
- Keep it running until the business is sure, then stop it and unregister the Extract.

## Caveats

**Network**

- **Latency limits.** Over about 80 ms to the source, Extract slows; over about 5 ms to the target, Replicat slows (OCI's figures). Keep Replicat in the target's region.
- **Bandwidth.** The trail is a large fraction of redo. Measure peak redo and test the link with the copy and the catch-up running.
- **Certificates and DNS** fail in quiet ways: a path that never connects, or a connection that resolves to the wrong address. Test both before the copy, not after.

**Autonomous as a target**

- **Some objects and types will not move as they are.** CPAT and the non-supported types list tell you which before you start.
- **DDL** is supported only within Autonomous's own restrictions, according to GoldenGate's page. Freeze DDL for the migration window, or read [GoldenGate series Part 9](/blog/goldengate-ddl-replication/) and test what you plan to replicate.
- **No integrated Replicat**, and a Replicat that idles for an hour is disconnected.
- **The `ADMIN` user is not `SYS`.** Plan grants and object ownership with that in mind.

**Process**

- **Extract before the copy, always.** Starting it after the export loses the changes in between, silently.
- **Do not use `HANDLECOLLISIONS`** to cover a messy copy. It hides real differences along with the overlap.
- **Sequences** are the classic cutover bug: move every target sequence above the source's last value before the application connects.
- **Licensing.** OCI GoldenGate is billed as a cloud service, and an on-premises GoldenGate install for Option B is licensed separately. Check both before you plan around them.

## When another tool fits better

- **An outage of hours is fine.** Data Pump export, upload to Object Storage and import, with no GoldenGate at all.
- **You want the steps automated.** Oracle Zero Downtime Migration's logical online method runs CPAT, Data Pump through Object Storage and GoldenGate replication for you, and can pause before the switch so you can validate. It uses the same pieces as this guide.
- **The target is a database you manage at the same version.** For Base Database Service or Exadata Database Service, ZDM's physical online method builds a Data Guard standby in OCI and switches over to it. No logical copy, no data type questions.

## Summary

- Run Extract on premises and send trails to OCI GoldenGate over HTTPS when the link is long; run everything in OCI GoldenGate when it is short.
- Assess with CPAT, fix keys and unsupported types, and measure redo before building anything.
- Unlock `ggadmin`, connect through the `_low` service, and give every Replicat an `AUTORESTART` profile.
- Copy with Data Pump as of one SCN through Object Storage, and start the Replicat with `AFTERCSN` at that SCN.
- Switch with the GoldenGate series' Part 5 runbook, with reverse replication ready before the cutover.

Next, Part 2 moves an Oracle database from one cloud to another: Amazon RDS for Oracle to OCI.

Sources: [OCI GoldenGate connectivity](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocihh/index.html) · [Send data from Oracle GoldenGate to OCI GoldenGate](https://docs.oracle.com/en/cloud/paas/goldengate-service/hotto/index.html) · [OCI GoldenGate: what's supported](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/whats-supported.html) · [Prerequisites for applying to Autonomous AI Database](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/adb-prerequisites-adb-replicat.html) · [Configure Replicat for Autonomous AI Database](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/adb-configure-ogg-replication-autonomous-databases.html) · [Replicat limitations for Autonomous AI Database](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/adb-ogg-replicat-limitations.html) · [Data type limitations for Autonomous AI Database](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/adb-data-type-limitations-ddl-and-dml-replication.html) · [Introduction to Zero Downtime Migration](https://docs.oracle.com/en/database/oracle/zero-downtime-migration/26.1/zdmug/introduction-to-zero-downtime-migration.html)
