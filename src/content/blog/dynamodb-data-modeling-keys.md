---
title: 'DynamoDB for relational people: keys, item collections and access patterns first'
description: 'Part 1 of Amazon DynamoDB for database engineers. How tables, items, partition keys and sort keys map to physical partitions, why you write down access patterns before you design anything, and when to use GetItem, Query or Scan. A worked example turns a customers-and-orders schema into one DynamoDB table, with the 400 KB item limit and read consistency explained.'
pubDate: 2026-12-31
tags: ['dynamodb', 'cloud', 'python']
---

An experienced DBA meets DynamoDB the same way every time. The application team has a table with a few million items, a dashboard page that got slow, and a pull request that adds a `Scan` with a filter because "there is no WHERE clause on that column". The DBA's instinct is to add an index and tune the query. In DynamoDB that instinct is half right: indexes exist, but the bigger decision was made when someone chose the table's key, and nothing at query time can undo a key that does not match how the data is read.

This series is for people who know relational databases well and now have to design, run or fix DynamoDB tables. It runs in five parts. This one covers the data model and the read operations. Then come secondary indexes and single-table design ([Part 2](/blog/dynamodb-single-table-design-gsi/)), capacity, throttling and hot partitions ([Part 3](/blog/dynamodb-capacity-throttling-hot-partitions/)), conditional writes and transactions ([Part 4](/blog/dynamodb-transactions-conditional-writes/)), and Streams, TTL and backup ([Part 5](/blog/dynamodb-streams-ttl-backup/)). The code is Python with boto3. Every Python example in the series was run locally, against moto's in-memory DynamoDB mock wherever a table is needed (moto 5.2.7, boto3 1.45.11, Python 3.13). The mock checks the logic and the API calls, not AWS capacity or timing, so capacity and timing facts come from the AWS documentation.

## Tables, items and the primary key

The vocabulary maps closely enough to be useful and differently enough to mislead:

| Relational | DynamoDB | What is different |
|---|---|---|
| Table | Table | No fixed schema beyond the key attributes |
| Row | Item | Each item can have different attributes |
| Column | Attribute | Typed per value (String, Number, Binary, Boolean, List, Map, sets) |
| Primary key | Primary key | Either a partition key alone, or a partition key plus a sort key |
| Index | Local or global secondary index | Maintained copies of the data with a different key ([Part 2](/blog/dynamodb-single-table-design-gsi/)) |
| `JOIN` | None | You store related items together or denormalize |

The primary key is the only thing DynamoDB requires you to define, and it is either:

- **A partition key only** (the docs call it a simple primary key). Each item is found by one value, like a hash lookup.
- **A partition key and a sort key** (a composite primary key). Many items can share a partition key; the sort key orders them and makes each item unique.

The set of items with the same partition key value is an **item collection**. In the docs' words, item collections "are optimized for efficient retrieval of ranges of the items within the collection." That sentence is the core of DynamoDB modeling: you put the things you read together into the same item collection, sorted the way you want to read them.

## How partitioning works

DynamoDB stores data in partitions: allocations of storage "backed by solid state drives (SSDs) and automatically replicated across multiple Availability Zones within an AWS Region". You never create or manage them. To write an item, DynamoDB passes the partition key value through an internal hash function, and the output decides which partition stores it. Within a partition, items with the same partition key are kept "in ascending order by sort key". DynamoDB adds partitions when you raise provisioned throughput beyond what the existing ones support, or when a partition fills up, and it does this in the background with the table available.

Three consequences follow, and every later part of this series leans on them:

1. **Every efficient read names a partition key value.** The hash is how DynamoDB finds the data. Without the partition key, it has to read everything.
2. **Throughput is limited per partition, not only per table.** The docs state that throttling occurs "if a single partition receives more than 3000 read operation or more than 1000 write operations" per second. A table with plenty of total capacity can still throttle one hot key ([Part 3](/blog/dynamodb-capacity-throttling-hot-partitions/)).
3. **High-cardinality partition keys spread load.** The docs recommend "a partition key that can have a large number of distinct values relative to the number of items in the table." A customer ID is a good partition key. A status flag with three values is a bad one.

