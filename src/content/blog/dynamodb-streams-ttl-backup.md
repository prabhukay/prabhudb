---
title: 'DynamoDB Streams, TTL, backups and global tables: change data, expiry and recovery'
description: 'Part 5 of Amazon DynamoDB for database engineers. Reading DynamoDB Streams and what its ordering guarantee really covers, why TTL deletion is not instant, point-in-time recovery and on-demand backups that always restore to a new table, full and incremental exports to Amazon S3, and how global tables resolve conflicting writes.'
pubDate: 2026-12-31
tags: ['dynamodb', 'cloud', 'backup-recovery', 'python']
---

The questions a DBA asks about any database do not change with the engine. How do downstream systems learn about changes? How does old data go away? What do we restore from, to which point, and how long does it take? What happens when two Regions accept a write to the same record? DynamoDB answers each one with a managed feature, and each feature has one behaviour that catches people who assume relational semantics: a stream that is ordered per item but not per table, an expiry that can lag by days, a restore that never overwrites the table, and replication where the last writer silently wins.

[Part 4](/blog/dynamodb-transactions-conditional-writes/) ended with the warning that stream consumers do not see transactions atomically. This part starts there, with Streams, then covers TTL, backups, exports and global tables. The examples use a `sessions` table with a stream and TTL enabled.

## DynamoDB Streams

A stream is a time-ordered log of item-level changes. Every create, update and delete writes a stream record with the item's key, and, depending on the view type, its before and after images:

| `StreamViewType` | Record contains | Use it for |
|---|---|---|
| `KEYS_ONLY` | Key attributes only | Triggers that re-read the item anyway |
| `NEW_IMAGE` | The item after the change | Replicating current state to a search index or cache |
| `OLD_IMAGE` | The item before the change | Archiving what was deleted |
| `NEW_AND_OLD_IMAGES` | Both | Audit trails and change detection (which attribute changed) |

The view type cannot be edited later. To change it you disable the stream and create a new one, and consumers must move to the new stream ARN. Choose `NEW_AND_OLD_IMAGES` unless you have a reason not to; it is the only type that lets a consumer compute a diff.

The guarantees, from the docs:

- **Retention is 24 hours.** Records older than that "are susceptible to trimming (removal) at any moment." A consumer that is down for a day loses data, and there is no way to extend retention. After you disable a stream, its data stays readable for 24 hours.
- **Each stream record appears exactly once.**
- **Order is per item, not per table.** Records for one primary key appear "in the same sequence as the actual modifications to the item". The docs are explicit that this is "not across an entire partition". Two different items can arrive in either order.
- **Records are grouped into shards** that are created, split and closed automatically. A shard should have at most two readers at once (one for global tables); more can be throttled.

Here is a stream read end to end. The setup creates the table with a stream and TTL, then writes, updates and deletes:

```python
import time
import boto3
from botocore.exceptions import ClientError

client = boto3.client("dynamodb", region_name="us-east-1")
streams = boto3.client("dynamodbstreams", region_name="us-east-1")

client.create_table(
    TableName="sessions", BillingMode="PAY_PER_REQUEST",
    KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
    AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
    StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_AND_OLD_IMAGES"},
)
client.update_time_to_live(TableName="sessions",
    TimeToLiveSpecification={"Enabled": True, "AttributeName": "expires_at"})

now = int(time.time())
t = boto3.resource("dynamodb", region_name="us-east-1").Table("sessions")
t.put_item(Item={"pk": "S#1", "user": "asha", "expires_at": now + 3600})
t.update_item(Key={"pk": "S#1"}, UpdateExpression="SET #u = :u",
              ExpressionAttributeNames={"#u": "user"}, ExpressionAttributeValues={":u": "asha.r"})
t.put_item(Item={"pk": "S#2", "user": "ben", "expires_at": now - 60})   # already expired
t.delete_item(Key={"pk": "S#1"})
```

Reading it means walking every shard from its oldest record (`TRIM_HORIZON`):

