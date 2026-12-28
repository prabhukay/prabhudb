---
title: 'ORA-00600 and ORA-07445 in production: triage, ADRCI and a package for Support'
description: 'Part 10 of Production DB troubleshooting: Oracle. An internal error in the alert log can be harmless noise or the start of an outage. How to judge the impact in minutes, read the incident with ADRCI, check for corruption, look for a known fix, and build the diagnostic package Oracle Support will ask for.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'observability']
---

Sooner or later every production database writes one of these to its alert log:

```text
ORA-00600: internal error code, arguments: [kdsgrp1], [], [], [], [], [], [], [], [], [], [], []
ORA-07445: exception encountered: core dump [kghalo()+611] [SIGSEGV] [ADDR:0x10] [PC:0x1234ABC] [Address not mapped to object] []
```

ORA-00600 means Oracle's own code hit a condition it checks for and should never see. ORA-07445 means a process crashed on an operating system exception, such as a segmentation fault. Both are, by definition, bugs or the result of something unexpected underneath, such as corruption or memory problems. Neither can be "tuned away", but you have a lot of control over how much damage they do and how quickly they get fixed.

## Step 1: what is the impact?

The first question is not what the error means. It is who it hurts.

| What you see | Impact | Urgency |
|---|---|---|
| One user session got the error; the instance is fine | That session's call failed | Find a workaround for that statement; no outage |
| The error repeats for many sessions running the same SQL | One feature of the application is broken | High; look for a workaround now |
| A background process (PMON, SMON, LGWR, DBWn and the like) got the error | Often the instance terminates | Highest; the instance may already be down |
| The error mentions block or row checks after a recovery or crash | Possible corruption | Check for corruption before anything else (step 4) |

The alert log tells you which process raised the error and where its trace and incident files are. Look at the lines around the error:

```text
2026-12-28T02:14:51.118+00:00
Errors in file /u01/app/oracle/diag/rdbms/prod/PROD/trace/PROD_ora_30512.trc  (incident=48213):
ORA-00600: internal error code, arguments: [kdsgrp1], [], [], [], [], [], [], [], [], [], [], []
Incident details in: /u01/app/oracle/diag/rdbms/prod/PROD/incident/incdir_48213/PROD_ora_30512_i48213.trc
```

`_ora_` in the file name means a user's server process. A background process has its name there instead, such as `_smon_` or `_lgwr_`.

## Step 2: read it with ADRCI

Every ORA-00600 and ORA-07445 creates an **incident** in the Automatic Diagnostic Repository (ADR), and incidents with the same error and first argument are grouped into a **problem** with a problem key such as `ORA 600 [kdsgrp1]`. ADRCI is the command-line tool for working with them.

```text
$ adrci
adrci> show homes
adrci> set homepath diag/rdbms/prod/PROD
adrci> show problem
adrci> show incident
adrci> show incident -mode detail -p "incident_id=48213"
```

`show problem` lists each distinct problem with its count and the last time it occurred. A problem that appeared once three months ago is a different situation from one that has occurred 400 times since this morning. Set a single home before running incident and package commands, because packaging does not work with several homes selected at once.

The alert log is also readable from ADRCI, and filtering it is easier than with `grep` across rotated files:

```text
adrci> show alert -tail 100
adrci> show alert -p "MESSAGE_TEXT LIKE '%ORA-00600%'"
```

Open the incident trace file. Near the top you will find the error, the arguments, and the **current SQL statement** if a user process was running one. Further down is the call stack. You do not need to read the stack in detail; the first few function names after the error handling functions, together with the first argument, are what Oracle Support and its search tools match on.

## Step 3: look for a known problem

The first argument of ORA-00600 (`kdsgrp1` above) or the function name in ORA-07445 (`kghalo` above) identifies the area of code. Search My Oracle Support with the error, the first argument and your exact database version and Release Update. My Oracle Support has a lookup tool for ORA-00600 and ORA-07445 errors that takes those inputs. Most internal errors seen in production are known bugs, and the result is usually one of:

- **Fixed in a later Release Update.** Plan the patch; meanwhile, use the documented workaround.
- **A workaround is documented**, often disabling a specific optimizer feature or adding a hint for the affected statement.
- **No match.** Open a service request with the package from step 5.

For a single statement that keeps failing, you can often avoid the bug without touching the application: a SQL patch (`DBMS_SQLDIAG.CREATE_SQL_PATCH`) adds a hint to that one statement, for example to switch off the transformation the bug is in. Do this with the workaround from the bug note, not by guessing at hints.

