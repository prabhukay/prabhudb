---
title: 'Your first GoldenGate replication, step by step, with the Admin Client'
description: 'Part 3 of Oracle GoldenGate, from migration to active-active. Register and start an integrated Extract, send its trail over a distribution path, apply it with a parallel Replicat, and prove that a row made the trip.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication']
---

With the databases prepared in [Part 2](/blog/goldengate-prepare-oracle-database/), this part builds the smallest useful replication: changes to the `hr` schema in `pdbeast` flow to the same schema in `pdbwest`. To keep the first run honest, start with a new, empty table on both sides. Copying existing data correctly is a separate problem with its own pitfalls, and [Part 4](/blog/goldengate-initial-load-instantiation/) is about exactly that.

The setup has two GoldenGate deployments, `east` near the source and `west` near the target. You can also run both ends from one deployment in a lab; the commands are the same.

## Step 0: a table to watch

Create the same empty table in both PDBs:

```sql
CREATE TABLE hr.gg_demo (
  id         NUMBER PRIMARY KEY,
  note       VARCHAR2(100),
  updated_at TIMESTAMP DEFAULT SYSTIMESTAMP
);
```

If you ran `ADD SCHEMATRANDATA hr` in Part 2, the new table already has the supplemental logging it needs. Check with `INFO TRANDATA hr.gg_demo`.

## Step 1: connect the Admin Client

```text
adminclient
CONNECT https://east-host:<port> DEPLOYMENT east AS <oggadmin> PASSWORD <password>
DBLOGIN USERIDALIAS ggeast DOMAIN OracleGoldenGate
```

`CONNECT` logs in to the deployment's services. `DBLOGIN` logs in to the database with the credential alias from Part 2. Most commands below need both.

## Step 2: register and add the Extract

Integrated Extract has to be registered with the database before it is added. Registration creates the logmining session that will hand changes to Extract.

```text
REGISTER EXTRACT exte DATABASE
ADD EXTRACT exte, INTEGRATED TRANLOG, BEGIN NOW
ADD EXTTRAIL ea, EXTRACT exte
```

- `BEGIN NOW` starts capture from the moment the Extract is added. It is fine for an empty table. For real data you start from a known SCN instead, and Part 4 shows why.
- `ADD EXTTRAIL ea` creates the trail `ea` that this Extract writes. A trail belongs to one Extract. Trail files default to 500 MB each, and `MEGABYTES` changes that, up to 2000.

## Step 3: the Extract parameter file

```text
EDIT PARAMS exte
```

```text
EXTRACT exte
USERIDALIAS ggeast DOMAIN OracleGoldenGate
EXTTRAIL ea
TABLE hr.*;
```

Because the Extract connects straight to the PDB, `TABLE hr.*` uses two-part names. With root-level capture it would be `TABLE pdbeast.hr.*`.

Start it and look at it:

```text
START EXTRACT exte
INFO EXTRACT exte, DETAIL
VIEW REPORT exte
```

The report is the first place to look for anything wrong: it lists the parameters Extract actually read, the tables it resolved and any warnings.

## Step 4: a distribution path to the target

The Distribution Service on `east` sends trail `ea` to the Receiver Service on `west`:

```text
ADD DISTPATH dpe SOURCE trail://localhost:<east-distribution-port>/services/v2/sources?trail=ea
                 TARGET wss://west-host:<west-receiver-port>/services/v2/targets?trail=ea
START DISTPATH dpe
INFO DISTPATH dpe
```

- The source side always uses the `trail://` scheme.
- Use `wss://` across networks so the trail is encrypted in transit.
- The path also needs to authenticate to the target deployment. `ADD DISTPATH` takes an `AUTHENTICATION` clause for that (a credential alias, a certificate or OAuth). Set it up the way your security team expects, not with a shared admin password.

If the target network will not accept incoming connections, create a receiver path on `west` instead, which pulls the trail from `east`.

## Step 5: the Replicat

Switch to the target deployment and log in to `pdbwest`:

