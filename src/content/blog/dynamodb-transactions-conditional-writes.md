---
title: 'DynamoDB conditional writes and transactions: optimistic locking, counters and idempotency'
description: 'Part 4 of Amazon DynamoDB for database engineers. How condition expressions replace row locks, optimistic locking with a version attribute, atomic counters and why they are not idempotent, TransactWriteItems and TransactGetItems with their limits and double cost, ClientRequestToken for safe retries, reading cancellation reasons, and a short look at PartiQL.'
pubDate: 2026-12-31
tags: ['dynamodb', 'cloud', 'python']
---

A relational DBA protects data with locks and constraints. Two sessions updating the same row queue behind a row lock; a unique index rejects the duplicate email; a transaction moves money between two accounts or not at all. DynamoDB has no `SELECT ... FOR UPDATE`, no unique constraints beyond the primary key, and no foreign keys. It still prevents lost updates and half-done transfers, but the tools are different: every write can carry a condition that DynamoDB checks against the current item, and up to 100 writes can be grouped into one all-or-nothing transaction.

Without conditions, writes are last-writer-wins. `PutItem` overwrites an existing item with the same key, and two workers that read, modify and write the same item will silently lose one update. [Part 1](/blog/dynamodb-data-modeling-keys/) covered the data model and [Part 3](/blog/dynamodb-capacity-throttling-hot-partitions/) the capacity model; this part is about correctness under concurrency. The examples use two small tables, `accounts` and `transfers`, keyed on `pk`.

## Condition expressions

`PutItem`, `UpdateItem` and `DeleteItem` accept a `ConditionExpression`. The write happens only if the condition is true for the item as it is stored now; the docs say conditional writes "check their conditions against the most recently updated version of the item." If it is false, the call fails with `ConditionalCheckFailedException` and nothing changes. The most common conditions:

| Condition | Relational equivalent |
|---|---|
| `attribute_not_exists(pk)` | `INSERT` that fails on a duplicate key, instead of overwriting |
| `attribute_exists(pk)` | `UPDATE` that must not create a new row |
| `version = :expected` | Optimistic locking (below) |
| `balance >= :amt` | A `CHECK` that the update must not violate |
| `#status = :expected_status` | A state machine transition from a known state |

The first one belongs on almost every insert. Here it is, with `ReturnValuesOnConditionCheckFailure` so the failure carries the item that blocked it:

```python
import boto3
from botocore.exceptions import ClientError

client = boto3.client("dynamodb", region_name="us-east-1")
accounts = boto3.resource("dynamodb", region_name="us-east-1").Table("accounts")

accounts.put_item(Item={"pk": "ACC#A", "balance": 500, "version": 1},
                  ConditionExpression="attribute_not_exists(pk)")
try:
    accounts.put_item(Item={"pk": "ACC#A", "balance": 0, "version": 1},
                      ConditionExpression="attribute_not_exists(pk)",
                      ReturnValuesOnConditionCheckFailure="ALL_OLD")
except ClientError as e:
    print("Duplicate insert:", e.response["Error"]["Code"])
    print("Existing item:", e.response.get("Item"))
accounts.put_item(Item={"pk": "ACC#B", "balance": 100, "version": 1})
```

Output from the local run against moto:

```
Duplicate insert: ConditionalCheckFailedException
Existing item: {'pk': {'S': 'ACC#A'}, 'balance': {'N': '500'}, 'version': {'N': '1'}}
```

Without the condition, the second `put_item` would have reset the balance to zero. With `ReturnValuesOnConditionCheckFailure="ALL_OLD"`, the exception includes the existing item, so the caller can decide what to do without another read. The item comes back in the low-level attribute-value format even from the resource API.

Two cost facts from the docs: a write whose condition fails still consumes write capacity, and the failure response does not report how much. Treat conditional failures as normal traffic in your capacity model, not free rejections. The docs describe the amount differently on two pages (one says it is based on the existing item, another on the new item), so budget for the larger of the two.

## Optimistic locking with a version attribute

Optimistic locking is the DynamoDB answer to "two people edited the same record". Each item carries a version number. A writer reads the item, remembers the version, and makes its update conditional on the version being unchanged, while incrementing it. If someone else wrote in between, the condition fails and the writer re-reads and tries again.