## Access patterns first

In a relational design you normalize, then let the optimizer find a path for whatever SQL arrives later. DynamoDB has no optimizer and no joins. Each read is one of a few API calls against one key structure, so the key must be designed for the reads you will actually run. That is why the first deliverable of a DynamoDB design is not an entity diagram but a list of access patterns, each with its parameters, expected frequency and result size.

For an online shop with customers, orders and order lines, a first list might be:

| # | Access pattern | Parameters | Frequency |
|---|---|---|---|
| 1 | Get a customer's profile | customer id | Very high |
| 2 | List a customer's orders, newest first | customer id | High |
| 3 | A customer's orders in a date range | customer id, from, to | Medium |
| 4 | Get an order by order id alone | order id | Medium |
| 5 | Find all pending orders | none | Low, from a back-office job |

Patterns 1 to 3 all start from a customer, so the customer ID is the natural partition key. Patterns 4 and 5 start from something else; they are why [Part 2](/blog/dynamodb-single-table-design-gsi/) needs secondary indexes. If a pattern is missing from the list, the design will not serve it cheaply, and the usual symptom months later is a `Scan` in production code.

## A worked example: customers and orders

In a relational schema these would be three tables joined on keys. In DynamoDB, the profile and the orders of one customer go into one item collection:

| pk | sk | Other attributes |
|---|---|---|
| `CUST#1001` | `PROFILE` | name, email, tier |
| `CUST#1001` | `ORDER#2026-11-02#O-501` | order_id, status, total |
| `CUST#1001` | `ORDER#2026-12-10#O-733` | order_id, status, total |
| `CUST#1001` | `ORDER#2026-12-28#O-910` | order_id, status, total |
| `CUST#2002` | `PROFILE` | name, email, tier |

The key attributes are named generically (`pk`, `sk`) because different item types put different things in them. The prefixes (`CUST#`, `ORDER#`) are a convention, not a feature: they keep item types apart and make `begins_with` conditions possible. The order date sits at the front of the order's sort key, so sort key order is date order. ISO dates sort correctly as strings, which is why the date format matters.

Order lines could be more items in the same collection (`LINE#O-910#001`) or a list attribute inside the order item. The choice depends on size and on whether lines are read without their order; the 400 KB item limit below usually settles it for large orders.

Here is the table and the three customer-centred access patterns in boto3:

```python
import boto3
from boto3.dynamodb.conditions import Key, Attr

ddb = boto3.resource("dynamodb", region_name="us-east-1")
table = ddb.create_table(
    TableName="shop",
    KeySchema=[
        {"AttributeName": "pk", "KeyType": "HASH"},   # partition key
        {"AttributeName": "sk", "KeyType": "RANGE"},  # sort key
    ],
    AttributeDefinitions=[
        {"AttributeName": "pk", "AttributeType": "S"},
        {"AttributeName": "sk", "AttributeType": "S"},
    ],
    BillingMode="PAY_PER_REQUEST",
)
table.wait_until_exists()

with table.batch_writer() as bw:
    bw.put_item(Item={"pk": "CUST#1001", "sk": "PROFILE",
                      "name": "Asha Rao", "email": "asha@example.com", "tier": "gold"})
    for date, oid, total in [("2026-11-02", "O-501", 120),
                             ("2026-12-10", "O-733", 45),
                             ("2026-12-28", "O-910", 310)]:
        bw.put_item(Item={"pk": "CUST#1001", "sk": f"ORDER#{date}#{oid}",
                          "order_id": oid, "order_date": date,
                          "status": "SHIPPED" if date < "2026-12-20" else "PENDING",
                          "total": total})
    bw.put_item(Item={"pk": "CUST#2002", "sk": "PROFILE",
                      "name": "Ben Ortiz", "email": "ben@example.com", "tier": "silver"})

# Pattern 1: the full primary key is known -> GetItem
r = table.get_item(Key={"pk": "CUST#1001", "sk": "PROFILE"})
print("GetItem:", r["Item"]["name"], r["Item"]["tier"])

# Pattern 2: one item collection, newest first -> Query
r = table.query(
    KeyConditionExpression=Key("pk").eq("CUST#1001") & Key("sk").begins_with("ORDER#"),
    ScanIndexForward=False,
)
for it in r["Items"]:
    print("  ", it["sk"], it["status"], it["total"])

# Pattern 3: a sort key range -> Query with BETWEEN
r = table.query(
    KeyConditionExpression=Key("pk").eq("CUST#1001")
    & Key("sk").between("ORDER#2026-12-01", "ORDER#2026-12-31~"),
)
print("Query, December:", [it["order_id"] for it in r["Items"]])

# Pattern 5 done the wrong way: Scan plus a filter
r = table.scan(FilterExpression=Attr("status").eq("PENDING"))
print("Scan + filter: returned", r["Count"], "of", r["ScannedCount"], "items read")
```

