---
title: 'Initial load without gaps or duplicates: instantiation CSNs and Data Pump'
description: 'Part 4 of Oracle GoldenGate, from migration to active-active. How to copy existing data to the target and start Replicat at exactly the right point, two documented ways, and why HANDLECOLLISIONS is not one of them.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'dataops', 'oracle']
---

Replication only moves changes. Before a single change can be applied, the target needs a copy of the existing data that matches the source at one exact point in time, and Replicat has to start precisely after that point. Start too early and Replicat re-applies changes the copy already contains: duplicate-key errors on inserts, and worse, silently re-applied updates. Start too late and changes made between the copy and the start are lost forever, with no error at all.

This step is called **instantiation**. Get it right and everything after it is routine. Get it wrong and you spend weeks chasing `ORA-01403` errors and differences nobody can explain.

## The one rule

> Every change is either in the copy or in the trail Replicat applies, never in both and never in neither.

Both methods below enforce that rule with a CSN (for Oracle, an SCN). Data Pump exports the data as of an SCN, and Replicat skips everything at or before it.

## Method 1: per-table instantiation CSNs (no manual SCN)

Newer GoldenGate releases can let Data Pump and Replicat agree on the point for each table automatically. Data Pump records an **instantiation CSN** for each table it exports. On import, those CSNs are stored in the target's dictionary, and Replicat filters out any trail record at or before the CSN for its table.

**1. Prepare the source tables.** When you add supplemental logging, the `PREPARECSN` option prepares the tables so the export carries instantiation CSNs. Its default mode is `NOWAIT`. `WAIT` waits for in-flight transactions on the tables first.

```text
DBLOGIN USERIDALIAS ggeast DOMAIN OracleGoldenGate
ADD SCHEMATRANDATA hr
INFO SCHEMATRANDATA hr
```

The `INFO` output should mention `PREPARECSN` for the schema. For individual tables: `ADD TRANDATA hr.orders PREPARECSN WAIT`.

**2. Start Extract** (Part 3) so it is capturing changes before the export begins.

**3. Export and import with Data Pump.** No `FLASHBACK_SCN` is needed for this method.

```bash
expdp ggadmin@pdbeast SCHEMAS=hr DIRECTORY=dp_dir DUMPFILE=hr_%U.dmp PARALLEL=4 LOGFILE=hr_exp.log
impdp ggadmin@pdbwest SCHEMAS=hr DIRECTORY=dp_dir DUMPFILE=hr_%U.dmp PARALLEL=4 LOGFILE=hr_imp.log
```

Use a user with the Data Pump privileges your security team allows; it does not have to be the GoldenGate user.

**4. Turn on filtering in the Replicat and start it.**

```text
REPLICAT repe
USERIDALIAS ggwest DOMAIN OracleGoldenGate
DBOPTIONS ENABLE_INSTANTIATION_FILTERING
SOURCECATALOG pdbeast
MAP hr.*, TARGET hr.*;
```

```text
START REPLICAT repe
```

The Replicat report shows a line per table saying that instantiation CSN filtering is enabled at a given CSN. Read those lines: they are your proof that every table was filtered. Once Replicat is past every table's CSN, the documentation says you can remove `ENABLE_INSTANTIATION_FILTERING`.

The strength of this method is that tables do not all have to be copied at one SCN. You can add a table to an existing replication later: export and import just that table, and Replicat picks up its new instantiation CSN.

If you copy a table some other way (for example `CREATE TABLE AS SELECT` over a database link, or a restore), you can set the CSN yourself with `SET_INSTANTIATION_CSN ... FOR schema.table FROM <source global name>` in the Admin Client.

## Method 2: one SCN for everything

The classic method uses one SCN for the whole copy. It works on every release and is easy to reason about.

**1. Start Extract first.** It must be capturing before the SCN you choose.

**2. Wait for old transactions to finish.** Any transaction that started before Extract started may be only partly in the trail. Check on the source that nothing older than the Extract start is still open:

```sql
SELECT s.sid, s.username, t.start_time, t.start_scn
FROM   v$transaction t JOIN v$session s ON s.saddr = t.ses_addr
ORDER  BY t.start_scn;
```

