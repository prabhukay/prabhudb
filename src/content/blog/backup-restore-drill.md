---
title: 'The backup job succeeded. Can you restore the last order?'
description: 'Restore two SQLite snapshots and investigate a missing third backup. Use an independent receipt to decide which one meets the recovery target.'
pubDate: 2026-12-13
tags: ['dataops', 'observability', 'backup-recovery', 'sqlite']
---

A customer has a receipt for order 102. After a database recovery, support can find order 101. The backup dashboard shows a successful job. Before reopening checkout, what would you ask the on-call engineer to prove?

Here's a small restore drill you can run on a laptop. The recovery target is explicit. At the chosen point, the application had acknowledged two receipts, 101 for $12.00 and 102 for $37.50. In a real exercise, the application team might supply a reconciliation file or a durable event record with those values. In this lab, a separately declared receipt manifest stands in for that record.

## Run the drill

Download the [Python lab](../../labs/backup-restore/backup_restore_lab.py) and run it with Python 3.8 or later and the standard-library sqlite3 module.

```sh
python3 backup_restore_lab.py
```

The script creates a temporary database, commits receipt 101, and saves a snapshot. It commits receipt 102 and saves a second snapshot. A third simulated job points to a file that does not exist. Each available snapshot is opened read-only and restored into its own empty database in memory. The temporary files are removed on exit.

| Backup offered for recovery | Reported job status | Integrity check on restored copy | Receipts recovered | Decision |
| --- | --- | --- | --- | --- |
| Current snapshot | Success | ok | 101 ($12.00), 102 ($37.50) | Meets the stated target |
| Earlier snapshot | Success | ok | 101 ($12.00) | Too early for this target |
| Missing file | Success | Could not run | Unknown | Locate an accessible backup and retry |

The earlier snapshot is the interesting one. SQLite can read it and its internal structures pass inspection. Restoring it still loses an acknowledged order if you reopen checkout at this recovery point. The missing-file case is different again. Until an engineer finds the artifact, the contents are unknown.

## What to verify on the restored copy

```sql
PRAGMA integrity_check;

SELECT receipt_id, amount_cents
FROM receipts
ORDER BY receipt_id;
```

The first statement asks SQLite to check its internal structures. The second supplies the business evidence. Compare both IDs **and amounts** to the independent receipt manifest. If order 102 reappears at $9.99, a row count and a maximum order ID would both look right. The amount comparison catches the error. [SQLite integrity check](https://sqlite.org/pragma.html#pragma_integrity_check) · [SQLite online backup API](https://sqlite.org/backup.html)

To try the wrong-amount case, download the [companion test](../../labs/backup-restore/test_backup_restore_lab.py) to the same folder and run it. The test changes the amount on a copy, keeps both receipt IDs, and verifies that the drill reports a mismatch.

```sh
python3 -m unittest -v test_backup_restore_lab
```

## Turn this into a recovery decision

For the next restore exercise, agree with the application owner on a recovery point and one meaningful transaction you expect to find there. Record which artifact and recovery logs were actually used, when the application check passed, and who confirmed the expected value. Then ask two separate questions. How much acknowledged work is missing? How long did it take before the application could safely serve traffic again?

That distinction matters on a cloud database where retrieving a backup, applying logs, and reconnecting the application all take time. This SQLite drill measures the restored contents of a tiny database. A timed exercise on the target platform is how you verify the service's recovery-time objective.

The same evidence can guide an AI incident assistant. For the stale snapshot, a defensible answer is “Receipt 102 is absent at the requested recovery point. Find a later snapshot or the logs that cover it.” For the missing file, the answer is “Recovery status unknown.” In both cases a human can see which observation supports the next step.