```text
CONNECT https://west-host:<port> DEPLOYMENT west AS <oggadmin> PASSWORD <password>
DBLOGIN USERIDALIAS ggwest DOMAIN OracleGoldenGate
ADD CHECKPOINTTABLE ggadmin.ggs_checkpoint
ADD REPLICAT repe, PARALLEL, EXTTRAIL ea, CHECKPOINTTABLE ggadmin.ggs_checkpoint
EDIT PARAMS repe
```

```text
REPLICAT repe
USERIDALIAS ggwest DOMAIN OracleGoldenGate
MAP_PARALLELISM 2
APPLY_PARALLELISM 4
SOURCECATALOG pdbeast
MAP hr.*, TARGET hr.*;
```

- `PARALLEL` without `INTEGRATED` makes a nonintegrated parallel Replicat, which Oracle's documentation recommends as the default choice. [Part 6](/blog/goldengate-choosing-replicat/) explains the other types and when you need them.
- Parallel Replicat requires a checkpoint table. It records applied transactions in the same database transaction as the data, which is what makes restarts exact.
- `SOURCECATALOG pdbeast` names the source PDB once, so the `MAP` can use two-part names. The `MAP` syntax also accepts `pdbeast.hr.*` directly.

```text
START REPLICAT repe
INFO REPLICAT repe, DETAIL
```

## Step 6: prove a row made the trip

On the source:

```sql
INSERT INTO hr.gg_demo (id, note) VALUES (1, 'hello from east');
COMMIT;
UPDATE hr.gg_demo SET note = 'updated on east' WHERE id = 1;
COMMIT;
```

On the target, a moment later:

```sql
SELECT id, note FROM hr.gg_demo;
```

Then ask GoldenGate what it did:

```text
STATS EXTRACT exte, TABLE hr.gg_demo
STATS REPLICAT repe, TABLE hr.gg_demo
LAG REPLICAT repe
```

Both `STATS` commands should report one insert and one update for the table. If Extract counted them and Replicat did not, the problem is in the path or the Replicat; if neither counted them, check the Extract report and the supplemental logging.

## Step 7: stop and start in the right order

Day-to-day operations are mostly stopping and starting cleanly:

- **Planned target maintenance:** stop Replicat. Extract and the path keep running and the trail grows on the target side until Replicat is back.
- **Network work:** stop the distribution path. The trail grows on the source side.
- **Source maintenance:** stop Extract last and start it first. Keep the archived logs it will need when it comes back.

Do not delete trail files to save space while any process still has to read them, and do not reposition a process with `ALTER ... BEGIN` or `EXTRBA` unless you know exactly which transactions you are skipping or repeating.

## A short troubleshooting map

| Symptom | First thing to check |
|---|---|
| Extract will not start | `VIEW REPORT exte`; registration (`REGISTER EXTRACT`) and the database user's role |
| Extract runs but captures nothing | The `TABLE` names (two-part vs three-part), supplemental logging, whether the change was committed |
| Path is running but target trail does not grow | Authentication and network between the services, `INFO DISTPATH dpe` |
| Replicat abends on the first update | The row does not exist on the target, or the key is not logged. See [Part 8](/blog/goldengate-troubleshooting-replicat-errors/) |

## Summary

- Register, then add, the integrated Extract; give it a trail; keep the parameter file short.
- A distribution path moves the trail, over `wss://` with proper authentication.
- A nonintegrated parallel Replicat with a checkpoint table is the default apply.
- `STATS` on both ends tells you where a change stopped.

Next, Part 4 replaces the empty demo table with real data: how to copy existing rows to the target and start Replicat at exactly the right point, with no gaps and no duplicates.

Sources: [REGISTER EXTRACT](https://docs.oracle.com/en/database/goldengate/core/26/gclir/register-extract.html) · [ADD EXTRACT](https://docs.oracle.com/en/database/goldengate/core/26/gclir/add-extract.html) · [ADD EXTTRAIL](https://docs.oracle.com/en/database/goldengate/core/26/gclir/add-exttrail.html) · [ADD DISTPATH](https://docs.oracle.com/en/database/goldengate/core/26/gclir/add-distpath.html) · [ADD REPLICAT](https://docs.oracle.com/en/database/goldengate/core/26/gclir/add-replicat.html) · [Configure a Replicat parameter file](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/replicat-configure-replicat-parameter-file.html)
