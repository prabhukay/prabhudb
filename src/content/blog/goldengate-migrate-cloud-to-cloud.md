---
title: 'Cloud to cloud with GoldenGate: Amazon RDS for Oracle to OCI without downtime'
description: 'Part 2 of Database migrations with Oracle GoldenGate. Move a live Oracle database from Amazon RDS for Oracle to Oracle Cloud Infrastructure: where Extract and Replicat should run, the cross-cloud network, preparing RDS with its rdsadmin procedures, an initial load that needs no dump files, the cutover and reverse replication back to AWS.'
pubDate: 2026-12-21
tags: ['goldengate', 'replication', 'cloud', 'oracle']
---

[Part 1](/blog/goldengate-migrate-onprem-to-cloud/) moved a database from your own data center into OCI. This part moves one between two clouds: an **Amazon RDS for Oracle** instance in AWS goes to **Oracle Base Database Service** in OCI. The same pattern works in the other direction, and between other managed services, so the steps are written to carry over.

Two things make cloud to cloud different from on premises to cloud. The source is a managed service, so you cannot log in as `SYS` or reach the host, and every database setting goes through the provider's own procedures. And the network between the clouds is long, billed and owned by two providers, so where each GoldenGate process runs matters more than usual.

> **What was tested.** I wrote this from Oracle's GoldenGate 26ai and OCI GoldenGate documentation and from AWS's RDS for Oracle documentation, linked throughout and listed at the end. I did not run it against a real RDS instance or OCI database, so treat the commands as a starting point for a rehearsal, not a verified runbook. Where I am interpreting rather than quoting the documentation, the text says so. These are independent notes, not official Oracle or AWS material.

## Use cases

| Situation | Example |
|---|---|
| Consolidating on one cloud | A company standardizing on OCI moves its RDS for Oracle databases there. |
| Moving to a service RDS does not offer | Exadata, Autonomous, or features RDS restricts, such as `SYS` access or custom patching. |
| Cost or licensing changes | A license or pricing change makes another cloud cheaper for the same workload. |
| A long, safe transition | Both copies run in parallel for weeks, and the application moves one service at a time. |

## Where the processes run

OCI GoldenGate's connectivity page gives two numbers that decide the layout: Extract performance may suffer when latency to the source exceeds **80 ms**, and Replicat performance when latency to the target exceeds **5 ms**. Replicat therefore always belongs in the target's cloud, close to the database. Extract depends on the distance between the two regions.

```text
Option A: OCI GoldenGate does both (regions close together)
 RDS for Oracle ◀──SQL*Net over VPN── Extract ─▶ trail ─▶ Replicat ──▶ Base Database Service
 (AWS)                                (OCI GoldenGate deployment, OCI region)

Option B: a capture hub in AWS (regions far apart)
 RDS for Oracle ──▶ Extract ─▶ trail ─▶ distribution path ══ HTTPS 443 ══▶ OCI GoldenGate ─▶ Replicat ──▶ Base DB
 (AWS)           (GoldenGate 26ai on EC2,                                  (OCI region)
                  same AWS region as RDS)
```

- **Option A** needs no GoldenGate software in AWS. OCI GoldenGate lists Amazon RDS for Oracle 19c and 21c as a supported technology. It fits when the two regions are near each other, for example AWS `us-east-1` and OCI Ashburn, which are both in northern Virginia.
- **Option B** follows AWS's own guidance, which describes a GoldenGate hub on EC2 doing remote capture from RDS. Extract stays close to RDS, and only the trail crosses between the clouds. Trails are typically 30 to 40 percent of the redo volume and compress well, according to OCI's page.

When in doubt, measure the round trip from a VM in the OCI region to the RDS endpoint, and from an EC2 instance in the RDS region to the OCI database. Those two numbers decide it. This guide uses **Option B**.

## The lab in this guide

| Item | Name used here |
|---|---|
| Source | Amazon RDS for Oracle 19c, Enterprise Edition, non-CDB, schema `app` |
| Capture hub | GoldenGate 26ai Microservices on EC2, deployment `aws`, same region and VPC as RDS |
| Apply | OCI GoldenGate deployment `ocigg`, technology Oracle |
| Target | Oracle Base Database Service 19c, PDB `pdbapp` |
| Network | Site-to-site IPSec VPN between the AWS VPC and the OCI VCN |
| Processes | Extract `exap`, path `dpoci`, Replicat `rpap`; initial load Extract `ilap`, Replicat `rlap` |

## Step 1: connect the clouds

