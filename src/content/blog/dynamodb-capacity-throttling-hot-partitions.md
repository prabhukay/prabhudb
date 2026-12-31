---
title: 'DynamoDB capacity, throttling and hot partitions: the arithmetic and the fixes'
description: 'Part 3 of Amazon DynamoDB for database engineers. On-demand versus provisioned capacity, read and write unit arithmetic with worked numbers, the per-partition limits behind most throttling, adaptive capacity and write sharding, how boto3 retries throttled calls, and the CloudWatch metrics and Contributor Insights modes that find a hot key.'
pubDate: 2026-12-31
tags: ['dynamodb', 'cloud', 'sql-tuning', 'python']
---

A DynamoDB table does not get slow the way a relational database does. There is no plan to go bad and no buffer cache to warm. What it does instead is refuse requests: the SDK gets a throttling exception, retries it, and the application sees latency that climbs in steps. The question is always the same: which limit did the request hit? It can be the table's capacity, a configured maximum, an account quota, or the throughput of a single partition. The fix is different for each, and the most common one, a hot partition, is not fixed by buying more capacity.

[Part 1](/blog/dynamodb-data-modeling-keys/) explained that a partition key is hashed to a partition, and [Part 2](/blog/dynamodb-single-table-design-gsi/) showed that every GSI has its own partitions and can throttle the table. This part does the capacity arithmetic, then works through finding and fixing throttling.

## Two capacity modes

| | On-demand | Provisioned |
|---|---|---|
| You set | Nothing (optionally a maximum per table or GSI) | Read and write capacity units, or auto scaling bounds |
| You pay for | Each request (read and write request units) | Capacity per hour, used or not |
| Scaling | Automatic; instantly up to double the previous peak | Auto scaling adjusts within your bounds; decreases are rationed |
| Main throttling causes | Growth past double the previous peak within 30 minutes, a configured maximum, the per-table quota, hot partitions | Consumption above provisioned capacity, hot partitions |
| Good fit | New, spiky or unpredictable workloads | Steady, predictable workloads where utilisation can be kept high |

Some numbers from the docs worth knowing:

- New on-demand tables "will be able to sustain up to 4,000 writes per second and 12,000 reads per second". From there, on-demand "instantly accommodates up to double the previous peak traffic", but "throttling can occur if you exceed double your previous peak within 30 minutes." For a planned launch, the docs suggest pre-warming the table or spacing growth over at least 30 minutes before driving more than 100,000 reads per second.
- The default per-table quota is 40,000 read and 40,000 write units in either mode, adjustable. Provisioned tables also share an account quota (80,000 RCU and 80,000 WCU per Region by default); on-demand tables do not.
- You can switch a table from provisioned to on-demand up to four times in a rolling 24 hours, and back to provisioned at any time.
- Provisioned decreases are rationed: four available at the start of each UTC day, one more each hour, up to four at a time.

## Read and write unit arithmetic

The units are the same in both modes; only the billing differs. From the docs:

- **Read:** one strongly consistent read of up to 4 KB is one read unit. Eventually consistent is half a unit, transactional is two. Item size is rounded up to the next 4 KB.
- **Write:** one write of up to 1 KB is one write unit; transactional writes cost two. Item size is rounded up to the next 1 KB.
- **Query** sums the size of all items it reads, then rounds up once. **BatchGetItem** and **BatchWriteItem** round each item separately.
- **UpdateItem** is charged on the larger of the before and after images, even if you change one small attribute.
- Reading an item that does not exist still consumes read capacity, and a write whose condition fails still consumes write capacity.

A small calculator makes the rounding concrete:

```python
import math

def read_units(item_kb, consistency="eventual"):
    units = math.ceil(item_kb / 4)            # round up to the next 4 KB
    return {"eventual": units / 2, "strong": units, "transactional": units * 2}[consistency]

def write_units(item_kb, transactional=False):
    units = math.ceil(item_kb)                # round up to the next 1 KB
    return units * 2 if transactional else units

print("GetItem 3.5 KB eventual    :", read_units(3.5))
print("GetItem 3.5 KB strong      :", read_units(3.5, "strong"))
print("GetItem 10 KB strong       :", read_units(10, "strong"))
print("GetItem 10 KB transactional:", read_units(10, "transactional"))
print("Put 0.5 KB                 :", write_units(0.5))
print("Put 1.6 KB                 :", write_units(1.6))
print("Put 2 KB transactional     :", write_units(2, transactional=True))
print("Query 10 items, 40.8 KB    :", read_units(40.8, "strong"), "strong /",
      read_units(40.8), "eventual")
print("10 separate GetItems 4.08 KB each, strong:", 10 * read_units(4.08, "strong"))

reads = 500 * read_units(6, "strong")      # 500 strong reads/s of 6 KB items
writes = 200 * write_units(1.5)            # 200 writes/s of 1.5 KB items
print(f"Workload: {reads:.0f} RCU and {writes:.0f} WCU before any index writes")
print(f"With one ALL-projection GSI updated on every write: {writes * 2:.0f} WCU")
```

```
GetItem 3.5 KB eventual    : 0.5
GetItem 3.5 KB strong      : 1
GetItem 10 KB strong       : 3
GetItem 10 KB transactional: 6
Put 0.5 KB                 : 1
Put 1.6 KB                 : 2
Put 2 KB transactional     : 4
Query 10 items, 40.8 KB    : 11 strong / 5.5 eventual
10 separate GetItems 4.08 KB each, strong: 20
Workload: 1000 RCU and 400 WCU before any index writes
With one ALL-projection GSI updated on every write: 800 WCU
```

Three lessons are in those numbers. First, rounding punishes items just over a boundary: ten items of 4.08 KB cost 20 units as separate `GetItem` calls and 11 as one `Query`, because the `Query` rounds once. Item collections are a cost tool, not only a modeling tool. Second, a 1.5 KB item costs as much to write as a 2 KB one, so trimming attribute names or moving a rarely read blob out of a hot item can cut the write bill in half. Third, indexes are writes: the GSI line is an approximation (index entries have their own sizes, and a key change costs two index writes) but it is the right order of magnitude for an `ALL` projection.

Do not guess consumption in production; measure it. Every read and write API accepts `ReturnConsumedCapacity` (`TOTAL` or `INDEXES`), and `INDEXES` breaks the total down by table and index:

```python
r = table.query(KeyConditionExpression=Key("pk").eq("CUST#1001"),
                ReturnConsumedCapacity="INDEXES")
print(r["ConsumedCapacity"])
```

Log that for a sample of requests in a load test and you have your capacity model.

## Per-partition limits: why total capacity is not enough

Every partition, of a table or of a GSI, has a ceiling. The docs: throttling "will occur if a single partition receives more than 3000 read operation or more than 1000 write operations" per second, and reads and writes are limited independently. The table's capacity is spread over its partitions, so the question is never only "is the table big enough?" but "is any partition, or any key, getting more than its share?"

DynamoDB softens this in two ways:

- **Burst capacity.** DynamoDB "currently retains up to five minutes (300 seconds) of unused read and write capacity" and spends it on short spikes. It is a cushion, not a plan; the docs do not promise how much is available at any moment.
- **Adaptive capacity.** It "automatically and instantly" raises throughput for partitions that receive more traffic, and can rebalance so that "frequently accessed items don't reside on the same partition". On a table without an LSI it can split an item collection across partitions by sort key, unless the traffic follows a steadily increasing or decreasing sort key.

The limit that adaptive capacity cannot lift is the single item. When traffic concentrates on one primary key, the docs say DynamoDB can deliver "up to the partition maximum of 3,000 RCUs and 1,000 WCUs to that single item's primary key". A counter item updated 2,000 times a second will throttle whatever the table's capacity or mode. So will a partition key value that receives most of the writes, such as a GSI keyed on a low-cardinality status, a "current day" partition key, or a sort key that always appends to the end of one collection.

## Write sharding

The fix for a hot key is to make it several keys. The docs describe two variants. With a random suffix (`2014-07-09.1` to `2014-07-09.200` in their example), writes spread evenly but a point read cannot know which suffix to use. With a calculated suffix, derived from something you will know at read time, point reads stay cheap. In both cases, reading the whole logical partition means one `Query` per shard and a merge.

Here is a calculated-suffix version for an order event log keyed by day, with ten shards:

```python
import zlib
from concurrent.futures import ThreadPoolExecutor
from boto3.dynamodb.conditions import Key

SHARDS = 10

def shard_for(order_id: str) -> int:
    # Stable for a given order id, so a reader can find the item again
    return zlib.crc32(order_id.encode()) % SHARDS

day = "2026-12-31"
with table.batch_writer() as bw:
    for i in range(1000):
        oid = f"O-{i:05d}"
        bw.put_item(Item={"pk": f"DAY#{day}#{shard_for(oid)}",
                          "sk": f"{i * 7 % 86400:05d}#{oid}", "order_id": oid})

# Point read: recompute the shard from the order id
oid = "O-00042"
r = table.query(KeyConditionExpression=Key("pk").eq(f"DAY#{day}#{shard_for(oid)}")
                & Key("sk").eq(f"{42 * 7 % 86400:05d}#{oid}"))
print("Point lookup:", r["Items"][0]["pk"], r["Items"][0]["order_id"])

# Whole day: one Query per shard in parallel, each paged, then merge
def read_shard(n):
    items, kwargs = [], {"KeyConditionExpression": Key("pk").eq(f"DAY#{day}#{n}")}
    while True:
        page = table.query(**kwargs)
        items += page["Items"]
        if "LastEvaluatedKey" not in page:
            return n, items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

with ThreadPoolExecutor(max_workers=SHARDS) as pool:
    results = dict(pool.map(read_shard, range(SHARDS)))
print("Items per shard:", [len(results[n]) for n in range(SHARDS)])
merged = sorted((it for items in results.values() for it in items), key=lambda it: it["sk"])
print("Merged:", len(merged), "items; first", merged[0]["sk"], "last", merged[-1]["sk"])
```

Output from the local run against moto:

```
Point lookup: DAY#2026-12-31#6 O-00042
Items per shard: [100, 88, 114, 112, 95, 120, 101, 85, 90, 95]
Merged: 1000 items; first 00000#O-00000 last 06993#O-00999
```

The distribution is uneven but bounded, which is what you want: no shard gets most of the writes. Pick the shard count from the arithmetic, not by feel. If the logical key must absorb 4,000 writes per second of 1 KB items, it needs at least four shards at 1,000 WCU each, and in practice more to leave headroom. Use `zlib.crc32` or another stable hash, not Python's built-in `hash()`, which is randomised per process for strings.

Sharding moves the cost to readers: one logical read becomes `SHARDS` queries. That is the right trade for write-heavy keys and the wrong one for a key that is read far more than it is written.

## Throttling exceptions and SDK retries

When DynamoDB throttles a request it returns one of a few exceptions, and recent API versions attach `ThrottlingReasons` that say exactly which limit was hit. A reason is built as resource type, operation and limit type: `TableWriteKeyRangeThroughputExceeded` is a hot partition on table writes; `IndexWriteProvisionedThroughputExceeded` is a GSI short of provisioned WCUs.

| Limit type in the reason | Meaning | Usual fix |
|---|---|---|
| `ProvisionedThroughputExceeded` | Above provisioned capacity (provisioned mode) | Raise capacity or auto scaling bounds |
| `KeyRangeThroughputExceeded` | One partition's limit (a hot key) | Fix the key: shard, spread, cache |
| `MaxOnDemandThroughputExceeded` | Above a maximum you configured (on-demand) | Raise the maximum, or accept the cap |
| `AccountLimitExceeded` | The per-table account quota (on-demand) | Request a quota increase |

The SDKs retry throttled calls for you. In current boto3 the default retry mode is `standard`, which retries `ProvisionedThroughputExceededException`, `ThrottlingException` and other transient errors with exponential backoff and jitter; for DynamoDB the default is four attempts in total, the first call included. You can see the retry logic without an AWS account by answering requests from a botocore event hook. This script returns a throttling error for the first N attempts:

```python
import json
import boto3
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import ClientError

class FakeRaw:
    def __init__(self, body): self._body = body
    def stream(self, **kw): yield self._body

def make_hook(throttle_first_n):
    calls = {"n": 0}
    def hook(request, **kwargs):
        calls["n"] += 1
        if calls["n"] <= throttle_first_n:
            body = json.dumps({
                "__type": "com.amazonaws.dynamodb.v20120810#ProvisionedThroughputExceededException",
                "message": "The level of configured provisioned throughput for the table was exceeded.",
                "ThrottlingReasons": [{"reason": "TableWriteProvisionedThroughputExceeded",
                                       "resource": "arn:aws:dynamodb:us-east-1:111122223333:table/shop"}],
            }).encode()
            return AWSResponse(request.url, 400, {}, FakeRaw(body))
        return AWSResponse(request.url, 200, {}, FakeRaw(b"{}"))
    return hook, calls

for label, cfg, n in [
    ("default (standard mode)", Config(), 2),
    ("default (standard mode)", Config(), 5),
    ("total_max_attempts=8", Config(retries={"mode": "standard", "total_max_attempts": 8}), 5),
]:
    c = boto3.client("dynamodb", region_name="us-east-1", config=cfg,
                     aws_access_key_id="x", aws_secret_access_key="x")
    hook, calls = make_hook(n)
    c.meta.events.register("before-send.dynamodb.PutItem", hook)
    try:
        r = c.put_item(TableName="shop", Item={"pk": {"S": "CUST#1001"}, "sk": {"S": "X"}})
        print(f"{label}, {n} throttles: succeeded after {calls['n']} attempts, "
              f"RetryAttempts={r['ResponseMetadata']['RetryAttempts']}")
    except ClientError as e:
        # ProvisionedThroughputExceededException uses ThrottlingReasons;
        # ThrottlingException uses throttlingReasons in the current API model
        reasons = e.response.get("ThrottlingReasons") or e.response.get("throttlingReasons") or []
        print(f"{label}, {n} throttles: gave up after {calls['n']} attempts: "
              f"{e.response['Error']['Code']}, reasons={[x['reason'] for x in reasons]}, "
              f"RetryAttempts={e.response['ResponseMetadata']['RetryAttempts']}")
```

Output with boto3 1.45.11:

```
default (standard mode), 2 throttles: succeeded after 3 attempts, RetryAttempts=2
default (standard mode), 5 throttles: gave up after 4 attempts: ProvisionedThroughputExceededException, reasons=['TableWriteProvisionedThroughputExceeded'], RetryAttempts=3
total_max_attempts=8, 5 throttles: succeeded after 6 attempts, RetryAttempts=5
```

What to take from this:

- **Retries hide throttling from the application until they run out.** The first call succeeded on the third attempt and reported no error; only `RetryAttempts` and the latency show it happened. Log `ResponseMetadata.RetryAttempts` and you will see throttling long before users do.
- **More attempts trade errors for latency.** Raising `total_max_attempts` turned a failure into a success, after much longer backoff. In a request path, a fast failure is often better than a request that waits many seconds.
- **Not everything is retried for you.** `BatchWriteItem` returns throttled items in `UnprocessedItems` instead of raising (`batch_writer()` in boto3 resends them; the low-level client does not), and the SDKs do not retry a `TransactionCanceledException` ([Part 4](/blog/dynamodb-transactions-conditional-writes/)).
- **Retrying a hot key makes it hotter.** If the reason is `KeyRangeThroughputExceeded`, retries add load to the same partition. Fix the key.

## Finding the hot key in production

Start with CloudWatch metrics in the `AWS/DynamoDB` namespace, with the `TableName` dimension, and `GlobalSecondaryIndexName` as well for an index:

| Metric | Tells you |
|---|---|
| `ConsumedReadCapacityUnits`, `ConsumedWriteCapacityUnits` | Overall usage over time |
| `ReadThrottleEvents`, `WriteThrottleEvents` | Throttled events against a table or GSI |
| `ThrottledRequests` | Requests with at least one throttled event; can understate the total |
| `ReadKeyRangeThroughputThrottleEvents`, `WriteKeyRangeThroughputThrottleEvents` | Partition limits: a hot key |
| `ReadMaxOnDemandThroughputThrottleEvents`, `WriteMaxOnDemandThroughputThrottleEvents` | Your configured on-demand maximum |
| `ReadAccountLimitThrottleEvents`, `WriteAccountLimitThrottleEvents` | Account-level quotas |

