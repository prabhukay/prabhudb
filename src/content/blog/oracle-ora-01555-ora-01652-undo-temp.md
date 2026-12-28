---
title: 'ORA-01555 and ORA-01652: snapshot too old and running out of temp'
description: 'Part 7 of Production DB troubleshooting: Oracle. Two errors that kill long-running jobs, often hours in. Why ORA-01555 happens and how V$UNDOSTAT tells you whether retention, undo size or the job itself is to blame; and how to find the session filling the temporary tablespace before ORA-01652 stops everyone else.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'sql-tuning']
---

Both of these errors tend to arrive at the worst moment: three hours into the month-end report, or halfway through a data migration. Both have a cause that can be found in a few queries, and both keep recurring until that cause is fixed, because rerunning the job reproduces the conditions.

## ORA-01555: snapshot too old

```text
ORA-01555: snapshot too old: rollback segment number 12 with name "_SYSSMU12_2931874510$" too small
```

Oracle gives every query a consistent view of the data as of the moment it started. If a row changes while the query runs, the query rebuilds the old version from **undo**. ORA-01555 means the query needed undo that has already been overwritten. Despite the wording, the "rollback segment" is rarely too small on its own; the question is why the undo was gone.

There are four usual reasons:

1. **The query ran longer than undo was kept.** `UNDO_RETENTION` (default 900 seconds) is a minimum the database tries to honor, and with automatic undo management it tunes the actual retention above that when space allows.
2. **The undo tablespace was too small for the retention**, so active transactions reused unexpired undo. The `UNDO_RETENTION` reference says it plainly: the parameter is honored only if the undo tablespace has enough space.
3. **Fetch across commit.** A program opens a cursor on a table, loops over it, and updates and commits the same table inside the loop. Its own commits release the undo its cursor needs.
4. **Delayed block cleanout** after a very large change, where a later query has to check old transaction status that has since been overwritten. This is rarer and usually seen after big batch loads.

### Step 1: what does V$UNDOSTAT say?

`V$UNDOSTAT` keeps one row for every 10 minutes over the last four days. It tells you which of the reasons above you have:

```sql
SELECT begin_time, end_time,
       maxquerylen, maxqueryid,
       tuned_undoretention,
       ssolderrcnt, nospaceerrcnt,
       unxpstealcnt,
       undoblks
FROM   v$undostat
WHERE  begin_time > SYSDATE - 1
ORDER  BY begin_time DESC;
```

| Column | What it tells you |
|---|---|
| `MAXQUERYLEN`, `MAXQUERYID` | The longest query in the interval, in seconds, and its SQL ID |
| `TUNED_UNDORETENTION` | How long undo was actually being kept, in seconds |
| `SSOLDERRCNT` | How many ORA-01555 errors occurred |
| `NOSPACEERRCNT` | How many times there was no free undo space at all |
| `UNXPSTEALCNT` | How many times unexpired undo was taken for active transactions |
| `UNDOBLKS` | Undo blocks consumed, for sizing |

How to read it:

- `MAXQUERYLEN` larger than `TUNED_UNDORETENTION` in the interval with the error: the query outlived the retention. Retention needs to be at least as long as the longest query you need to succeed.
- `UNXPSTEALCNT` or `NOSPACEERRCNT` above zero: undo space ran short, and the database gave up retention to keep transactions running. The undo tablespace needs more space.
- Neither, but errors anyway: look at the job's code for fetch across commit.

### Step 2: fix the cause

**Size undo for the retention you need.** A first estimate is the peak undo rate times the retention you want:

```sql
SELECT MAX(undoblks / ((end_time - begin_time) * 86400)) AS peak_undo_blocks_per_sec
FROM   v$undostat;
```

Multiply by the target retention in seconds and the block size, and add headroom. Then set the retention and make sure the tablespace can hold it:

```sql
ALTER SYSTEM SET undo_retention = 10800 SCOPE = BOTH;
ALTER DATABASE DATAFILE '+DATA/PROD/DATAFILE/undotbs1.271.1155' RESIZE 64G;
```

**Guarantee retention only if you mean it.** `ALTER TABLESPACE undotbs1 RETENTION GUARANTEE` makes the database keep unexpired undo even if that means DML fails for lack of undo space. It protects long queries at the cost of making transactions fail instead. Use it when long consistent reads are more important than writes, such as during a migration, and remove it afterwards.

**Fix fetch across commit.** Commit less often, after the loop or in large batches; or select the keys into a collection first and process them, so the driving cursor does not need old versions of rows the loop itself changes.

**Shorten the query.** A report that takes four hours because of a bad plan is a tuning problem first. The [Oracle performance series](/series/oracle-performance/) covers finding where the time goes.

## ORA-01652: unable to extend temp segment

```text
ORA-01652: unable to extend temp segment by 128 in tablespace TEMP
```

