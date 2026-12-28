---
title: 'Archiver stuck and the recovery area full: ORA-00257 in production'
description: 'Part 5 of Production DB troubleshooting: Oracle. Every session stops at the next log switch when the archiver cannot write. How to confirm it in a minute, free space safely with RMAN instead of rm, find what is really filling the fast recovery area (restore points, standby lag, old backups), and stop it from happening again.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'backup-recovery']
---

This is the hang with the most recognizable symptom. Applications start failing with:

```text
ORA-00257: Archiver error. Connect AS SYSDBA only until resolved.
```

Sessions already connected freeze on their next commit or their next change, and the alert log fills with errors about the archive destination. In a database in `ARCHIVELOG` mode, Oracle will not overwrite an online redo log until it has been archived. When the archiver cannot write, the online logs fill, LGWR cannot switch, and every transaction in the database stops. In RAC, all instances usually archive to the same place, so they all stop within minutes of each other ([Part 3](/blog/oracle-rac-database-hang/)).

The good news: this is one of the few hangs that resolves itself the moment you fix the cause. Free the space and the database carries on with no restart.

## Step 1: confirm in one minute

The session waits tell you before anything else does:

```sql
SELECT event, COUNT(*) AS sessions
FROM   v$session
WHERE  state = 'WAITING' AND wait_class <> 'Idle'
GROUP  BY event
ORDER  BY sessions DESC;
```

`log file switch (archiving needed)` at the top is the signature. Then check the state of the online logs and the archive destinations:

```sql
SELECT group#, thread#, sequence#, status, archived
FROM   v$log
ORDER  BY thread#, sequence#;

SELECT dest_id, dest_name, status, destination, error
FROM   v$archive_dest
WHERE  status <> 'INACTIVE';
```

Every group `ARCHIVED = 'NO'` and a destination in `ERROR` with a message about space confirms it. `ARCHIVE LOG LIST` in SQL*Plus gives a one-screen summary.

The alert log usually shows the reason directly, often with warnings that started long before the hang:

```text
ORA-19815: WARNING: db_recovery_file_dest_size of 536870912000 bytes is 100.00% used, and has 0 remaining bytes available.
ORA-19809: limit exceeded for recovery files
```

ORA-00257 has a second cause worth keeping in mind: a destination marked `MANDATORY` that has failed, such as a standby destination. The `ERROR` column of `V$ARCHIVE_DEST` tells you which one you have.

## Step 2: what is filling the recovery area?

Most production databases archive to the fast recovery area. Look at its limit and what is in it:

```sql
SELECT name,
       ROUND(space_limit       / 1024/1024/1024) AS limit_gb,
       ROUND(space_used        / 1024/1024/1024) AS used_gb,
       ROUND(space_reclaimable / 1024/1024/1024) AS reclaimable_gb,
       number_of_files
FROM   v$recovery_file_dest;

SELECT file_type, percent_space_used, percent_space_reclaimable, number_of_files
FROM   v$recovery_area_usage
ORDER  BY percent_space_used DESC;
```

The second query is the one that explains the incident. Reading it:

- **Archived logs at 90% and nothing reclaimable.** Archived logs are not being backed up, or the deletion policy keeps them (step 4).
- **Flashback logs large.** Flashback Database retention, or a guaranteed restore point that pins them.
- **Backup pieces or image copies large.** Backups to the recovery area that are no longer obsolete under the retention policy, or a one-off backup someone left there.
- **Plenty reclaimable, yet still full.** The recovery area deletes reclaimable files only when it needs space; it should free them by itself. If it does not, check the alert log for errors from that cleanup and treat it as step 3.

Also compare the limit with the real free space underneath it. `DB_RECOVERY_FILE_DEST_SIZE` is a quota, not the disk size: the database can be "100% used" on a disk group with terabytes free, or the disk group can be full while the quota says 60%.

```text
$ asmcmd lsdg          # if the recovery area is in ASM
$ df -h /u03/fra       # if it is on a file system
```

## Step 3: get the database moving

Pick the fastest safe option. In order of preference:

**Raise the quota, if the disk has room.** This takes effect immediately and the archiver resumes within seconds:

```sql
ALTER SYSTEM SET db_recovery_file_dest_size = 800G SCOPE = BOTH SID = '*';
```

**Back up archived logs and delete them.** If you have a backup destination outside the recovery area, such as tape or object storage, this frees space and keeps you recoverable:

```text
RMAN> BACKUP ARCHIVELOG ALL NOT BACKED UP 1 TIMES DELETE INPUT;
```

**Delete logs that are already backed up.** If the logs have already been backed up at least once to tape (`SBT`):

```text
RMAN> DELETE ARCHIVELOG ALL BACKED UP 1 TIMES TO DEVICE TYPE SBT;
```

