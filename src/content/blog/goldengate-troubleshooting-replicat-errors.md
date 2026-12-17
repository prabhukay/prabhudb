---
title: 'When Replicat abends: ORA-01403, ORA-00001, exceptions tables and Logdump'
description: 'Part 8 of Oracle GoldenGate, from migration to active-active. A calm method for apply errors: read the report, find the exact trail record, work out why the target disagrees with the source, fix the cause, and record every future failure in an exceptions table instead of discarding it.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'observability']
---

Sooner or later a Replicat stops with `ABENDED` next to its name, usually at night. The tempting fix is to make the error go away: `REPERROR (DEFAULT, DISCARD)`, or `HANDLECOLLISIONS`, and start it again. It runs. The target is now different from the source, nobody knows where, and the next person to find out will be a user.

This part is a method for apply errors that keeps the target trustworthy.

## Step 1: read what GoldenGate already told you

```text
INFO REPLICAT repe, DETAIL
VIEW REPORT repe
```

The report ends with the error, the table, the operation and the position in the trail: the trail file sequence number and the relative byte address (RBA) of the record. Write those down. The deployment's error log (`ggserr.log`) has the same events with timestamps, alongside every start and stop.

## Step 2: understand the two common errors

**ORA-01403: no data found.** An update or delete could not find the row on the target. With integrated Replicat you may see it first as ORA-26787. Causes, roughly in order of how often they show up:

| Cause | What happened |
|---|---|
| Instantiation gap | The row existed on the source before the copy point but was not in the copy, or Replicat started at the wrong CSN ([Part 4](/blog/goldengate-initial-load-instantiation/)) |
| Another writer on the target | A job, an application or a person changed or deleted the row outside GoldenGate |
| Cascade | An earlier insert was missed, so every later change to that key fails |
| Filter or mapping gap | A filter dropped the insert but lets later updates through |
| Duplicate mapping | Two Replicats, or overlapping wildcards, apply the same table |
| Key mismatch | Source and target keys differ, or a keyless table is matched on every column and one value differs |
| Reprocessing | Someone repositioned a process and changes were replayed |

**ORA-00001: unique constraint violated.** An insert hit a row that already exists. It is usually the mirror image of the first two causes: the row came from the copy and from the trail, or something else inserted it on the target.

## Step 3: look at the exact record with Logdump

Logdump reads trail files directly. Open the file from the report and go to the RBA:

```text
logdump
OPEN <trail directory>/ea000000042
GHDR ON
DETAIL DATA
POS 123456789
NEXT
```

`GHDR ON` shows the record header: operation type, table, commit timestamp and transaction position. `DETAIL DATA` shows each column's value in hex and ASCII. Now you know the key of the row and what the source tried to do to it.

Other commands that help:

```text
FILTER INCLUDE FILENAME HR.ORDERS     -- only this table
COUNT                                 -- summary of records in the file
SCANFORENDTRANS                       -- jump to the next transaction boundary
```

## Step 4: compare source and target for that key

With the key in hand, ask both databases about it:

```sql
-- source: does the row exist now, and when did it last change?
SELECT ora_rowscn, o.* FROM hr.orders o WHERE order_id = 981234;

-- target
SELECT o.* FROM hr.orders o WHERE order_id = 981234;
```

If you need history, flashback query on the source (`AS OF SCN`) shows the row as it was at the record's commit SCN, as long as undo still covers it. On the target, look for any session that writes to the table other than Replicat: scheduler jobs, triggers, application connections that were supposed to point elsewhere.

This step is where you find the cause. The goal is to answer "why is the target different?", not just "how do I get past this record?".

## Step 5: fix the cause, then the data

- **Instantiation problem:** if many rows are affected, re-instantiate the affected tables correctly rather than patching rows one by one.
- **Second writer:** stop it. Revoke its write access on the target if you can.
- **Mapping problem:** fix the parameter file, restart, and check the tables it affected.
- **One-off missing row:** repair it from the source (with the source values as of the right SCN), then restart Replicat so it applies the change it stopped on.

Skipping the failing transaction is sometimes the right call, but it loses that transaction on the target. Record exactly what it contained first, and repair it afterwards.