Build private connectivity between the VPC and the VCN, typically a site-to-site IPSec VPN between an AWS virtual private gateway or transit gateway and an OCI dynamic routing gateway. Then:

- Allow the EC2 hub to reach RDS on its listener port inside AWS.
- Allow the hub to reach the OCI GoldenGate deployment on **443**, through the VPN to its private endpoint or to a public endpoint if you give it one.
- Allow the deployment's ingress IPs to reach the Base Database listener (usually 1521) inside OCI.
- Encrypt the database connections. AWS's GoldenGate page asks for Oracle SSL or native network encryption between the hub and the database; on RDS both are set up through an option group.

Data that leaves AWS is billed as data transfer out. Estimate it from peak redo and the trail ratio above before you commit to a schedule.

## Step 2: prepare RDS for Oracle

RDS gives you procedures in the `rdsadmin` package in place of the `ALTER DATABASE` and `ALTER SYSTEM` statements in [GoldenGate series Part 2](/blog/goldengate-prepare-oracle-database/). Connected as the master user:

```sql
-- forced logging and minimal supplemental logging
EXEC rdsadmin.rdsadmin_util.force_logging(p_enable => true);
EXEC rdsadmin.rdsadmin_util.alter_supplemental_logging(p_action => 'ADD');

-- keep archived logs long enough for Extract to catch up after an outage
EXEC rdsadmin.rdsadmin_util.set_configuration('archivelog retention hours', 24);
```

- **`ENABLE_GOLDENGATE_REPLICATION`** is set in a DB parameter group, not with `ALTER SYSTEM`. AWS's page says it is dynamic, so applying the group takes effect without a reboot. Check it with `SHOW PARAMETER enable_goldengate_replication`.
- **Retention.** AWS's minimum is one hour. Set it longer than any outage of the hub, the network or the instance you would want to survive, and check that the instance's storage holds that many hours of archived logs. AWS gives a query on `V$ARCHIVED_LOG` to measure it.
- **Multitenant.** AWS's page says capture works on non-CDB instances, and remote capture from a PDB on a CDB instance needs 26ai, 21c, or 19c at the April 2024 release update or later.

**The capture user.** AWS's page creates a tablespace and user, then grants:

```sql
CREATE TABLESPACE ogg_data;
CREATE USER oggadm1 IDENTIFIED BY "<strong password>"
  DEFAULT TABLESPACE ogg_data TEMPORARY TABLESPACE temp;
ALTER USER oggadm1 QUOTA UNLIMITED ON ogg_data;

GRANT CREATE SESSION, ALTER SESSION TO oggadm1;
GRANT RESOURCE TO oggadm1;
GRANT SELECT ANY DICTIONARY TO oggadm1;
GRANT FLASHBACK ANY TABLE TO oggadm1;
GRANT SELECT ANY TABLE TO oggadm1;
EXEC rdsadmin.rdsadmin_util.grant_sys_object('DBA_CLUSTERS', 'OGGADM1');
GRANT EXECUTE ON DBMS_FLASHBACK TO oggadm1;
GRANT SELECT ON SYS.V_$DATABASE TO oggadm1;
GRANT ALTER ANY TABLE TO oggadm1;

EXEC rdsadmin.rdsadmin_dbms_goldengate_auth.grant_admin_privilege(
       grantee                 => 'OGGADM1',
       privilege_type          => 'capture',
       grant_select_privileges => true,
       do_grants               => TRUE);
```

AWS's page does not say why `ALTER ANY TABLE` is on the list. My reading is that it lets the user run `ADD TRANDATA`, which alters each table's supplemental logging *(inferred)*. If your security team objects to it, ask whether the master user can add table-level supplemental logging instead, and test the Extract without the grant.

## Step 3: prepare the OCI target

Prepare Base Database Service as any Oracle target: `ENABLE_GOLDENGATE_REPLICATION`, an apply user in `pdbapp` (the `OGG_APPLY` role on 26ai, the documented privileges on 19c), and the application schema. [GoldenGate series Part 2](/blog/goldengate-prepare-oracle-database/) has the details.

In OCI GoldenGate, create an **Oracle AI Database** connection to `pdbapp` with the apply user and assign it to `ocigg`. This guide calls it `appoci`.

## Step 4: capture on the EC2 hub

Install GoldenGate 26ai for Oracle on the EC2 instance and create the `aws` deployment with `oggca.sh`. The hub needs an Oracle client network configuration that reaches RDS; AWS's page gives a TNS entry for the RDS endpoint. Then, in the Admin Client:

```text
CONNECT https://aws-hub:<admin-port> DEPLOYMENT aws AS <oggadmin> PASSWORD <password>
ALTER CREDENTIALSTORE ADD USER oggadm1@rdsapp ALIAS ggrds DOMAIN OracleGoldenGate
DBLOGIN USERIDALIAS ggrds DOMAIN OracleGoldenGate
ADD SCHEMATRANDATA app
REGISTER EXTRACT exap DATABASE
ADD EXTRACT exap, INTEGRATED TRANLOG, BEGIN NOW
ADD EXTTRAIL ap, EXTRACT exap
```

```text
EXTRACT exap
USERIDALIAS ggrds DOMAIN OracleGoldenGate
EXTTRAIL ap
TABLE app.*;
```

```text
START EXTRACT exap
```

`rdsapp` is the TNS alias for the instance. Capture starts now, before any copy, as [GoldenGate series Part 4](/blog/goldengate-initial-load-instantiation/) requires.

## Step 5: the path to OCI

The path from the hub to OCI GoldenGate works as in [Part 1, Step 6](/blog/goldengate-migrate-onprem-to-cloud/#step-6-the-distribution-path-to-oci): trust the CA certificate that signs the OCI deployment's certificate, create an Operator user in `ocigg`, store it as a path connection on `aws`, and add a distribution path to `<domain>.deployment.goldengate.<region>.oci.oraclecloud.com` on port 443 with trail `ap`.

## Step 6: an initial load with no dump files

With Data Pump, RDS writes dump files to its own `DATA_PUMP_DIR`, so moving them means copying them to Amazon S3 with RDS's S3 integration and then on to OCI. For a database that is not huge, GoldenGate can do the copy itself through the same path, with no files to move between clouds. Oracle documents this as precise instantiation with an initial load Extract.

1. **Pick the SCN.** Wait until transactions that were open when `exap` was registered have finished, then take an SCN that is later than its registration SCN. Oracle's procedure uses this query:

   ```sql
   SELECT MIN(scn) AS instantiation_scn
     FROM (SELECT MIN(start_scn) AS scn FROM gv$transaction
           UNION ALL
           SELECT current_scn FROM gv$database);
   ```

2. **Run the initial load Extract** on `aws`, reading every table as of that SCN:

   ```text
   ADD EXTRACT ilap SOURCEISTABLE
   EDIT PARAMS ilap
   ```

   ```text
   EXTRACT ilap
   USERIDALIAS ggrds DOMAIN OracleGoldenGate
   EXTFILE il MEGABYTES 2000 PURGE
   TABLE app.*, SQLPREDICATE "AS OF SCN 9184421";
   ```

   ```text
   START EXTRACT ilap
   ```

   `AS OF SCN` is a flashback query, so RDS needs enough undo to cover the load's run time. Oracle's A-Team suggests splitting large tables across several initial load Extracts with `FILTER (@RANGE(n, total))`.

3. **Send trail `il`** to `ocigg` with a second distribution path.

4. **Apply it** with a separate parallel Replicat `rlap` in `ocigg`, reading `il`. An initial load trail arrives as one large synthetic transaction, so the A-Team's examples set `SPLIT_TRANS_RECS` (for example `10000`) to commit in pieces. When `STATS` on `rlap` matches the row counts in the `ilap` report, stop and delete `rlap`.

5. **Start the ongoing Replicat** after the SCN:

   ```text
   ADD REPLICAT rpap, PARALLEL, EXTTRAIL ap, CHECKPOINTTABLE ggadmin.ckpt
   ```

   ```text
   REPLICAT rpap
   USERIDALIAS appoci DOMAIN OracleGoldenGate
   MAP app.*, TARGET pdbapp.app.*;
   ```

   ```text
   START REPLICAT rpap, AFTERCSN 9184421
   ```

The copy as of SCN 9184421 holds everything committed up to and including it, so `AFTERCSN` is the boundary that applies each change exactly once. Oracle's own initial load page starts the Replicat with `ATCSN`. The difference matters only for a transaction that committed at exactly that SCN; test it in the rehearsal, and leave `HANDLECOLLISIONS` out.

**For very large databases**, Data Pump with `FLASHBACK_SCN` is faster: export to `DATA_PUMP_DIR`, copy the dump files to S3 with RDS's S3 integration, then to OCI Object Storage, and import. The Replicat starts the same way, with `AFTERCSN` at the export's SCN.

## Step 7: run both, validate, switch

From here the [GoldenGate series Part 5 runbook](/blog/goldengate-zero-downtime-migration/) applies unchanged: heartbeat tables for real lag ([GoldenGate series Part 7](/blog/goldengate-lag-heartbeat-monitoring/)), content comparisons while live, read-only tests on the target, then a rehearsed cutover with sequences moved forward before the application connects.

Two points are specific to RDS:

- **Stopping writes.** You cannot reach the host, so do it from SQL and from the application side: lock the application users (`ALTER USER ... ACCOUNT LOCK`), stop the application and batch servers, and confirm no application sessions remain in `V$SESSION`.
- **Draining.** `SEND EXTRACT exap, LOGEND` on the hub confirms Extract has reached the end of the redo; then let the path and Replicat drain before the checks.

## Step 8: the way back to AWS

Reverse replication goes from OCI to RDS:

- **Capture** from Base Database Service with an Extract in `ocigg`, prepared like any Oracle source.
- **Apply** to RDS. AWS's page says RDS supports remote delivery with integrated, parallel, coordinated and classic Replicat. Run the Replicat on the EC2 hub, close to RDS, fed by a distribution path from `ocigg`, or by a receiver path on the hub if it accepts no incoming connections.
- **The RDS side needs an apply user and a checkpoint table**, and the application's triggers and jobs on RDS must not fire on replicated changes after the switch.

Start it at the cutover, keep it through at least one business cycle, then stop it and unregister the OCI Extract.

## Caveats

**The managed source**

- **No `SYS`, no host.** Every setting goes through a parameter group or an `rdsadmin` procedure. Plan the change window for parameter group changes that need a reboot, even though `ENABLE_GOLDENGATE_REPLICATION` does not.
- **Archived log retention is a single setting.** Too short and Extract cannot recover after an outage; too long and the instance fills its storage.
- **PDB capture on RDS** needs a recent enough release, as above.
- **Licensing.** AWS's page says GoldenGate on RDS for Oracle is bring your own license, and Oracle Support handles GoldenGate issues.

**The cross-cloud network**

- **Latency** decides where Extract runs. Replicat always runs in the target's cloud.
- **Two providers, two sets of rules.** A VPN tunnel that drops quietly stops the path; monitor the path's status, not only the Replicat's lag.
- **Egress is billed.** Size it from peak redo before the copy.

**The data**

- **Same database, same types.** Oracle to Oracle has no type mapping questions, but the target must support everything the source uses. If the target is Autonomous rather than Base Database, check its non-supported types as in Part 1.
- **The initial load Extract is single-threaded per Extract** (A-Team). Split large tables or use Data Pump.
- **DDL.** Freeze it during the migration, or read [GoldenGate series Part 9](/blog/goldengate-ddl-replication/) first.

## Other cloud pairs

The same steps carry over with the provider's own procedures in place of `rdsadmin`:

- **Into Oracle Database@AWS, @Azure or @Google Cloud.** OCI GoldenGate lists these as supported technologies, so you can move off RDS while staying inside AWS, or move a database into Oracle's service in Azure or Google Cloud.
- **From OCI back to another cloud.** Reverse the roles: the capture hub runs near the OCI source, and the apply runs near the target.
- **Non-Oracle managed sources** such as RDS for SQL Server, Azure SQL Managed Instance, RDS for MySQL or Cloud SQL for PostgreSQL. Parts 3 to 5 cover the heterogeneous pieces.

## Summary

- Replicat runs next to the target; Extract runs next to the source unless the regions are close.
- On RDS, use parameter groups and `rdsadmin` procedures for logging, retention and grants.
- An initial load Extract `AS OF SCN` copies the data through the GoldenGate path, with no dump files to move between clouds; start the ongoing Replicat after that SCN.
- Cut over with the GoldenGate series' Part 5 runbook, with reverse replication from OCI to RDS ready.

Next, Part 3 changes the database engine as well: Microsoft SQL Server to Oracle.

Sources: [Using Oracle GoldenGate with Amazon RDS for Oracle](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Appendix.OracleGoldenGate.html) · [Setting up Oracle GoldenGate on RDS for Oracle](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Appendix.OracleGoldenGate.setting-up.html) · [RDS for Oracle log-related tasks](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Appendix.Oracle.CommonDBATasks.Log.html) · [OCI GoldenGate: what's supported](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocigg/whats-supported.html) · [OCI GoldenGate connectivity](https://docs.oracle.com/en/cloud/paas/goldengate-service/ocihh/index.html) · [Precise instantiation using initial load Extract](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/instantiate-add-initial-load-extract-using-admin-client.html) · [Oracle to MySQL precise instantiation (Oracle A-Team)](https://blogs.oracle.com/dataintegration/post/oracle-goldengate-oracle-to-mysql-precise-instantiation)