```python
def add_fee(pk, fee, read_version):
    return accounts.update_item(
        Key={"pk": pk},
        UpdateExpression="SET balance = balance - :fee, version = version + :one",
        ConditionExpression="version = :expected",
        ExpressionAttributeValues={":fee": fee, ":one": 1, ":expected": read_version},
        ReturnValues="ALL_NEW",
    )["Attributes"]

seen = accounts.get_item(Key={"pk": "ACC#A"}, ConsistentRead=True)["Item"]  # both workers read version 1
print("Worker 1:", add_fee("ACC#A", 10, seen["version"]))
try:
    add_fee("ACC#A", 10, seen["version"])                  # worker 2 still holds version 1
except ClientError as e:
    print("Worker 2:", e.response["Error"]["Code"], "-> re-read and retry")
    fresh = accounts.get_item(Key={"pk": "ACC#A"}, ConsistentRead=True)["Item"]
    print("Worker 2 retry:", add_fee("ACC#A", 10, fresh["version"]))
```

```
Worker 1: {'pk': 'ACC#A', 'balance': Decimal('490'), 'version': Decimal('2')}
Worker 2: ConditionalCheckFailedException -> re-read and retry
Worker 2 retry: {'pk': 'ACC#A', 'balance': Decimal('480'), 'version': Decimal('3')}
```

Both fees were applied, which is the point: without the version check the second write would have computed its balance from a stale read. Practical rules:

- **Read with `ConsistentRead=True`** before a conditional update. An eventually consistent read can return the previous version, and you will burn a retry on a conflict that is not real.
- **Bound the retries.** The AWS guidance is to retry with a fresh read and limit the number of attempts; each retry costs a read and a write. Under heavy contention on one item, optimistic locking degrades into a retry storm, and the real fix is a design where writers do not collide on one item.
- **The SDKs do not do this for you in Python.** The AWS SDK for Java Enhanced Client has a version attribute annotation; in boto3 you write the condition yourself.

## Atomic counters

For a counter that many writers increment, read-modify-write is the wrong tool. An update expression can increment in place, with no read and no condition:

```python
for _ in range(3):
    r = accounts.update_item(Key={"pk": "ACC#A"},
                             UpdateExpression="ADD login_count :one",
                             ExpressionAttributeValues={":one": 1},
                             ReturnValues="UPDATED_NEW")
print("Counter:", r["Attributes"])
```

```
Counter: {'login_count': Decimal('3')}
```

`ADD` creates the attribute if it is missing; `SET login_count = login_count + :one` does the same job but fails if the attribute does not exist yet. The catch, in the docs' words: "With an atomic counter, the updates are not idempotent." If an `UpdateItem` times out and the client retries, the counter may be incremented twice. That is acceptable for page views and login counts and not acceptable for money or stock levels, where the docs recommend a conditional update instead. And remember [Part 3](/blog/dynamodb-capacity-throttling-hot-partitions/): a single counter item cannot take more than 1,000 write units per second, so a global counter for a busy system needs sharding into several items that are summed on read.

## Transactions

`TransactWriteItems` groups up to 100 actions (`Put`, `Update`, `Delete`, `ConditionCheck`) on up to 100 distinct items, in one or more tables in the same account and Region, into one all-or-nothing operation. `TransactGetItems` groups up to 100 `Get` actions into one consistent read. The limits and rules:

| Rule | Detail |
|---|---|
| Size | At most 100 items and 4 MB per request |
| One action per item | You cannot target the same item twice in one transaction |
| Tables only | Transactions cannot be performed using indexes |
| Scope | Same account and Region; in global tables, atomic only in the Region where it ran |
| Cost | Two reads or two writes per item (prepare and commit), consumed even if the transaction is cancelled |
| Isolation | Serializable against `PutItem`, `UpdateItem`, `DeleteItem`, `GetItem` and other transactions; read-committed against `Query`, `Scan` and `BatchGetItem` |

A transfer between accounts is the classic case. The first action records the transfer itself, conditional on it not existing yet; the second debits the source only if the balance covers it; the third credits the destination only if it exists:

```python
import uuid

def transfer(src, dst, amount, transfer_id, token):
    return client.transact_write_items(
        ClientRequestToken=token,
        TransactItems=[
            {"Put": {"TableName": "transfers",
                     "Item": {"pk": {"S": f"XFER#{transfer_id}"}, "src": {"S": src},
                              "dst": {"S": dst}, "amount": {"N": str(amount)}},
                     "ConditionExpression": "attribute_not_exists(pk)"}},
            {"Update": {"TableName": "accounts", "Key": {"pk": {"S": src}},
                        "UpdateExpression": "SET balance = balance - :amt",
                        "ConditionExpression": "balance >= :amt",
                        "ExpressionAttributeValues": {":amt": {"N": str(amount)}}}},
            {"Update": {"TableName": "accounts", "Key": {"pk": {"S": dst}},
                        "UpdateExpression": "SET balance = balance + :amt",
                        "ConditionExpression": "attribute_exists(pk)",
                        "ExpressionAttributeValues": {":amt": {"N": str(amount)}}}},
        ],
    )

def balances():
    return {i["pk"]: int(i["balance"]) for i in accounts.scan(ConsistentRead=True)["Items"]}

transfer("ACC#A", "ACC#B", 200, "T-1", str(uuid.uuid4()))
print("After T-1:", balances())
try:
    transfer("ACC#A", "ACC#B", 1000, "T-2", str(uuid.uuid4()))
except ClientError as e:
    print("T-2:", e.response["Error"]["Code"])
    for i, reason in enumerate(e.response.get("CancellationReasons", [])):
        print(f"   action {i}: {reason.get('Code')}")
print("After T-2:", balances())
```

```
After T-1: {'ACC#A': 280, 'ACC#B': 300}
T-2: TransactionCanceledException
   action 0: None
   action 1: ConditionalCheckFailed
   action 2: None
After T-2: {'ACC#A': 280, 'ACC#B': 300}
```

The second transfer asked for more than account A held. The debit's condition failed, so the whole transaction was cancelled: no transfer record, no credit to B, balances unchanged.

## Reading cancellation reasons

A cancelled transaction raises `TransactionCanceledException` with a `CancellationReasons` list in the same order as `TransactItems`. Each entry has a `Code`, and the literal string `None` means that action had no problem. The codes documented in the API reference:

| Code | Meaning | What to do |
|---|---|---|
| `ConditionalCheckFailed` | A condition was false | Business rule: report it, do not retry blindly |
| `TransactionConflict` | Another transaction or write is in progress on the item | Retry with backoff |
| `ProvisionedThroughputExceeded`, `ThrottlingError` | Capacity or throttling on a table or GSI | Retry with backoff; see Part 3 |
| `ItemCollectionSizeLimitExceeded` | An item collection with an LSI hit 10 GB | Redesign; retrying will not help |
| `ValidationError` | Invalid request or an item over 400 KB | Fix the request |

Map the position back to the action, and you know which business rule failed: here, action 1 is the debit, so the answer to the user is "insufficient funds", not "error". Note that the SDKs do not retry `TransactionCanceledException`, because most causes are not transient; your code decides, by looking at the codes. They do retry `TransactionInProgressException`, which is about the idempotency token below. A single-item `PutItem`, `UpdateItem` or `DeleteItem` that collides with a transaction in progress on the same item fails with `TransactionConflictException`, and the `TransactionConflict` CloudWatch metric counts these rejections.

Conditions in a transaction also replace unique constraints. To make email addresses unique, write a second item keyed on the email in the same transaction as the user:

```python
def create_user(user_id, email):
    client.transact_write_items(TransactItems=[
        {"Put": {"TableName": "users",
                 "Item": {"pk": {"S": f"USER#{user_id}"}, "email": {"S": email}},
                 "ConditionExpression": "attribute_not_exists(pk)"}},
        {"Put": {"TableName": "users",
                 "Item": {"pk": {"S": f"EMAIL#{email}"}, "user_id": {"S": user_id}},
                 "ConditionExpression": "attribute_not_exists(pk)"}},
    ])

create_user("u1", "asha@example.com")
try:
    create_user("u2", "asha@example.com")
except ClientError as e:
    print("Second user, same email:", [r["Code"] for r in e.response["CancellationReasons"]])
```

```
Second user, same email: ['None', 'ConditionalCheckFailed']
```

Changing the email later is a transaction too: delete the old `EMAIL#` item, put the new one with `attribute_not_exists`, and update the user, all in one request.