## Step 6: from abends to evidence, with an exceptions table

`REPERROR` tells Replicat what to do with database errors, globally or per `MAP`:

| Response | Effect |
|---|---|
| `ABEND` | Roll back the transaction and stop (the default) |
| `DISCARD` | Write the failed record to the discard file and continue |
| `IGNORE` | Continue without a trace |
| `EXCEPTION` | Send the failed record to exceptions processing |
| `RETRYOP [MAXRETRIES n]` | Retry the operation |
| `TRANSABORT [, MAXRETRIES n] [, DELAYSECS n]` | Abort and retry the whole transaction |
| `TRANSDISCARD` / `TRANSEXCEPTION` | Apply the response to the whole transaction |

`IGNORE` and a growing discard file are how targets drift silently. A better pattern is to route expected errors to an **exceptions table**: Replicat keeps running, every failure is recorded with its context, and you review the table every day.

For one table:

```text
REPERROR (DEFAULT, EXCEPTION)
MAP hr.orders, TARGET hr.orders;
MAP hr.orders, TARGET ggadmin.orders_exceptions,
  EXCEPTIONSONLY,
  INSERTALLRECORDS,
  COLMAP (USEDEFAULTS,
          err_time  = @DATENOW(),
          optype    = @GETENV('LASTERR', 'OPTYPE'),
          dberrnum  = @GETENV('LASTERR', 'DBERRNUM'),
          dberrmsg  = @GETENV('LASTERR', 'DBERRMSG'));
```

For wildcarded tables, `MAPEXCEPTION` inside the main `MAP` sends every failure to one exceptions table, which then needs a superset of the columns:

```text
MAP hr.*, TARGET hr.*,
  MAPEXCEPTION (TARGET ggadmin.hr_exceptions,
                INSERTALLRECORDS,
                COLMAP (USEDEFAULTS,
                        optype   = @GETENV('LASTERR', 'OPTYPE'),
                        dberrnum = @GETENV('LASTERR', 'DBERRNUM'),
                        dberrmsg = @GETENV('LASTERR', 'DBERRMSG')));
```

Practical points:

- `EXCEPTIONSONLY` makes the second `MAP` run only for failed operations; `INSERTALLRECORDS` records each failure as an insert.
- Give the exceptions table no primary key or unique index, nullable columns, and extra columns for the error details. Adding the trail sequence number and RBA (`@GETENV('RECORD', 'FILESEQNO')` and `@GETENV('RECORD', 'FILERBA')`) lets you jump straight to the record in Logdump.
- For full rows in the exceptions table, the trail must carry full images: log all columns, or use `LOGALLSUPCOLS`, `NOCOMPRESSDELETES` and `GETUPDATEBEFORES` in the Extract.
- Do not use exception mapping on tables that use automatic conflict resolution; the documentation says the two cannot be combined on the same table.

## A morning checklist

- Any process abended or stopped? (`INFO ALL`)
- New rows in the exceptions tables since yesterday?
- Discard file grown?
- Heartbeat age and lag inside targets? ([Part 7](/blog/goldengate-lag-heartbeat-monitoring/))
- Trail and archive log space comfortable?

## Summary

- Read the report, note the trail sequence number and RBA, and inspect the record with Logdump.
- Most ORA-01403 and ORA-00001 errors come from instantiation gaps, second writers or mapping mistakes.
- Fix the cause before the data, and record anything you skip.
- Route expected errors to exceptions tables, not to `IGNORE` or an unread discard file.

Next, Part 9 covers DDL: replicating schema changes, and keeping the ones you do not want out.

Sources: [Handling processing errors](https://docs.oracle.com/en/middleware/goldengate/core/19.1/admin/handling-processing-errors.html) · [Logdump commands](https://docs.oracle.com/en/middleware/goldengate/core/23/logdump-ref/logdump-commands.html) · [Turning ORA-01403 into evidence (Oracle blog)](https://blogs.oracle.com/dataintegration/turning-ora-01403-into-evidence-diagnosing-goldengate-apply-errors-with-an-exceptions-table)