Sorts, hash joins, temporary tables and index builds that do not fit in memory spill to the temporary tablespace. When it is full, the session that needed one more extent fails. Unlike ORA-01555, this one can hurt everyone: while one runaway query holds most of TEMP, every other session that needs to sort can fail too.

Check the tablespace name in the message. If it names a permanent tablespace rather than TEMP, it is a different situation: a `CREATE TABLE AS SELECT`, `CREATE INDEX` or `ALTER INDEX REBUILD` building its new segment in that tablespace has run out of room. Add space there.

### Step 1: who is using temp right now?

```sql
SELECT s.sid, s.serial#, s.username, s.program,
       u.sql_id, u.sql_id_tempseg, u.segtype,
       ROUND(u.blocks * t.block_size / 1024/1024/1024, 1) AS temp_gb
FROM   v$tempseg_usage u
JOIN   v$session s ON s.saddr = u.session_addr
JOIN   dba_tablespaces t ON t.tablespace_name = u.tablespace
ORDER  BY u.blocks DESC
FETCH FIRST 10 ROWS ONLY;
```

`SQL_ID` is the statement the session is running now; `SQL_ID_TEMPSEG` is the statement that created the temporary segment, which is the one to look at if they differ. `SEGTYPE` tells you what kind of work: `SORT`, `HASH`, `DATA` (global temporary tables), `INDEX` and so on.

And how full the tablespace is overall:

```sql
SELECT tablespace_name,
       ROUND(tablespace_size / 1024/1024/1024, 1) AS size_gb,
       ROUND(allocated_space / 1024/1024/1024, 1) AS allocated_gb,
       ROUND(free_space      / 1024/1024/1024, 1) AS free_gb
FROM   dba_temp_free_space;
```

### Step 2: after the fact, ask ASH

If the job has already failed, its temp usage is gone from `V$TEMPSEG_USAGE`. ASH records the temp space each sampled session had allocated (Diagnostics Pack required):

```sql
SELECT sql_id, session_id,
       ROUND(MAX(temp_space_allocated) / 1024/1024/1024, 1) AS peak_temp_gb,
       MIN(sample_time) AS first_seen, MAX(sample_time) AS last_seen
FROM   v$active_session_history
WHERE  sample_time > SYSTIMESTAMP - INTERVAL '2' HOUR
AND    temp_space_allocated > 0
GROUP  BY sql_id, session_id
ORDER  BY peak_temp_gb DESC
FETCH FIRST 10 ROWS ONLY;
```

### Step 3: decide and fix

**Right now:** if one statement holds most of TEMP and others are failing, stop it. Cancelling the statement keeps the session; killing the session ends it.

```sql
ALTER SYSTEM CANCEL SQL '845, 20417, 9xk2m4hb1wqpz';
```

**Add space if the workload is legitimate:**

```sql
ALTER TABLESPACE temp ADD TEMPFILE '+DATA' SIZE 32G AUTOEXTEND ON NEXT 1G MAXSIZE 64G;
```

**Fix the statement if it is not.** A query that suddenly needs 200 GB of temp when it used to need 2 GB almost always has a new plan: a hash join or sort on a row source the optimizer badly underestimated, or a missing join condition producing a Cartesian product. Compare the plan with the one it used before ([Part 2 of the performance series](/blog/oracle-performance-investigation/) shows how to read actual against estimated rows). Adding temp space to accommodate a broken plan only moves the failure later.

**Give batch and OLTP separate temp tablespaces.** Assigning the batch users a temporary tablespace of their own (`ALTER USER batch_user TEMPORARY TABLESPACE temp_batch`) stops a runaway report from starving the online application.

## Summary

- ORA-01555 means a query needed undo that was overwritten; `V$UNDOSTAT` tells you whether the query outlived retention, undo space ran short, or neither.
- Size undo from the peak undo rate times the retention you need; use `RETENTION GUARANTEE` only when long reads matter more than writes.
- Fetch across commit causes ORA-01555 by itself; commit outside the driving loop.
- For ORA-01652, find the consumer in `V$TEMPSEG_USAGE` (or ASH afterwards), cancel it if it is hurting others, and fix the plan before adding space.
- Separate temporary tablespaces keep batch jobs from starving the online application.

Next, Part 8 tracks down a session that is burning CPU, from the OS process ID to the SQL and plan.

Sources: [V$UNDOSTAT](https://docs.oracle.com/database/122/REFRN/V-UNDOSTAT.htm) · [UNDO_RETENTION](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/UNDO_RETENTION.html) · [V$TEMPSEG_USAGE](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-TEMPSEG_USAGE.html) · [ALTER SYSTEM](https://docs.oracle.com/en/database/oracle/oracle-database/23/sqlrf/ALTER-SYSTEM.html) · [Licensing information](https://docs.oracle.com/en/database/oracle/oracle-database/26/dblic/Licensing-Information.html)