```python
stream_arn = client.describe_table(TableName="sessions")["Table"]["LatestStreamArn"]
desc = streams.describe_stream(StreamArn=stream_arn)["StreamDescription"]
print("View type:", desc["StreamViewType"], "| shards:", len(desc["Shards"]))
for shard in desc["Shards"]:
    it = streams.get_shard_iterator(StreamArn=stream_arn, ShardId=shard["ShardId"],
                                    ShardIteratorType="TRIM_HORIZON")["ShardIterator"]
    for rec in streams.get_records(ShardIterator=it)["Records"]:
        d = rec["dynamodb"]
        old = d.get("OldImage", {}).get("user", {}).get("S")
        new = d.get("NewImage", {}).get("user", {}).get("S")
        print(f"  {rec['eventName']:<7} key={d['Keys']['pk']['S']} old={old} new={new}")
```

Output from the local run against moto:

```
View type: NEW_AND_OLD_IMAGES | shards: 1
  INSERT  key=S#1 old=None new=asha
  MODIFY  key=S#1 old=asha new=asha.r
  INSERT  key=S#2 old=None new=ben
  REMOVE  key=S#1 old=asha.r new=None
```

The three records for `S#1` arrive in the order they happened, each with the images that show what changed. On a real table with many shards, a production consumer also follows `NextShardIterator`, handles shards splitting into children, and checkpoints its position. That is a lot of code to get right, which is why most teams use an AWS Lambda event source mapping instead: per the docs, Lambda reads each shard in sequence-number order, processes parent shards before children, and can raise `ParallelizationFactor` (up to 10) while still keeping each item's changes in order.

Design consumers for the guarantees you actually have. Make them idempotent (a retry after a crash can deliver a record to your code again even though it appears once in the stream). Never assume that two items, or the items of one transaction, arrive together or in order. Alarm on consumer lag well inside 24 hours.

## TTL: expiry is not deletion

Time to Live deletes items whose expiry time has passed. The expiry attribute must be a Number holding Unix epoch seconds; an attribute of any other type is ignored. Two facts change how you use it:

- **Deletion is not instant.** The docs: DynamoDB "automatically deletes expired items within a few days of their expiration time". Until then, expired items are still in the table and still returned by reads.
- **It costs no write capacity** in the Region where the item expires. In a global table, the replicated deletes do consume write capacity in each other Region.

So every read that must not see expired data has to filter it, which the docs recommend for `Scan` and `Query`:

```python
r = t.scan(FilterExpression="attribute_not_exists(expires_at) OR expires_at > :now",
           ExpressionAttributeValues={":now": now})
print("Live sessions:", [i["pk"] for i in r["Items"]], "| items stored:", t.scan()["Count"])
```

```
Live sessions: [] | items stored: 1
```

`S#2` expired a minute before it was written and is still stored; the filter hides it. A `GetItem` cannot take a filter expression, so check `expires_at` in code after the read. Until the item is actually deleted you can still update it, and setting a future expiry or removing the attribute rescues it.

TTL deletions also appear in the stream, as service deletions rather than user deletes. The record's `userIdentity` has `type` `Service` and `principalId` `dynamodb.amazonaws.com`. That lets an archiver keep only expired items, for example with a Lambda event filter on those two fields, and write them to Amazon S3 before they are gone for good. TTL deletes are removed from GSIs and LSIs like other deletes.

Two operational limits: `UpdateTimeToLive` accepts one enable or disable request per table per hour, and the change can take up to an hour to process. Pick the attribute name carefully the first time.

```bash
aws dynamodb update-time-to-live --table-name sessions \
    --time-to-live-specification "Enabled=true,AttributeName=expires_at"
aws dynamodb describe-time-to-live --table-name sessions
```

## Point-in-time recovery and on-demand backups

DynamoDB has two native backup mechanisms, and both restore only to a new table:

| | Point-in-time recovery (PITR) | On-demand backup |
|---|---|---|
| What it is | Continuous backups, per-second granularity | A full snapshot you request |
| Restore to | Any second from `EarliestRestorableDateTime` to `LatestRestorableDateTime` (typically five minutes ago) | The moment of the backup |
| Retention | Recovery period of 1 to 35 days, default 35 | You manage it; AWS Backup can expire backups for you |
| Effect on the table | None on throughput | Does not consume provisioned throughput |
| Typical use | Recover from a bad deploy or an accidental delete | Release checkpoints, long-term and compliance copies |

Things that matter when you depend on them:

- **Shortening the recovery period does not lower the price**, which is based on table and LSI size. It just loses restore points.
- **Disabling and re-enabling PITR resets the window.** After re-enabling, only `LatestRestorableDateTime` is available, so do not toggle it casually.
- **Deleting a table with PITR enabled** makes DynamoDB keep a system backup for 35 days at no extra cost.
- **Restores can go to another Region**, and on a global table each replica has its own PITR; a restore produces an independent table, not a replica.
- **AWS Backup** is the second way to manage on-demand backups, adding schedules, expiry and tag-based access control, which native DynamoDB backups do not support.

Enable PITR, take a backup, and restore both ways:

```python
client.update_continuous_backups(TableName="sessions",
    PointInTimeRecoverySpecification={"PointInTimeRecoveryEnabled": True,
                                      "RecoveryPeriodInDays": 35})
pitr = client.describe_continuous_backups(TableName="sessions")["ContinuousBackupsDescription"]
print("PITR:", pitr["PointInTimeRecoveryDescription"]["PointInTimeRecoveryStatus"])

backup_arn = client.create_backup(TableName="sessions",
                                  BackupName="sessions-2026-12-31")["BackupDetails"]["BackupArn"]

client.restore_table_from_backup(TargetTableName="sessions_restored", BackupArn=backup_arn)
client.restore_table_to_point_in_time(SourceTableName="sessions",
                                      TargetTableName="sessions_pitr",
                                      UseLatestRestorableTime=True)
for name in ("sessions_restored", "sessions_pitr"):
    client.get_waiter("table_exists").wait(TableName=name)
    print(name, "items:", client.scan(TableName=name, Select="COUNT")["Count"])

try:
    client.restore_table_from_backup(TargetTableName="sessions", BackupArn=backup_arn)
except ClientError as e:
    print("Restore over the live table:", e.response["Error"]["Code"])
```

```
PITR: ENABLED
sessions_restored items: 1
sessions_pitr items: 1
Restore over the live table: TableAlreadyExistsException
```

The last line is the behaviour to plan around: "You can't overwrite an existing table during a restore operation." Recovery is always restore to a new name, then one of two moves: repoint the application to the restored table, or copy the damaged items back from it into the live table. Decide which before the incident. Repointing is fast but changes the table name, ARN and stream; copying back keeps the name but is a data migration under pressure.

A restored table also does not come back complete. The docs list what you must set up manually on it: auto scaling policies, IAM policies, CloudWatch metrics and alarms, tags, stream settings, TTL settings, deletion protection and PITR settings. Secondary indexes, billing mode, provisioned capacity and encryption are restored, and you can override them, including excluding indexes to make the restore faster. Keep the missing settings in infrastructure code so a restored table can be brought to the same configuration in minutes. The CLI form of a point-in-time restore:

```bash
aws dynamodb restore-table-to-point-in-time \
    --source-table-name sessions \
    --target-table-name sessions_before_bad_deploy \
    --restore-date-time 2026-12-31T09:41:00Z
```

Restore time depends on table size and partition count, and AWS gives no fixed figure. The docs recommend documenting average restore times as part of disaster recovery planning, which means rehearsing. The same discipline as a [relational restore drill](/blog/backup-restore-drill/) applies: restore regularly, time it, and verify that a known recent item is present, not only that the job succeeded.

## Export to Amazon S3

For analytics, migrations and audits, export the table to S3 instead of scanning it. Exports require PITR, run asynchronously from the continuous backups, "don't consume read capacity units (RCUs) and have no impact on table performance and availability." Two kinds:

- **Full export:** a snapshot of the whole table at any point in the PITR window.
- **Incremental export:** only the items changed, updated or deleted in a period of 15 minutes to 24 hours (start inclusive, end exclusive), with either new images only or new and old images. Billed on data processed, with a 10 MB minimum.

Formats are DynamoDB JSON or Amazon Ion.

```python
from datetime import datetime, timedelta, timezone

table_arn = client.describe_table(TableName="sessions")["Table"]["TableArn"]
client.export_table_to_point_in_time(          # full export; add ExportTime for a past point
    TableArn=table_arn, S3Bucket="ddb-exports-demo", S3Prefix="sessions/full",
    ExportFormat="DYNAMODB_JSON")

end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
client.export_table_to_point_in_time(          # changes in the last full hour only
    TableArn=table_arn, S3Bucket="ddb-exports-demo", S3Prefix="sessions/incr",
    ExportFormat="DYNAMODB_JSON", ExportType="INCREMENTAL_EXPORT",
    IncrementalExportSpecification={"ExportFromTime": end - timedelta(hours=1),
                                    "ExportToTime": end,
                                    "ExportViewType": "NEW_AND_OLD_IMAGES"})
```