```bash
aws cloudwatch get-metric-statistics --namespace AWS/DynamoDB \
    --metric-name WriteKeyRangeThroughputThrottleEvents \
    --dimensions Name=TableName,Value=shop Name=GlobalSecondaryIndexName,Value=open_orders \
    --start-time 2026-12-31T00:00:00Z --end-time 2026-12-31T06:00:00Z \
    --period 60 --statistics Sum
```

The cause-specific metrics answer "which limit" without guessing. Key-range throttling with low overall consumption is a hot key; throttle events tracking consumed capacity at the provisioned line is under-provisioning; throttling on a GSI dimension with none on the table is back-pressure from [Part 2](/blog/dynamodb-single-table-design-gsi/).

To name the key, use CloudWatch Contributor Insights for DynamoDB. It has two modes: `ACCESSED_AND_THROTTLED_KEYS` graphs the most accessed and most throttled items, and `THROTTLED_KEYS` processes only throttled requests. The docs suggest the throttled-only mode for leaving it on continuously and the full mode for short investigations:

```bash
aws dynamodb update-contributor-insights --table-name shop \
    --contributor-insights-action ENABLE --contributor-insights-mode THROTTLED_KEYS

aws dynamodb update-contributor-insights --table-name shop --index-name open_orders \
    --contributor-insights-action ENABLE --contributor-insights-mode ACCESSED_AND_THROTTLED_KEYS

aws dynamodb describe-contributor-insights --table-name shop
```

Contributor Insights is enabled per table and per GSI. Its charges appear on the CloudWatch bill: a fixed monthly charge per rule plus a charge per processed event, and in the full mode every item read or written is an event (two when the table has a sort key), so turn the full mode off when the investigation ends. One gap to know: the docs note that write throttling caused by a GSI's insufficient write capacity is not measured in the throttled-keys graph, so for back-pressure rely on the GSI's own metrics.

## Cost-aware choices

- **Start on-demand** when you do not know the traffic. Move a table to provisioned with auto scaling once its traffic is steady and you can keep utilisation high; the per-hour price only wins when capacity is used.
- **Set a maximum on on-demand tables** that a bug or a runaway job could flood. A cap throttles the table instead of surprising the bill.
- **Use eventually consistent reads by default**: half the read cost.
- **Keep hot items small.** Move rarely read large attributes into a separate item or Amazon S3 so that frequent reads and writes stay in few units.
- **Project only what you read.** Every `ALL` projection is another full copy written on every change.
- **Never fix a hot key with capacity.** No amount of table capacity lifts the 1,000 WCU ceiling of one key.

## Summary

- On-demand scales instantly to double the previous peak and charges per request; provisioned charges per hour and needs auto scaling bounds.
- Reads round to 4 KB, writes to 1 KB; `Query` rounds once for all items, so item collections are cheaper than many `GetItem` calls.
- Each partition, and each key, tops out at 3,000 read and 1,000 write units per second, whatever the table's capacity; adaptive capacity cannot lift that for a single item.
- Shard hot write keys with a calculated suffix, and read them back with one `Query` per shard.
- Read `ThrottlingReasons`, `RetryAttempts`, the key-range metrics and Contributor Insights to tell a hot key from an under-provisioned table or an overloaded GSI.

Next, Part 4 makes writes safe under concurrency with condition expressions, optimistic locking and transactions.

Sources: [On-demand capacity mode](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/on-demand-capacity-mode.html) · [Quotas in DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ServiceQuotas.html) · [Read and write operations](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/read-write-operations.html) · [Burst and adaptive capacity](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/burst-adaptive-capacity.html) · [Write sharding](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-partition-key-sharding.html) · [Key range throughput exceeded](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/throttling-key-range-limit-exceeded-mitigation.html) · [ThrottlingReason](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_ThrottlingReason.html) · [CloudWatch throttling metrics](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TroubleshootingThrottling-cloudwatch.html) · [Contributor Insights for DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/contributorinsights_tutorial.html) · [Contributor Insights: how it works](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/contributorinsights_HowItWorks.html) · [update-contributor-insights](https://docs.aws.amazon.com/cli/latest/reference/dynamodb/update-contributor-insights.html) · [Boto3 retries](https://docs.aws.amazon.com/boto3/latest/guide/retries.html)