**Archive somewhere else, temporarily.** If neither is possible right now, point archiving at a different location with space, then move it back once the recovery area is cleaned up. Make sure the new location is backed up, because those logs are needed for recovery.

```sql
ALTER SYSTEM SET log_archive_dest_1 = 'LOCATION=/u05/arch_temp' SCOPE = MEMORY SID = '*';
```

What **not** to do: delete archived log files with `rm` or `asmcmd rm`. The database keeps a record of every archived log in the control file, the space accounting does not know they are gone, and if they were not backed up you have lost the ability to recover past that point. If it has already been done, tell RMAN so the records match reality:

```text
RMAN> CROSSCHECK ARCHIVELOG ALL;
RMAN> DELETE EXPIRED ARCHIVELOG ALL;
```

And before deleting anything in a database with a standby, check that the standby has received and applied those logs. Deleting logs a standby still needs creates a gap that has to be fixed by hand.

## Step 4: the hidden space eaters

Once the database is moving, find out why the space ran out. These are the causes that come up most:

**A forgotten guaranteed restore point.** A guaranteed restore point, often created before an upgrade or a release and never dropped, keeps every flashback log and archived log needed to rewind to it. It grows forever.

```sql
SELECT name, guarantee_flashback_database, time,
       ROUND(storage_size / 1024/1024/1024) AS storage_gb
FROM   v$restore_point;
```

Drop the ones nobody needs: `DROP RESTORE POINT before_release_42;`.

**A standby that has fallen behind.** With the deletion policy `APPLIED ON ALL STANDBY` (or `SHIPPED TO ALL STANDBY`), RMAN will not delete logs a standby has not yet applied. A standby that stopped applying a week ago quietly keeps a week of logs on the primary. Check the standby's apply lag before anything else.

**No archived log backups, or too few.** A redo rate that has grown since the backup schedule was set up means logs pile up between backups. Measure the redo rate:

```sql
SELECT TRUNC(completion_time, 'HH24')                        AS hour,
       ROUND(SUM(blocks * block_size) / 1024/1024/1024, 1)  AS gb_archived
FROM   v$archived_log
WHERE  completion_time > SYSDATE - 2
AND    dest_id = 1
GROUP  BY TRUNC(completion_time, 'HH24')
ORDER  BY hour;
```

A sudden spike usually has a cause worth knowing about: a bulk load, a purge job, an index rebuild, or an application change that updates far more rows than before.

**Retention that does not fit.** A recovery window of 30 days with daily full backups to the recovery area needs far more space than the quota allows. Either the retention policy or the location of the backups has to change.

## Step 5: prevent the next one

- **Alert early.** Alert at 80% of the recovery area and again at 90%, on `V$RECOVERY_FILE_DEST`, not on disk space alone. The ORA-19815 warnings in the alert log are also worth alerting on.
- **Back up archived logs often enough for the busiest hour.** If the busiest hour produces 60 GB and the recovery area has 200 GB free, a backup every few hours is not a luxury.
- **Set an RMAN deletion policy** that matches your setup, for example backed up at least once to tape, and applied on all standbys if you have one:

```text
RMAN> CONFIGURE ARCHIVELOG DELETION POLICY TO APPLIED ON ALL STANDBY BACKED UP 1 TIMES TO DEVICE TYPE SBT;
```

- **Review restore points** after every release, and drop them in the same change ticket that created them.
- **Keep the quota and the disk honest.** The sum of every database's `DB_RECOVERY_FILE_DEST_SIZE` on a shared disk group should not exceed the space it actually has.

## Summary

- ORA-00257 and `log file switch (archiving needed)` mean the archiver cannot write; the database resumes as soon as it can.
- Confirm with `V$LOG`, `V$ARCHIVE_DEST` and the alert log, then see what fills the area with `V$RECOVERY_AREA_USAGE`.
- Free space with a larger quota or RMAN, never with `rm`; crosscheck if someone already did.
- Look for guaranteed restore points, a lagging standby, missing log backups and a grown redo rate.
- Alert at 80% of the recovery area and size log backups for the busiest hour.

Next, Part 6 covers memory errors: ORA-04031 in the shared pool and ORA-04036 when sessions run past the PGA limit.

Sources: [ORA-00257](https://docs.oracle.com/error-help/db/ora-00257/) · [V$RECOVERY_AREA_USAGE](https://docs.oracle.com/en/database/oracle/oracle-database/26/refrn/V-RECOVERY_AREA_USAGE.html) · [V$RECOVERY_FILE_DEST](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/V-RECOVERY_FILE_DEST.html) · [ALTER SYSTEM](https://docs.oracle.com/en/database/oracle/oracle-database/23/sqlrf/ALTER-SYSTEM.html)