Poll `describe_export` (or `aws dynamodb describe-export --export-arn ...`) for completion. The docs say there is no SLA on export completion time and warn against workflows that assume one. A full export followed by a chain of incremental exports gives you a change feed that, unlike a stream, is not limited to 24 hours; it is limited by the PITR window instead.

## Global tables: replication and conflicts

A global table is a set of replica tables in several Regions, all writable. Use the current version (2019.11.21) for anything new. There are two consistency modes:

- **Multi-Region eventual consistency (MREC)**, the default. Writes are replicated asynchronously, "typically within a second or less".
- **Multi-Region strong consistency (MRSC).** A write is replicated to at least one other Region before it returns, and strongly consistent reads in any Region return the latest version. It uses three Regions (three replicas, or two replicas and a witness).

In MREC, the conflict rule is short and has big consequences: "If the same item is changed concurrently in different Regions, DynamoDB resolves the conflict using the item version with the latest internal timestamp (last writer wins). Conflict resolution applies to the entire item, not to individual attributes." So:

- **A concurrent update in another Region can silently discard yours.** If Region A sets `email` and Region B sets `phone` on the same item at the same moment, one whole item version wins and one change is lost. There is no merge and no conflict log.
- **Conditions are evaluated locally.** The docs say conditional writes "evaluate their conditions against the local version of the item", so optimistic locking from [Part 4](/blog/dynamodb-transactions-conditional-writes/) does not protect against a writer in another Region.
- **Transactions are atomic only in their own Region.** Another Region can briefly see part of a transaction while replication catches up.
- **Strongly consistent reads** in MREC return the latest version in the Region you read from, which may not include a write just accepted elsewhere.

The usual design answer is to give each item a home Region: route all writes for a customer to one Region, and use the others for reads and failover. Where several Regions must write the same items, MRSC is the option that closes the gap. Monitor the `ReplicationLatency` metric per Region pair; the docs note that your recovery point for a Region failover depends on it, since writes not yet replicated may be missing from the destination.

Two more details: on MREC replicas, streams are enabled by default and cannot be disabled, and replication and replicated TTL deletes consume write capacity in every Region, so a provisioned replica sized only for local traffic can throttle.

## Summary

- Streams keep 24 hours of item-level changes, each record once, ordered per item only; consumers must be idempotent and must not assume cross-item order.
- TTL needs a Number of epoch seconds and deletes within days, not seconds; filter expired items in every read, and spot TTL deletes in the stream by their `Service` identity.
- PITR (1 to 35 days, to the second) and on-demand backups always restore to a new table, without streams, TTL, alarms, tags or auto scaling; rehearse and time the restore.
- Exports to S3 need PITR, consume no read capacity, and come as full or incremental (15 minutes to 24 hours) files.
- MREC global tables resolve conflicts by last writer wins on the whole item, with conditions and transactions local to one Region; give items a home Region or use MRSC.

That completes the series: model keys from access patterns, index deliberately, do the capacity arithmetic, make writes conditional, and plan the change feed and the restore before you need them.

Sources: [Change data capture with DynamoDB Streams](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Streams.html) · [Time to Live](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html) · [Streams and TTL](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/time-to-live-ttl-streams.html) · [Point-in-time backups](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Point-in-time-recovery.html) · [Enable point-in-time recovery](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/PointInTimeRecovery_Howitworks.html) · [Backup and restore](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Backup-and-Restore.html) · [On-demand backup and restore: how it works](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CreateBackup.html) · [restore-table-to-point-in-time](https://docs.aws.amazon.com/cli/latest/reference/dynamodb/restore-table-to-point-in-time.html) · [Requesting a table export](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/S3DataExport_Requesting.html) · [Export to S3: how it works](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/S3DataExport.HowItWorks.html) · [How global tables work](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/V2globaltables_HowItWorks.html) · [Multi-Region eventual consistency](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/global-tables-mrec.html) · [Read consistency](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.ReadConsistency.html) · [Quotas in DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ServiceQuotas.html)
