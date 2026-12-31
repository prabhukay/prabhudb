---
title: 'DynamoDB secondary indexes and single-table design: GSIs, LSIs, sparse and overloaded indexes'
description: 'Part 2 of Amazon DynamoDB for database engineers. Global and local secondary indexes, what to project into them, sparse and overloaded indexes, and when one table beats several. Also the two GSI behaviours that surprise relational DBAs: reads are always eventually consistent, and a GSI short of write capacity throttles writes to its base table.'
pubDate: 2026-12-31
tags: ['dynamodb', 'cloud', 'python']
---

In a relational database, an index is a tuning object. You add it when a query is slow, the optimizer starts using it, and no application code changes. A DynamoDB secondary index is closer to a second table that DynamoDB keeps in step for you. The application queries it by name, it has its own key, it holds only the attributes you choose, and on a busy table it can be the thing that throttles your writes.

[Part 1](/blog/dynamodb-data-modeling-keys/) designed a `shop` table keyed on customer, which served the customer-centred access patterns. Two patterns were left over: get an order by order id alone, and find all pending orders. This part serves them with secondary indexes, and then looks at what that design costs.

## Global and local secondary indexes

DynamoDB has two kinds of secondary index, and they differ in almost every property that matters:

| | Global secondary index (GSI) | Local secondary index (LSI) |
|---|---|---|
| Key | Any partition key and optional sort key | Same partition key as the table, different sort key |
| When created | Any time, with `UpdateTable` | Only when the table is created |
| How many | Default quota of 20 per table (adjustable) | Up to 5 per table |
| Read consistency | Eventually consistent only | Eventually or strongly consistent |
| Throughput | Separate from the table (its own capacity) | Part of the table's workload |
| Key uniqueness | Index key values need not be unique | Same |
| Side effect | Can throttle base table writes (below) | Caps each item collection at 10 GB |

The practical rule: use a GSI by default. An LSI fits only when you need a second sort order inside the same item collection and need strongly consistent reads on it, and you accept two lasting constraints. It must exist from table creation, and, as the docs put it, "the maximum size of any item collection for a table which has one or more local secondary indexes is 10 GB." Past that, writes that grow the collection can fail with `ItemCollectionSizeLimitExceededException`. A third, quieter constraint from the adaptive capacity docs: DynamoDB will not split an item collection across partitions when the table has an LSI, which matters for hot keys ([Part 3](/blog/dynamodb-capacity-throttling-hot-partitions/)).

GSI key attributes must be top-level String, Number or Binary attributes. GSIs also support multi-attribute keys: up to four attributes in the partition key and four in the sort key, queried with equality on all partition key attributes and left to right on the sort key attributes. That can save you from building synthetic concatenated keys for a new index on an existing table.

## Projections: what the index holds

Each index stores the table's key attributes, the index's key attributes, and whatever you project:

| Projection | Index holds | Trade-off |
|---|---|---|
| `KEYS_ONLY` | Table keys and index keys | Smallest index; anything else needs a second read of the table |
| `INCLUDE` | Keys plus the non-key attributes you list | Sized to the access pattern |
| `ALL` | Every attribute | Largest index; every write to the item may update it |

Projection is a cost decision on both sides. A query on a GSI cannot fetch attributes that are not projected, so a `KEYS_ONLY` GSI that is always followed by `GetItem` on the table costs a second read every time. An `ALL` projection avoids that, but every index entry is as large as the item, so index writes and storage grow with it. For LSIs, DynamoDB fetches non-projected attributes from the table automatically, "but at a greater latency and with higher provisioned throughput costs". There is also a table-wide cap: up to 100 attributes in total across all `INCLUDE` projections.

Choose `INCLUDE` with the attributes the access pattern displays. Revisit the list when the screen changes, because a projection cannot be altered in place; you create a new index and drop the old one.

## Adding the indexes to the shop table

Here is the table from Part 1 with two GSIs and one LSI:

```python
import boto3
from boto3.dynamodb.conditions import Key

client = boto3.client("dynamodb", region_name="us-east-1")
client.create_table(
    TableName="shop",
    BillingMode="PAY_PER_REQUEST",
    AttributeDefinitions=[
        {"AttributeName": "pk", "AttributeType": "S"},
        {"AttributeName": "sk", "AttributeType": "S"},
        {"AttributeName": "gsi1pk", "AttributeType": "S"},
        {"AttributeName": "gsi1sk", "AttributeType": "S"},
        {"AttributeName": "open_status", "AttributeType": "S"},
        {"AttributeName": "total", "AttributeType": "N"},
    ],
    KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
               {"AttributeName": "sk", "KeyType": "RANGE"}],
    GlobalSecondaryIndexes=[
        {   # overloaded: each item type puts its own lookup key in gsi1pk
            "IndexName": "gsi1",
            "KeySchema": [{"AttributeName": "gsi1pk", "KeyType": "HASH"},
                          {"AttributeName": "gsi1sk", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"},
        },
        {   # sparse: only items that carry open_status appear
            "IndexName": "open_orders",
            "KeySchema": [{"AttributeName": "open_status", "KeyType": "HASH"},
                          {"AttributeName": "sk", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "INCLUDE",
                           "NonKeyAttributes": ["order_id", "total"]},
        },
    ],
    LocalSecondaryIndexes=[
        {   # same partition key, a second sort order: orders by value
            "IndexName": "by_total",
            "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"},
                          {"AttributeName": "total", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "KEYS_ONLY"},
        },
    ],
)
table = boto3.resource("dynamodb", region_name="us-east-1").Table("shop")
```

`AttributeDefinitions` lists only key attributes, of the table and of its indexes. Everything else stays schemaless.

The items now carry index keys. A profile puts its email in `gsi1pk`; an order puts its order id there; an order that is not yet shipped also gets `open_status`:

```python
items = [
    {"pk": "CUST#1001", "sk": "PROFILE", "name": "Asha Rao",
     "gsi1pk": "EMAIL#asha@example.com", "gsi1sk": "CUST#1001"},
    {"pk": "CUST#2002", "sk": "PROFILE", "name": "Ben Ortiz",
     "gsi1pk": "EMAIL#ben@example.com", "gsi1sk": "CUST#2002"},
]
orders = [("CUST#1001", "2026-11-02", "O-501", 120, None),
          ("CUST#1001", "2026-12-10", "O-733", 45, None),
          ("CUST#1001", "2026-12-28", "O-910", 310, "OPEN"),
          ("CUST#2002", "2026-12-30", "O-955", 80, "OPEN")]
for cust, date, oid, total, open_status in orders:
    it = {"pk": cust, "sk": f"ORDER#{date}#{oid}", "order_id": oid, "total": total,
          "gsi1pk": f"ORDER#{oid}", "gsi1sk": cust}
    if open_status:
        it["open_status"] = open_status
    items.append(it)
with table.batch_writer() as bw:
    for it in items:
        bw.put_item(Item=it)

r = table.query(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq("EMAIL#ben@example.com"))
print("By email:", [(i["pk"], i["name"]) for i in r["Items"]])

r = table.query(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq("ORDER#O-733"))
print("By order id:", [(i["pk"], i["sk"]) for i in r["Items"]])

r = table.query(IndexName="open_orders", KeyConditionExpression=Key("open_status").eq("OPEN"))
print("Open orders:", [(i["order_id"], i["total"], sorted(i.keys())) for i in r["Items"]])

table.update_item(Key={"pk": "CUST#1001", "sk": "ORDER#2026-12-28#O-910"},
                  UpdateExpression="REMOVE open_status")
r = table.query(IndexName="open_orders", KeyConditionExpression=Key("open_status").eq("OPEN"))
print("Open orders after closing O-910:", [i["order_id"] for i in r["Items"]])

r = table.query(IndexName="by_total", KeyConditionExpression=Key("pk").eq("CUST#1001"),
                ScanIndexForward=False, ConsistentRead=True)
print("LSI by total:", [(int(i["total"]), i["sk"]) for i in r["Items"]])
```

Output from the local run against moto:

```
By email: [('CUST#2002', 'Ben Ortiz')]
By order id: [('CUST#1001', 'ORDER#2026-12-10#O-733')]
Open orders: [('O-910', Decimal('310'), ['open_status', 'order_id', 'pk', 'sk', 'total']), ('O-955', Decimal('80'), ['open_status', 'order_id', 'pk', 'sk', 'total'])]
Open orders after closing O-910: ['O-955']
LSI by total: [(310, 'ORDER#2026-12-28#O-910'), (120, 'ORDER#2026-11-02#O-501'), (45, 'ORDER#2026-12-10#O-733')]
```