Avoid changing undocumented parameters (those starting with an underscore) unless Oracle Support tells you to, and record it when they do. They change behavior for the whole instance and are easy to forget.

## Step 4: rule out corruption

Some internal errors are caused by corrupted blocks rather than by a bug in the code path itself, and some report corruption directly. If the error comes with object or block details, or the bug note points to corruption, check before you decide anything else:

```text
RMAN> VALIDATE CHECK LOGICAL DATAFILE 7;
RMAN> VALIDATE CHECK LOGICAL DATABASE;
```

```sql
SELECT file#, block#, blocks, corruption_type
FROM   v$database_block_corruption;
```

`VALIDATE` reads the files and records any corrupt blocks in `V$DATABASE_BLOCK_CORRUPTION` without changing anything. For a single table, `ANALYZE TABLE app.orders VALIDATE STRUCTURE CASCADE ONLINE` checks the table and its indexes against each other. Corrupted blocks change the plan entirely: the fix becomes block media recovery or rebuilding the affected index, and the cause (storage, memory, a past crash) needs investigation in its own right.

## Step 5: package the evidence for Support

ADRCI's Incident Packaging Service collects the incident traces, the alert log, related trace files and configuration into one zip file, correlated with other files from around the same time:

```text
adrci> ips create package problem 3 correlate typical
Created package 7 based on problem id 3, correlation level typical
adrci> ips generate package 7 in /u01/app/oracle/support_packages
```

You can also build a package for a time window, which is useful when several errors occurred together:

```text
adrci> ips create package time '2026-12-28 02:00:00.00 +00:00' to '2026-12-28 02:30:00.00 +00:00'
```

If Autonomous Health Framework is installed, `tfactl diagcollect` gathers the database, ASM, Clusterware and OS logs across every node for the incident window, which is what Support will ask for in RAC or when the instance crashed.

Upload the package with the service request, and say clearly what the impact is, whether it is repeating, what changed recently (patches, parameters, application releases), and what workaround, if any, is in place.

## Step 6: if the instance crashed

When a background process hits an internal error, the instance often terminates. Before restarting:

- Save the alert log section and the incident package first; a restart into the same condition may crash again and add noise.
- If the crash repeats immediately on startup, do not loop restarts. A crash during instance recovery or on opening the database usually points to corruption in redo or undo, which needs Support, not more restarts.
- In RAC, the surviving instances recover the crashed one's work and keep the database open, which buys time to diagnose before restarting it ([Part 2](/blog/oracle-rac-instance-hang/)).

## Housekeeping that prevents surprises

- **Alert on ORA-00600 and ORA-07445 in the alert log**, but group by problem key so a repeating harmless error does not drown the first occurrence of a new one.
- **Keep ADR from filling the disk.** Repeating incidents can produce gigabytes of traces and core dumps. ADR purges by its retention policy, and `adrci> purge` applies it on demand; make sure the file system holding `DIAGNOSTIC_DEST` is monitored.
- **Stay current on Release Updates.** Most internal errors seen in the field are fixed in a later one. A database several Release Updates behind spends its time rediscovering known bugs.

## Summary

- Judge impact first: one session, one feature, a background process, or possible corruption.
- Use ADRCI `show problem` and `show incident` to see how often it happens and where the traces are.
- Search My Oracle Support with the error, its first argument and your exact version; most internal errors are known.
- Rule out corruption with RMAN `VALIDATE` when the error points to blocks or rows.
- Package the evidence with `ips create package` and `ips generate package`, and do not loop restarts after a crash.

This closes the series. Together, the ten parts cover the incidents that take production Oracle databases down most often: hangs on a single instance, one RAC instance and a whole RAC database; locks and deadlocks; the archiver; memory, undo and temp errors; runaway CPU; connection exhaustion; and internal errors.

Sources: [ADRCI: ADR Command Interpreter](https://docs.oracle.com/en/database/oracle/oracle-database/26/sutil/oracle-adr-command-interpreter-adrci.html) · [Diagnosing and resolving problems](https://docs.oracle.com/en/database/oracle/oracle-database/23/admin/diagnosing-and-resolving-problems.html) · [Troubleshooting Oracle RAC](https://docs.oracle.com/en/database/oracle/oracle-database/26/racad/troubleshooting-oracle-rac.html) · [Components of Autonomous Health Framework](https://docs.oracle.com/en/engineered-systems/health-diagnostics/autonomous-health-framework/ahfug/components-ahf.html)