## ClientRequestToken: safe retries

A network timeout on `TransactWriteItems` leaves the client not knowing whether the transfer happened. Retrying blindly could move the money twice. `ClientRequestToken` makes the call idempotent: "multiple identical calls have the same effect as one single call." The rules from the API reference:

- The token is valid for **10 minutes** after the first request that used it completes. After that, the same token is treated as a new request.
- Reusing a token with **different parameters** inside the window returns `IdempotentParameterMismatch`.
- Repeated calls have no further side effects, but the responses can differ: with `ReturnConsumedCapacity` set, the first call reports write units, the later ones report the read units used to check.
- Use one token per logical operation (a UUID generated when the user pressed "transfer", stored with the request), and reuse it only for retries of that same operation.

The transfer record in the example is a second line of defence. Its `attribute_not_exists` condition means that a retry arriving after the 10-minute window, or from a different client with a new token, fails with `ConditionalCheckFailed` on action 0 instead of moving the money again. Idempotency tokens protect against duplicate network calls; a business key with a condition protects against duplicate business operations. Use both for anything financial.

## What transactions do not give you

- **Atomic visibility downstream.** The docs warn that Streams consumers "shouldn't assume transaction atomicity or ordering guarantees", and GSIs are updated asynchronously, so a reader of an index or a stream can briefly see part of a transaction. Backups and exports taken mid-propagation can also contain only some of a recent transaction's changes.
- **Cross-Region atomicity.** In a global table a transaction is atomic only in the Region where it ran; other replicas can briefly show part of it ([Part 5](/blog/dynamodb-streams-ttl-backup/)).
- **Cheap writes.** Every item costs double, and cancelled transactions are still billed. Use a transaction when items must change together, not as a habit for single-item writes, where a condition expression already gives you the guarantee.
- **Batch semantics.** `BatchWriteItem` is not transactional: each item succeeds or fails on its own, and throttled items come back as `UnprocessedItems`.

## PartiQL, briefly

DynamoDB supports a subset of PartiQL, a SQL-compatible language, through `ExecuteStatement`, `BatchExecuteStatement` and `ExecuteTransaction`. It is convenient for ad hoc work in the console or CLI:

```bash
aws dynamodb execute-statement \
    --statement "SELECT pk, balance FROM \"accounts\" WHERE pk = ?" \
    --parameters '[{"S":"ACC#B"}]'

aws dynamodb execute-statement \
    --statement "UPDATE \"accounts\" SET balance = balance + 5 WHERE pk = ?" \
    --parameters '[{"S":"ACC#B"}]'
```

The SQL look is misleading in one important way. The docs: a `SELECT` "can result in a full table scan if an equality or IN condition with a partition key is not provided in the WHERE clause." A `WHERE balance > 100` that would use an index in a relational database is a `Scan` of the whole table here, with the cost from [Part 1](/blog/dynamodb-data-modeling-keys/). There are no joins. If you let people run PartiQL, grant `dynamodb:PartiQLSelect` with a `Deny` when the `dynamodb:FullTableScan` condition key is true, the pattern AWS documents for this case.

## Summary

- Without a condition, DynamoDB writes are last-writer-wins; use `attribute_not_exists` on inserts and conditions on every state change.
- Optimistic locking is a version attribute plus `version = :expected`; read strongly, bound the retries, and redesign if one item is always contended.
- Atomic counters need no read but are not idempotent; do not use them where a double count matters.
- Transactions cover up to 100 items and 4 MB, cost two units per item even when cancelled, and report per-action `CancellationReasons` that your code must interpret.
- Combine `ClientRequestToken` (10-minute idempotency) with a conditional business key so that no retry, early or late, applies an operation twice.

Next, Part 5 covers what happens after the write: Streams, TTL, backups, exports and global tables.

Sources: [Working with items and attributes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/WorkingWithItems.html) · [Optimistic locking with version number](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/BestPractices_OptimisticLocking.html) · [Read and write operations](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/read-write-operations.html) · [Transactions](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis.html) · [TransactWriteItems](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactWriteItems.html) · [Constraints in DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Constraints.html) · [PartiQL for DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ql-reference.html) · [PartiQL SELECT](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ql-reference.select.html) · [PartiQL IAM policies](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ql-iam.html)