Read the open orders line closely. The index returned exactly the attributes described above: the table keys (`pk`, `sk`), the index key (`open_status`) and the two `INCLUDE` attributes. The customer name is not there, and asking for it would mean a second read of the table.

## Sparse indexes

DynamoDB writes an index entry "only if the index key attributes are present in the item". An index where only some items appear is a sparse index, and it is one of the most useful patterns in DynamoDB. The `open_orders` index holds only unshipped orders: closing an order is a `REMOVE open_status`, and the order leaves the index, as the output shows.

The relational equivalent is a partial index (`WHERE status = 'OPEN'`), and the benefit is the same: a back-office job that lists open orders reads a small index instead of scanning every order ever placed. Because fewer items are written to it, a sparse GSI also needs less write capacity than the table.

One warning about this particular design. Every open order has the same index partition key value, `OPEN`. That is one partition key, and partition throughput limits apply to GSIs as well as tables. The throttling docs give the example directly: if 80% of items have `status = "ACTIVE"`, a status-based GSI becomes a severe hot partition. While open orders are a small, slow-moving set this is fine. If thousands of orders open and close each second, spread the key (`OPEN#0` to `OPEN#9`, the write sharding technique in [Part 3](/blog/dynamodb-capacity-throttling-hot-partitions/)) and query each shard.

## Overloaded indexes

`gsi1` serves two unrelated access patterns, customer by email and order by order id, because each item type writes a different kind of value into `gsi1pk`. This is index overloading. The docs describe it as indexing "across far more than 20 data fields" with a small number of GSIs, because "the same attribute in different items can contain entirely different kinds of information."

Prefixes keep the key spaces apart (`EMAIL#` and `ORDER#` never collide), and generic attribute names (`gsi1pk`, `gsi1sk`) signal that the meaning depends on the item type. The cost is readability: someone new to the table cannot tell what `gsi1` is for without the access pattern list. Keep that list next to the table definition, in the repository, with one line per pattern naming the index and key format it uses.

## Single-table or multi-table

The `shop` table now stores customers and orders in one table. That is single-table design, and it is often presented as the only correct way to use DynamoDB. The AWS docs present it as a trade-off:

| Single table | Multiple tables |
|---|---|
| Related items of different types come back in one `Query` | Reading related data needs several calls, joined in code |
| One query for two small items costs less than two queries | Simpler for teams new to DynamoDB |
| Fewer tables, alarms and IAM policies to manage | Each table has its own backups, encryption and table class |
| Mixed traffic smooths capacity use | Each table has its own stream, so consumers see only their entity |
| All entities share one backup, one encryption key, one stream | Each table is scaled and monitored separately |

A reasonable position for a DBA: keep items in one table when they are read together (a customer and their orders) and share lifecycle and protection needs. Put them in separate tables when they are never read together, or when they need different backup schedules, encryption keys or storage classes. A customer table and an audit log rarely belong together, even in a "single-table" shop.

## GSIs are eventually consistent

GSIs are updated asynchronously. The docs say changes propagate "within a fraction of a second, under normal conditions", but "in some unlikely failure scenarios, longer propagation delays might occur", and applications "need to anticipate and handle situations where a query on a global secondary index returns results that are not up to date."

You cannot ask for a strong read on a GSI:

```python
try:
    table.query(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq("ORDER#O-733"),
                ConsistentRead=True)
except Exception as e:
    print("GSI ConsistentRead:", e.response["Error"]["Code"], "-", e.response["Error"]["Message"])
```

The local run:

```
GSI ConsistentRead: ValidationException - Consistent reads are not supported on global secondary indexes
```

What this means in practice:

- **Read-after-write through a GSI is not guaranteed.** A user creates an order, the page lists orders through a GSI, and the new order may be missing for a moment. If the next read must see the write, read from the table by its primary key with `ConsistentRead=True`, or return the written item from the write call itself.
- **GSI keys are not unique constraints.** Two profiles can carry the same email in `gsi1pk`. To enforce uniqueness, write a separate item keyed on the email with a condition, in a transaction with the profile ([Part 4](/blog/dynamodb-transactions-conditional-writes/)).
- **Do not drive state changes from a GSI read.** A worker that lists `OPEN` orders from the index and processes them must re-check each order on the table (or use a condition on the update) because the index can lag.