If a long-running batch job started before Extract, wait for it to commit, or stop it, before you take the SCN.

**3. Take the SCN and export as of it.**

```sql
SELECT current_scn FROM v$database;   -- say 48210557
```

```bash
expdp ggadmin@pdbeast SCHEMAS=hr FLASHBACK_SCN=48210557 DIRECTORY=dp_dir \
      DUMPFILE=hr_%U.dmp PARALLEL=4 LOGFILE=hr_exp.log
impdp ggadmin@pdbwest SCHEMAS=hr DIRECTORY=dp_dir DUMPFILE=hr_%U.dmp PARALLEL=4 LOGFILE=hr_imp.log
```

`FLASHBACK_SCN` makes the whole export consistent as of that SCN, which needs enough undo to cover the export's run time. A large export that hits `ORA-01555` has to be restarted, so size undo retention before you begin.

**4. Start Replicat after the SCN.**

```text
START REPLICAT repe, AFTERCSN 48210557
```

`AFTERCSN` skips every transaction that committed at or before the SCN, because the export already contains it. It applies everything after.

## What about HANDLECOLLISIONS?

Older runbooks often skip the precise point and turn on `HANDLECOLLISIONS` instead. With it, Replicat overwrites a row when an insert hits a duplicate key and quietly tolerates updates and deletes for rows that are missing. That hides the overlap between the copy and the trail, and it also hides every real problem that produces the same errors: a missed table, a bad filter, a second writer on the target.

Oracle's reference for the parameter is direct about this:

- Turn it off once the changes captured during the initial load have been applied, because errors after that point mean something is wrong and someone should look at them.
- Integrated Replicat's error handling is not appropriate with it, and Oracle recommends precise instantiation instead.
- Its primary-key update handling needs all columns logged, or converted inserts can fail on `NOT NULL` columns.

Use one of the two methods above. If you inherit a Replicat with `HANDLECOLLISIONS` switched on permanently, [Part 8](/blog/goldengate-troubleshooting-replicat-errors/) shows how to replace it with an exceptions table so each error becomes evidence instead of being swallowed.

## Big databases

For large copies, Data Pump is not the only tool. A physical copy (RMAN restore, a cloned standby) can be the starting point too, as long as you know its SCN exactly and start Replicat with `AFTERCSN` at that SCN, or set instantiation CSNs for the tables. Practical points that apply whatever you use:

- **Start Extract early**, even days before the copy, so the trail already holds everything from before the instantiation point. Size trail storage for it.
- **Keep Replicat stopped during the import.** Start it only once the copy is complete.
- **Disable target triggers and cascading constraints** for tables where the source already enforces the result, or you will apply effects twice. Re-enable them at cutover if the target becomes the primary.
- **Sequences:** values on the target lag behind the source. Plan to move them forward at cutover (Part 5).

## Check that the copy matches

Before you trust the replication, compare the two sides. At minimum, compare row counts per table at a quiet moment and spot-check the newest rows. For real assurance, compare content: hash or checksum comparisons table by table, or a comparison tool such as Oracle GoldenGate Veridata, which compares data while replication is running.

## Summary

- Every change must be in the copy or the trail, never both and never neither.
- Per-table instantiation CSNs let Data Pump and Replicat agree on the point automatically.
- The classic method exports with `FLASHBACK_SCN` and starts Replicat with `AFTERCSN` at the same SCN, after old transactions have finished.
- `HANDLECOLLISIONS` hides overlap and real errors alike; use precise instantiation instead.

Next, Part 5 uses all of this for a zero-downtime migration: keep the old database live, catch the new one up, switch the application over, and keep a way back.

Sources: [Using Data Pump for automatic per-table instantiation](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/using-data-pump-automatic-table-instantiation-oracle-ma.html) · [ADD TRANDATA (PREPARECSN)](https://docs.oracle.com/en/database/goldengate/core/26/gclir/add-trandata.html) · [HANDLECOLLISIONS](https://docs.oracle.com/en/database/goldengate/core/26/reference/handlecollisions-nohandlecollisions.html)