Output from the local run:

```
GetItem: Asha Rao gold
   ORDER#2026-12-28#O-910 PENDING 310
   ORDER#2026-12-10#O-733 SHIPPED 45
   ORDER#2026-11-02#O-501 SHIPPED 120
Query, December: ['O-733', 'O-910']
Scan + filter: returned 1 of 5 items read
```

The `~` at the end of the upper bound is a small trick: it sorts after the `#` and digits that follow the date, so every December order is inside the range. The `Scan` line is the one to remember. It returned one item and read five. On a table with ten million items it would read ten million to return the same handful, and pay for all of them.

The same reads from the AWS CLI:

```bash
aws dynamodb get-item --table-name shop \
    --key '{"pk":{"S":"CUST#1001"},"sk":{"S":"PROFILE"}}'

aws dynamodb query --table-name shop \
    --key-condition-expression "pk = :p AND begins_with(sk, :o)" \
    --expression-attribute-values '{":p":{"S":"CUST#1001"},":o":{"S":"ORDER#"}}' \
    --no-scan-index-forward
```

## GetItem, Query and Scan

These three are the read operations you will use, and they differ in what they require and what they cost:

| Operation | You must supply | Reads | Use it for |
|---|---|---|---|
| `GetItem` | The full primary key | One item | Lookups by key |
| `Query` | One partition key value (equality), optionally a sort key condition | One item collection, or part of it, in sort key order | Lists, ranges, "latest N" |
| `Scan` | Nothing | Every item in the table or index | Exports, one-off maintenance, small tables |

Rules worth knowing before you write the first `Query`:

- **The partition key condition must be equality.** The sort key condition can be `=`, `<`, `<=`, `>`, `>=`, `BETWEEN` or `begins_with`. A key condition without the partition key is rejected; the local run returned `ValidationException: Query condition missed key schema element`.
- **Results come back sorted by sort key**, numerically for Number sort keys and by UTF-8 bytes otherwise. `ScanIndexForward=False` reverses the order, which is how "newest first" works without a sort step.
- **A filter expression is applied after the read.** The docs say a `Query` retrieves the items, then applies `KeyConditionExpression` and any `FilterExpression`, and for `Scan` that it "consumes the same amount of read capacity, regardless of whether a filter expression is present." A filter saves network transfer, not capacity.
- **Each call returns at most 1 MB**, and the limit applies before any filter or projection. If the response has a `LastEvaluatedKey`, pass it as `ExclusiveStartKey` to get the next page. A filtered `Query` can return zero items and still have more pages, so loop on `LastEvaluatedKey`, not on an empty result.

A paging loop that works for both `Query` and `Scan`:

```python
def query_all(table, **kwargs):
    while True:
        page = table.query(**kwargs)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            return
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
```

`Scan` has its place: a parallel scan (`Segment` and `TotalSegments`) is a reasonable way to process a whole table in a batch job. But the docs warn that a parallel scan with many workers "can easily consume all of the provisioned throughput for the table or index being scanned." Seeing `Scan` in a request path is a design review comment, not a tuning task.

