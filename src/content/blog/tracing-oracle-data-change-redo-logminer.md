---
title: 'Tracing an Oracle Data Change with Redo Logs'
description: 'A row changed and nobody knows who did it. An eight-step LogMiner method to find the archives, follow the transaction from change to commit, tie it to a session and program, and record only what the redo actually proves.'
pubDate: 2026-12-18
tags: ['oracle', 'logminer', 'data-integrity']
---

When a row changes unexpectedly, Oracle redo can help identify the transaction and database session behind the change. LogMiner exposes online and archived redo through SQL, so a DBA can investigate the change without replaying it. Start with the table, the row key or `ROWID` if known, and an approximate time or system change number (SCN). [Oracle LogMiner guide](https://docs.oracle.com/en/database/oracle/oracle-database/19/sutil/oracle-logminer-utility.html)

The request usually arrives as a ticket: "order 1042 shows CANCELLED, the customer says they never cancelled it, who did this?" The steps below work for that case and for most others like it on Oracle Database 19c.

## Before you start: what redo can and cannot tell you

Redo exists so the database can recover changes. It is not an audit trail, so check these points first. They decide how much the investigation can return.

- **Archive log mode.** Without it, online redo is overwritten and the evidence is gone.
- **Supplemental logging.** LogMiner needs at least minimal supplemental logging. Check it with `SELECT supplemental_log_data_min FROM v$database;` (`YES` or `IMPLICIT` means it is on). It only affects redo written after it was enabled, so turning it on today does not improve what you get for yesterday.
- **Unlogged work.** A direct-path load into a `NOLOGGING` table writes no row data to redo. LogMiner cannot show a change that was never logged.
- **Privileges.** The mining user needs `EXECUTE_CATALOG_ROLE` and the `LOGMINING` privilege.
- **Where to mine.** If mining on production is a concern, LogMiner can run on another database of the same platform and the same or a later release, given a dictionary from the source. This post assumes you mine on the source.

### A shortcut: try Flashback first

If the change is recent enough that undo still holds it, a Flashback Version Query returns the transaction ID in seconds. Run it in the source PDB:

```sql
SELECT versions_xid, versions_startscn, versions_endscn,
       versions_operation, status
FROM   app.orders
       VERSIONS BETWEEN TIMESTAMP
         SYSTIMESTAMP - INTERVAL '1' DAY AND SYSTIMESTAMP
WHERE  order_id = 1042
ORDER  BY versions_startscn;
```

If it returns the changed version with a `VERSIONS_XID`, you already have the XID and an SCN window for the steps below. If it fails with an undo error, the window is older than your undo retention, and redo is the way forward.

## 1. Define the change you're looking for

Write down the database, source PDB, owner, table, column, and primary key or known historical `ROWID`. Record when the change was observed and what that timestamp represents. A row's last-updated value, a redo record's timestamp, and a commit timestamp can refer to different moments. Start with a window around the event. Use the source time convention when mapping to redo, and prefer SCNs for archive selection once you have them.

A one-paragraph case definition keeps the investigation honest, because it is written before the redo has a chance to suggest an answer:

```text
Database / PDB:  PRODCDB / SALESPDB
Object:          APP.ORDERS, column STATUS
Row:             ORDER_ID 1042 (current ROWID AAAS5xAAMAAAAEbAAF)
Change:          'SHIPPED' -> 'CANCELLED'
Observed:        2026-12-17 18:10 by support; LAST_UPDATED says 15:42
                 (set by the application, server time zone US/Pacific)
Window:          2026-12-17 12:00 to 19:00 US/Pacific
```

If the event is recent, `TIMESTAMP_TO_SCN` turns the window into SCNs. It only covers recent history and raises an error for older times, in which case the archive metadata in the next step gives you the SCN ranges instead.

```sql
SELECT TIMESTAMP_TO_SCN(TIMESTAMP '2026-12-17 12:00:00') AS start_scn,
       TIMESTAMP_TO_SCN(TIMESTAMP '2026-12-17 19:00:00') AS end_scn
FROM   dual;
```

Widen the window on both sides. A transaction can start well before the row changed and commit well after it.

## 2. Identify the archive files and incarnation

Run the following checks from the source `CDB$ROOT` for a multitenant database. Replace the SQL\*Plus substitution variables with the investigation's SCN bounds and resetlogs SCN. If you only have a timestamp, use `FIRST_TIME` and `NEXT_TIME` in `V$ARCHIVED_LOG` to find archives that overlap the window, then record their SCN ranges. [Oracle archived log metadata](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/V-ARCHIVED_LOG.html)

```sql
SELECT name, dbid, resetlogs_change# FROM v$database;

SELECT incarnation#, status, resetlogs_change#, resetlogs_time
FROM v$database_incarnation
ORDER BY resetlogs_time;

SELECT thread#, sequence#, first_change#, next_change#,
       first_time, next_time, status, deleted, name
FROM v$archived_log
WHERE resetlogs_change# = &resetlogs_scn
  AND first_change# <= &end_scn
  AND next_change# > &start_scn
ORDER BY thread#, sequence#, name;
```

On RAC, include all redo threads active in the window. Check the resetlogs SCN on every archive because thread and sequence numbers can repeat after `RESETLOGS`. The resetlogs SCN identifies the branch in the log metadata. Use the corresponding incarnation number for RMAN's `INCARNATION` selector. Allow enough coverage to find the transaction's start and end. [RMAN archive log selection](https://docs.oracle.com/en/database/oracle/oracle-database/19/rcmrf/archivelogRecordSpecifier.html) · [Oracle LogMiner guide](https://docs.oracle.com/en/database/oracle/oracle-database/19/sutil/oracle-logminer-utility.html)

How to read the result:

- **One row per copy, not per log.** With more than one archive destination, the same thread and sequence appear once per destination. That is why the query orders by `name` last. Pick one readable copy of each.
- **Continuity per thread.** Each thread needs an unbroken run of sequence numbers across the window. A missing sequence in one thread is a hole in the evidence for every transaction that touched that instance.
- **`STATUS` and `DELETED`.** `A` means the file is available. `D` (deleted), `X` (expired) or an empty `NAME` means the control file remembers the log but the file is gone from disk, so it has to come from backup.

## 3. Stage and verify the archives

If the files already exist and are readable by the database, use their verified paths. If they exist only in backup, preview the archive restore and use the configured backup channels to extract the files to a separate, Oracle-writable directory. Replace the uppercase placeholders before running the commands. The explicit incarnation selects the historical archives while preserving the current incarnation. [RMAN RESTORE reference](https://docs.oracle.com/en/database/oracle/oracle-database/19/rcmrf/RESTORE.html)

```text
RESTORE ARCHIVELOG SCN BETWEEN START_SCN AND END_SCN
  INCARNATION INC_NUMBER PREVIEW;

RUN {
  SET ARCHIVELOG DESTINATION TO '/path/to/redo_stage';
  RESTORE ARCHIVELOG SCN BETWEEN START_SCN AND END_SCN
    INCARNATION INC_NUMBER;
}
```

Check the restore output and rerun the archive query to get the actual filenames. RMAN can skip a restore when an archive already exists. If it does, verify the existing file's resetlogs SCN and coverage before using that path. Use one copy per thread and sequence in the selected incarnation.

Two practical notes on staging:

- **Compare the preview with Step 2.** Every thread and sequence from the archive query should appear in the preview. A sequence that is in neither the archive destination nor the backups is a gap you will have to report, not one you can mine around.
- **Size the staging directory first.** Multiply the number of logs by their size from `V$ARCHIVED_LOG` (`BLOCKS * BLOCK_SIZE`) before you start. Restoring into the live archive destination, or filling it, creates a second incident.

Keep the final list of file names. It is part of the evidence.

## 4. Start LogMiner and check coverage

Use a fresh SQL\*Plus connection to `CDB$ROOT` with the privileges required to run LogMiner. Use `DICT_FROM_ONLINE_CATALOG` when mining on the source database and the current catalog can resolve the historical object definitions. If dictionary validation fails or the objects changed, use a compatible historical dictionary where one is available. Enter one `ADD_LOGFILE` call per file and keep all subsequent mining queries in this same session. [DBMS_LOGMNR reference](https://docs.oracle.com/en/database/oracle/oracle-database/19/arpls/DBMS_LOGMNR.html)

```sql
BEGIN
  DBMS_LOGMNR.ADD_LOGFILE('/path/to/redo_stage/archive_1.arc',
                        DBMS_LOGMNR.NEW);
  DBMS_LOGMNR.ADD_LOGFILE('/path/to/redo_stage/archive_2.arc',
                        DBMS_LOGMNR.ADDFILE);
  DBMS_LOGMNR.START_LOGMNR(
    OPTIONS => DBMS_LOGMNR.DICT_FROM_ONLINE_CATALOG
  );
END;
/

SELECT thread_id, thread_sqn, low_scn, next_scn, status, filename
FROM v$logmnr_logs
ORDER BY thread_id, thread_sqn;
```

Verify the intended files, threads, and SCN coverage before interpreting query results. A log status of `4` indicates a missing file. `MISSING_SCN` in the contents view indicates a redo gap. Add the relevant archives and restart mining if the gap overlaps the investigation. [LogMiner log status](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/V-LOGMNR_LOGS.html) · [LogMiner result columns](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/V-LOGMNR_CONTENTS.html)

### Choosing the dictionary

Redo stores object numbers and raw column values. The dictionary is what turns them back into `APP.ORDERS` and `STATUS = 'CANCELLED'`.

| Dictionary | Use it when | Limit |
|---|---|---|
| Online catalog (`DICT_FROM_ONLINE_CATALOG`) | The table still exists and its columns have not changed since the event | Reconstructs SQL only for the current version of the table |
| Redo logs (`DICT_FROM_REDO_LOGS`) | A `DBMS_LOGMNR_D.BUILD` with `STORE_IN_REDO_LOGS` ran before your window | You must also add the logs from that build onward; find them with `DICTIONARY_BEGIN = 'YES'` in `V$ARCHIVED_LOG` |
| Flat file | Older setups only | Kept for backward compatibility and not transactionally consistent |

When the online catalog does not match the redo, LogMiner tells you rather than guessing: the object shows as `OBJ# 45522`, columns show as `COL 1`, values as `HEXTORAW(...)`, and `STATUS` is non-zero. A dictionary build scheduled at a quiet time, every night or every week, is cheap insurance for the next investigation.

### Details that save a restart

- `DBMS_LOGMNR.NEW` ends any LogMiner session already open in your connection and starts a new file list. Use it only on the first file.
- `START_LOGMNR` also takes `STARTSCN` and `ENDSCN`. Passing your window keeps each query from reading records you do not need.
- LogMiner options do not carry over between `START_LOGMNR` calls. Pass the dictionary option again every time you restart.
- `CONTINUOUS_MINE` is desupported in 19c. Every file has to be added explicitly, which is also what makes the file list good evidence.
- `V$LOGMNR_LOGS.STATUS` is `0` (will be read), `1` (first to be read), `2` (not needed for the SCN or time range) or `4` (missing log file).

## 5. Find candidate transactions

Search by the source PDB and table, then match the affected row using its key, historical `ROWID`, or reconstructed SQL when available. The case-insensitive filters also catch names that LogMiner reports in lowercase. Keep the first pass broad enough to see records labeled `UNSUPPORTED` and records associated with large objects (LOBs). [LogMiner result columns](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/V-LOGMNR_CONTENTS.html)

```sql
SELECT timestamp, scn, thread#, rbasqn AS archive_seq,
       RAWTOHEX(xid) AS xid_hex, operation, rollback,
       data_obj#, row_id, username, session#, serial#,
       status, info, rs_id, ssn, csf, sql_redo
FROM v$logmnr_contents
WHERE UPPER(src_con_name) = UPPER('&pdb_name')
  AND UPPER(seg_owner) = UPPER('&owner_name')
  AND (UPPER(table_name) = UPPER('&table_name')
       OR UPPER(seg_name) = UPPER('&table_name'));
```

If the search is empty, check the PDB and time or SCN coverage with fewer filters. Inspect `STATUS`, `INFO`, and `DATA_OBJ#` on nearby records. If you have verified historical data object IDs, search those for the table and any relevant partition or LOB segment. Verify current catalog IDs before relying on them for historical redo.

### Keep a copy of the results

Every query against `V$LOGMNR_CONTENTS` reads the registered redo again from the start. On a few gigabytes of archives that adds up quickly. Once the filter returns what you need, copy it into a work table owned by the common user you are mining with, and do the rest of the analysis there:

```sql
CREATE TABLE lm_case_orders_1042 AS
SELECT scn, timestamp, thread#, rbasqn, xid, operation, rollback,
       src_con_name, seg_owner, seg_name, table_name, data_obj#, row_id,
       username, os_username, machine_name, session#, serial#,
       audit_sessionid, client_id, session_info,
       status, info, rs_id, ssn, csf, sql_redo, sql_undo
FROM   v$logmnr_contents
WHERE  UPPER(src_con_name) = 'SALESPDB'
AND    UPPER(seg_owner)    = 'APP'
AND    (UPPER(table_name)  = 'ORDERS' OR UPPER(seg_name) = 'ORDERS');
```

### Matching the row

With only minimal supplemental logging, an `UPDATE` in `SQL_REDO` usually carries the changed columns and the `ROWID`, not the primary key. That makes the `ROWID` the most dependable handle:

```sql
SELECT scn, timestamp, RAWTOHEX(xid) AS xid_hex, operation, sql_redo
FROM   lm_case_orders_1042
WHERE  row_id = 'AAAS5xAAMAAAAEbAAF'
ORDER  BY scn;
```

A `ROWID` taken from the table today is only the historical `ROWID` if the row has not moved. A table shrink, a partition move, or an update that moved the row between partitions all change it. If the `ROWID` finds nothing, search for the new value instead (`sql_redo LIKE '%CANCELLED%'`) and confirm each match with its before value in `SQL_UNDO`.

### When the search comes back empty

| What you see | Likely cause | What to do |
|---|---|---|
| `MISSING_SCN` rows | A file or a whole RAC thread was not registered | Go back to Steps 2 and 4 and add the missing sequence |
| `OBJ# nnnnn` instead of a name, non-zero `STATUS` | The dictionary does not know that object version | Map the `DATA_OBJ#` in the source PDB, including the recycle bin if the table was dropped, or use a redo dictionary |
| `HEXTORAW(...)` column values | The table was altered after the change | Use a redo dictionary, or decode the one value you need by hand |
| `UNSUPPORTED` rows | A data type or feature LogMiner cannot reconstruct | Record the object, row and XID; take the statement from the sources in Step 7 |
| Nothing at all | Wrong window, wrong PDB, or the change was never logged | Recheck the SCNs and `SRC_CON_NAME`; check `UNRECOVERABLE_CHANGE#` in `V$DATAFILE` for unlogged work |

## 6. Trace each candidate through commit or rollback

Use the candidate's `XID_HEX` to read the whole transaction across the loaded archives. Look for the matching row change, its session details, and the `COMMIT` or `ROLLBACK` record. Also check the `ROLLBACK` flag on individual records. A transaction can commit after undoing a particular change. If the outcome record is outside the loaded range, add the adjacent archives. If `CSF = 1`, inspect the next returned fragment to read the complete reconstructed SQL. [LogMiner result columns](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/V-LOGMNR_CONTENTS.html)

```sql
SELECT timestamp, scn, operation, rollback, data_obj#,
       seg_owner, table_name, row_id, username,
       session#, serial#, audit_sessionid, client_id, session_info,
       status, info, rs_id, ssn, csf, sql_redo
FROM v$logmnr_contents
WHERE xid = HEXTORAW('&xid_hex');
```

This query runs against `V$LOGMNR_CONTENTS`, not the work table, on purpose: the transaction may have touched other tables, and those changes are often the best explanation of the one you are chasing. Results come back in SCN order.

Read the output as a story:

- **Start, change, outcome.** You should see a `START` record, the matching change, perhaps other changes, and a `COMMIT` or `ROLLBACK`. The SCN on the `COMMIT` row is the commit SCN, and its timestamp is the closest thing redo has to "when it became true".
- **Neighbours in the same transaction.** An `ORDERS` update next to an insert into a refunds table, or a batch of identical updates to hundreds of orders, tells you whether this was a user action, a workflow or a job.
- **Statements versus rows.** `SQL_REDO` is per row. One `UPDATE ... WHERE status = 'SHIPPED'` that touched 500 rows appears as 500 single-row updates under the same XID.
- **Several candidates.** If more than one transaction changed the row in the window, trace each one. The last committed change before the observation is the one that left the value, but the earlier ones may explain why.

The `COMMITTED_DATA_ONLY` option can group output by transaction and fill `COMMIT_SCN` and `COMMIT_TIMESTAMP` for you. It buffers whole transactions in memory, so on a busy system following the XID yourself is the safer route.

## 7. Correlate the original SQL when needed

`SQL_REDO` is reconstructed from recorded changes. If an operation or data type is unsupported, you may still be able to identify the row, transaction, session, and client program. For the original statement, look for an exact XID match in retained audit or historical ASH data where available. An ASH sample can provide a SQL ID, and retained SQL text or a SQL trace can help identify the statement. Use the session, program, and timestamp to search application logs if database evidence runs out. Short transactions can escape ASH sampling. [LogMiner result columns](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/V-LOGMNR_CONTENTS.html) · [Historical ASH reference](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/DBA_HIST_ACTIVE_SESS_HISTORY.html) · [Unified audit trail reference](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/UNIFIED_AUDIT_TRAIL.html)

### What the session columns tell you

Read these across every record of the transaction, not only the matching change. They are not always filled on every record, and an empty or `UNKNOWN` value means the redo does not say, not that nobody did it.

| Column | What it tells you |
|---|---|
| `USERNAME` | The database user of the transaction |
| `OS_USERNAME`, `MACHINE_NAME` | The client's operating system user and host |
| `SESSION_INFO` | Login user, client info, OS user, machine, terminal and program name in one string |
| `SESSION#`, `SERIAL#` | The database session at the time, which has almost certainly ended since |
| `CLIENT_ID` | The identifier the application set with `DBMS_SESSION.SET_IDENTIFIER`, if it set one |
| `AUDIT_SESSIONID` | The audit session ID, which links to `SESSIONID` in the unified audit trail |

### Exact matches first

Both the unified audit trail and historical ASH store a transaction ID in the same `RAW(8)` form as LogMiner's `XID`, so look for exact matches before searching by time.

If unified auditing covered the statement, the audit record may hold the original SQL text:

```sql
SELECT event_timestamp, dbusername, client_program_name,
       action_name, object_schema, object_name, scn, sql_text
FROM   unified_audit_trail
WHERE  transaction_id = HEXTORAW('&xid_hex')
   OR  sessionid = &audit_sessionid
ORDER  BY event_timestamp;
```

If you are licensed for the Diagnostics Pack and the event is within AWR retention, ASH may have sampled the session while it worked on that transaction:

```sql
SELECT sample_time, session_id, session_serial#, sql_id,
       program, module, machine, client_id
FROM   dba_hist_active_sess_history
WHERE  xid = HEXTORAW('&xid_hex')
ORDER  BY sample_time;
```

With a `SQL_ID` in hand, `DBA_HIST_SQLTEXT` may still hold the statement text. ASH keeps only samples, and AWR keeps only a fraction of those, so a short transaction can leave no trace there. An empty result proves nothing.

### When the database runs out of evidence

A pooled application login such as `APP_USER` narrows the answer to "the application, from this host". `CLIENT_ID`, the program and the exact commit time are what you take to the application's own logs to get from there to a person or a job.

## 8. Record the finding and end the session

Record the source PDB, table and row identifier, XID, change and commit SCNs, and the database user, session, and program where available. Include the column and original SQL only when the evidence supports that level of attribution. A committed transaction on the row is a useful finding even when the exact column change remains unresolved.

```sql
EXEC DBMS_LOGMNR.END_LOGMNR;
```

A short, factual record works best, because the people who read it were not there when you found it:

```text
Object:       SALESPDB / APP.ORDERS, ROWID AAAS5xAAMAAAAEbAAF (ORDER_ID 1042)
Change:       STATUS 'SHIPPED' -> 'CANCELLED'
Transaction:  XID 0A001B00C51F0000, change SCN 98765432101,
              commit SCN 98765432155, committed 2026-12-17 15:42:09
Session:      USERNAME APP_USER, SESSION# 1187, SERIAL# 40213,
              program and machine from SESSION_INFO, CLIENT_ID if set
Same XID:     1 insert into APP.REFUNDS
Redo mined:   thread 1 seq 4810-4816, thread 2 seq 3921-3926,
              incarnation 2 (resetlogs SCN from V$DATABASE)
Dictionary:   online catalog; table unchanged since the event
Original SQL: not found (no audit match, no ASH sample)
```

Keep two kinds of statement apart. "Transaction X committed this change at SCN Y in a session of user U from program P" is what the redo proves. "Developer D ran a bad script" is a conclusion, and it needs audit records, application logs or a conversation to back it.

When the case is closed, delete the staged archive copies, and decide whether the work table is evidence to keep or scratch to drop.

## Checklist

1. Confirm archive log mode, supplemental logging and privileges, and try Flashback if undo still covers the change.
2. Write the case definition: PDB, table, column, row, observed time and what that time means.
3. List the archives for every thread in the window, on the right incarnation.
4. Stage missing archives from backup into their own directory, after a preview.
5. Register every file, start LogMiner with a dictionary that knows the table, and check `V$LOGMNR_LOGS`.
6. Find candidate transactions for the row, and save them to a work table.
7. Follow each candidate XID from `START` to `COMMIT` or `ROLLBACK`.
8. Look for exact XID matches in unified audit and ASH before searching application logs.
9. Record what the redo proves, separately from what you conclude.
10. End LogMiner and clean up the staged files.