## GSI back-pressure: when an index throttles the table

This is the behaviour that surprises DBAs most. A GSI has its own capacity and its own partitions. A write to the table that changes an index entry also needs a write to the index, and if the index cannot absorb it, the write to the table is throttled. The docs: "Even if your base table has ample capacity, writes will be throttled if any associated GSI cannot handle the update volume." They call it GSI back-pressure.

The exception your application gets names the index in its throttling reason, even though the code wrote to the table:

| Exception | Reason | Cause |
|---|---|---|
| `ProvisionedThroughputExceededException` | `IndexWriteProvisionedThroughputExceeded` | The GSI's provisioned WCUs are too low |
| `ThrottlingException` | `IndexWriteKeyRangeThroughputExceeded` | A hot partition key on the GSI |
| `ThrottlingException` | `IndexWriteMaxOnDemandThroughputExceeded` | The GSI's configured on-demand maximum |
| `ThrottlingException` | `IndexWriteAccountLimitExceeded` | Account-level Regional limits |

How much an index write costs depends on what the table write changed. From the GSI docs: writing an item that has the indexed attribute costs one index write; changing an index key value from A to B costs two (delete the old entry, put the new one); changing only attributes that are neither keys nor projected costs nothing on that index. Index entries larger than 1 KB cost more write units. So with provisioned capacity, the docs recommend giving each GSI write capacity "equal or greater than the write capacity of the base table". An `ALL` projection on a write-heavy table therefore roughly doubles the write bill, which is the strongest argument for `INCLUDE`.

[Part 3](/blog/dynamodb-capacity-throttling-hot-partitions/) shows how to read these reasons from boto3 and which CloudWatch metrics separate table throttling from index throttling.

## Adding a GSI to a live table

A GSI can be added to an existing table, one per `UpdateTable` call:

```bash
aws dynamodb update-table --table-name shop \
    --attribute-definitions AttributeName=gsi2pk,AttributeType=S \
    --global-secondary-index-updates \
    '[{"Create":{"IndexName":"gsi2","KeySchema":[{"AttributeName":"gsi2pk","KeyType":"HASH"}],
       "Projection":{"ProjectionType":"KEYS_ONLY"}}}]'

aws dynamodb describe-table --table-name shop \
    --query "Table.GlobalSecondaryIndexes[].[IndexName,IndexStatus,Backfilling]"
```

On a provisioned table, the `Create` also needs a `ProvisionedThroughput` for the index. While DynamoDB backfills existing items, `IndexStatus` is `CREATING` and `Backfilling` is true; the table stays available, but the index cannot be queried until it is `ACTIVE`. Build time depends on table size, how many items qualify, how much is projected and the write traffic during the build. Watch `OnlineIndexPercentageProgress` for progress and the table's `WriteThrottleEvents` and `ThrottledRequests` for impact on the application.

Items whose attribute has the wrong type for the index key, an empty string, or a value too long for a key are silently left out. The index build does not fail; the items are just missing when it becomes `ACTIVE`. Check that every writer agrees on attribute types before you add the index, not after a report goes missing rows.

## Summary

- Prefer GSIs: any key, added at any time, own capacity. Use an LSI only for a second sort order that needs strong reads, and accept the 10 GB item collection cap.
- Project what the access pattern reads (`INCLUDE`); `KEYS_ONLY` forces extra reads and `ALL` multiplies write cost.
- Sparse indexes hold only items with the key attribute, a cheap partial index; overloaded GSIs serve several patterns with one index.
- GSI reads are always eventually consistent, and GSI keys are not unique constraints.
- A GSI that cannot keep up throttles writes to its base table; the throttling reason names the index.

Next, Part 3 works through capacity arithmetic, per-partition limits and how to find and fix a hot key.

Sources: [Using global secondary indexes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/GSI.html) · [Local secondary indexes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/LSI.html) · [Managing global secondary indexes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/GSI.OnlineOps.html) · [GSI write throttling and back pressure](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/gsi-throttling.html) · [Sparse indexes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-indexes-general-sparse-indexes.html) · [Overloading global secondary indexes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-gsi-overloading.html) · [Data modeling foundations](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/data-modeling-foundations.html) · [Quotas in DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ServiceQuotas.html) · [Key range throughput exceeded](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/throttling-key-range-limit-exceeded-mitigation.html) · [Read consistency](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.ReadConsistency.html)