## The 400 KB item limit

The maximum item size is 400 KB, and it counts both attribute names and values in their binary (UTF-8) length. Attribute names count on every item, so `customer_shipping_address_line_1` repeated in ten million items is real storage and real capacity. Short names are a cheap win on large tables.

Going over the limit is an error, not a truncation. The local run of a 410,000-character string attribute:

```python
try:
    table.put_item(Item={"pk": "CUST#1001", "sk": "BLOB", "data": "x" * 410_000})
except Exception as e:
    print(e.response["Error"]["Code"], "-", e.response["Error"]["Message"])
```

```
ValidationException - Item size has exceeded the maximum allowed size
```

Design for it from the start: an order that embeds all its lines as a list will eventually meet a customer with a very large order. Split such data into several items in one collection, or keep large objects in Amazon S3 and store a pointer, which is the pattern the docs recommend for large attributes. Item size also drives cost: reads are charged in 4 KB steps and writes in 1 KB steps ([Part 3](/blog/dynamodb-capacity-throttling-hot-partitions/)), so a 30 KB item costs many times more to read than a 3 KB one.

## Read consistency

Every read is eventually consistent unless you ask otherwise. The docs: "Eventually consistent is the default read consistent model for all read operations." An eventually consistent read may not reflect a write that just completed. `GetItem`, `Query` and `Scan` take `ConsistentRead=True` to return "the most up-to-date data, reflecting the updates from all prior write operations that were successful."

| | Eventually consistent (default) | Strongly consistent |
|---|---|---|
| Parameter | `ConsistentRead=False` | `ConsistentRead=True` |
| Read cost | Half of a strongly consistent read | One read unit per 4 KB |
| Tables and local secondary indexes | Yes | Yes |
| Global secondary indexes and Streams | Yes | Not supported |

```python
r = table.get_item(Key={"pk": "CUST#1001", "sk": "PROFILE"}, ConsistentRead=True)
```

Use strong reads where a stale read causes a wrong decision: read-before-write logic, a check right after a user's own update, the read in an optimistic locking loop ([Part 4](/blog/dynamodb-transactions-conditional-writes/)). Use the default elsewhere; it costs half as much. Remember the last row of the table: an access pattern served by a global secondary index can never be strongly consistent, which is a design input, not a runtime option.

## Dos and don'ts

- **Do** write the access pattern list first, with frequencies, and review the key design against it.
- **Do** choose a high-cardinality partition key and put related items in one item collection, ordered by the sort key you read by.
- **Do** loop on `LastEvaluatedKey`; never assume one call returned everything.
- **Don't** put `Scan` with a filter in a request path; it reads and bills for every item.
- **Don't** embed unbounded lists in one item; the 400 KB limit is hard.
- **Don't** use strong consistency by habit; it doubles read cost, and it is not available on global secondary indexes.

## Summary

- A DynamoDB key is a partition key, or a partition key plus a sort key; items sharing a partition key form an item collection kept in sort key order.
- The partition key is hashed to pick a physical partition, and throughput limits apply per partition, so key cardinality matters from day one.
- Design from a written list of access patterns; there is no optimizer and no join to rescue a key that does not fit.
- `GetItem` needs the full key, `Query` needs one partition key value, and `Scan` reads everything; filters and the 1 MB page limit apply after the read.
- Items are limited to 400 KB including attribute names, and reads are eventually consistent unless you ask for, and pay for, a strong read.

Next, Part 2 adds global and local secondary indexes for the access patterns the base table key cannot serve.

Sources: [Partitions and data distribution](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.Partitions.html) · [Constraints in DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Constraints.html) · [Cheat sheet for DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CheatSheet.html) · [Key condition expressions for Query](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Query.KeyConditionExpressions.html) · [Scanning tables](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Scan.html) · [Read consistency](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.ReadConsistency.html) · [Burst and adaptive capacity](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/burst-adaptive-capacity.html) · [Storing large items](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-use-s3-too.html)
