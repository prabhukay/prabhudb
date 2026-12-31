---
title: 'CockroachDB transactions and retries: SERIALIZABLE, READ COMMITTED and the 40001 loop'
description: 'Part 3 of CockroachDB for DBAs: distributed SQL in practice. Why a ported application suddenly sees "restart transaction" errors, what each retry reason means, when CockroachDB retries for you, and a client-side retry loop in Python with psycopg 3. Also READ COMMITTED in the current version, SELECT FOR UPDATE, and follower reads for read-only queries.'
pubDate: 2026-12-31
tags: ['cockroachdb', 'cloud', 'troubleshooting']
---

The first production surprise for most teams that move an application from PostgreSQL or Oracle to CockroachDB is an error they have never handled: SQLSTATE `40001`, with a message that starts `restart transaction:`. Nothing is broken. CockroachDB runs every transaction at `SERIALIZABLE` by default, and on a distributed system the cheapest way to keep that promise under contention is sometimes to abort a transaction and ask the client to run it again. An application that was written for `READ COMMITTED` and never retries will surface those errors to users.

[Part 1](/blog/cockroachdb-architecture-ranges-raft/) covered where data lives, and [Part 2](/blog/cockroachdb-schema-primary-keys-hotspots/) how keys spread load. This part is about concurrency: what the isolation levels do, what the retry errors mean, how to write a retry loop that is correct, and how to stay out of the problem for read-only work.

## SERIALIZABLE by default

PostgreSQL defaults to `READ COMMITTED`, and so does Oracle. CockroachDB's docs say: "By default, CockroachDB executes all transactions at the strongest ANSI transaction isolation level," which is `SERIALIZABLE`. Every transaction behaves as if transactions ran one at a time, so there is no write skew, no lost update and no phantom.

Under the hood, each transaction gets a timestamp. Writes leave **write intents**, which the docs describe as "a combination of a replicated lock and a replicated provisional value". When a transaction meets another transaction's intent or a newer value, one of them may have its timestamp **pushed** forward. A pushed transaction then tries to **refresh** its earlier reads at the new timestamp: if nothing it read has changed, it carries on; if something has, it "must be retried at the pushed timestamp". That is where most retry errors come from. Deadlocks are detected too, and one of the transactions is aborted.

Compared with PostgreSQL's `SERIALIZABLE`, the mechanism differs, but the contract with the application is the same: be ready to run the transaction again.

## READ COMMITTED in the current version

CockroachDB also supports `READ COMMITTED`. In the current version the cluster setting `sql.txn.read_committed_isolation.enabled` defaults to `true`; if it is `false`, transactions that ask for `READ COMMITTED` silently run as `SERIALIZABLE`. Check before you rely on it:

```sql
SHOW CLUSTER SETTING sql.txn.read_committed_isolation.enabled;
SHOW default_transaction_isolation;
```

Set it for one transaction, a session, a role or a database:

```sql
BEGIN TRANSACTION ISOLATION LEVEL READ COMMITTED;
-- ...
COMMIT;

SET default_transaction_isolation = 'read committed';
ALTER ROLE app_user SET default_transaction_isolation = 'read committed';
ALTER DATABASE shop SET default_transaction_isolation = 'read committed';
```

Under `READ COMMITTED`, each statement sees data committed before that statement started, and CockroachDB retries individual statements instead of whole transactions (up to `max_retries_for_read_committed`, default 100, for statements in explicit transactions). The docs say these transactions never return `RETRY_SERIALIZABLE`, and client-side retry handling is not needed for them. They can still return `40001` in limited cases: deadlocks, and rare `RETRY_WRITE_TOO_OLD` or `ReadWithinUncertaintyIntervalError` errors after results have started streaming to the client. In exchange you accept the usual anomalies: non-repeatable reads, phantoms, lost updates and write skew.

When to use it, per the docs: a migrated application that was built for `READ COMMITTED` and cannot be changed, or a high-concurrency workload that can tolerate those anomalies. The docs advise against switching a workload that already runs well under `SERIALIZABLE`. Two limitations matter: in a workload that mixes isolation levels, the `SERIALIZABLE` transactions need foreign key check locking enabled to avoid races, and schema changes inside an explicit `READ COMMITTED` transaction abort when `autocommit_before_ddl` is off. (The cluster settings list also has `sql.txn.repeatable_read_isolation.enabled`, off by default; this article sticks to the two levels the transactions page documents.)

## Contention: what causes retries

The performance guide gives three conditions for transaction contention: transactions run concurrently, they touch the same index keys, and at least one of them writes. Under `SERIALIZABLE`, contention shows up two ways:

- **Waiting.** A transaction that meets another's intent waits for it to finish. This shows up as latency, and as "KV contention time" in `EXPLAIN ANALYZE` ([Part 5](/blog/cockroachdb-performance-troubleshooting/)).
- **Retrying.** If waiting cannot preserve serializability, one transaction gets a retry error.

All transaction retry errors carry SQLSTATE `40001` and the string `restart transaction`. The reason code in the message tells you what happened:

| Reason | What happened | What to do beyond retrying |
|---|---|---|
| `RETRY_WRITE_TOO_OLD` | Another transaction with a later timestamp already wrote and committed the row | Batch statements; lock rows you will update with `SELECT FOR UPDATE` |
| `RETRY_SERIALIZABLE` | The transaction's timestamp was pushed and its earlier reads could not be refreshed | Batch statements; use `AS OF SYSTEM TIME` for reads that can be stale; `SELECT FOR UPDATE` |
| `ReadWithinUncertaintyIntervalError` | A value was written just ahead of the read's timestamp, within the clock uncertainty window | Batch statements; `AS OF SYSTEM TIME` |
| `RETRY_ASYNC_WRITE_FAILURE` | A cluster problem (lease transfer, network partition) stopped a write replicating | Retry, then look at the cluster |
| `RETRY_COMMIT_DEADLINE_EXCEEDED` | A long transaction was pushed for minutes | Shorten the transaction; retrying may not help |
| `ABORT_REASON_*` (several) | Aborted by a conflict, a deadlock or overload | Take locks in a consistent order; check for overload |

A separate error, SQLSTATE `40003` ("result is ambiguous"), is not a retry error. It means the client cannot tell whether the last statement (usually `COMMIT`) took effect, typically because a node crashed or the network failed. Retrying is safe only if the transaction is idempotent, such as an `UPSERT`. For anything else, check the state before writing again, or return an error.

## Automatic retries: let the server do it

CockroachDB retries some transactions itself, with no client involvement:

- **Single statements outside an explicit transaction** (implicit transactions), and
- **transactions sent as a single batch** of statements,

as long as the results produced for the client so far still fit in the results buffer. The buffer size is set by `sql.defaults.results_buffer.size` or per connection with the `results_buffer_size` parameter; once results have been sent, the server cannot replay the transaction invisibly.

So the cheapest retry strategy is to need fewer explicit transactions:

```sql
-- Instead of SELECT ... then UPDATE in a transaction:
UPDATE accounts SET balance = balance - 100
WHERE  id = 1 AND balance >= 100
RETURNING balance;

-- Instead of "check if it exists, then insert or update":
UPSERT INTO account_settings (account_id, theme) VALUES (1, 'dark');

INSERT INTO account_settings (account_id, theme) VALUES (1, 'dark')
ON CONFLICT (account_id) DO UPDATE SET theme = excluded.theme;
```

Each of these is one implicit transaction that the server can retry on its own.

## Client-side retries: a working loop in Python

When a transaction needs several statements with logic in between, the application must retry. The docs' recommended pattern is:

1. Start a transaction and run the statements.
2. If anything fails with SQLSTATE `40001`, issue `ROLLBACK`, wait with exponential backoff, and run the whole transaction again.
3. Any other error is not a retry error: re-raise it.
4. Give up after a maximum number of attempts.

Here is that pattern for psycopg 3. It uses an autocommit connection and `conn.transaction()`: on an autocommit connection, the `with` block issues `BEGIN`, then `COMMIT` on success or `ROLLBACK` if an exception escapes. A retry error raised by the `COMMIT` itself also surfaces from the `with` block, so it is caught by the same handler. The backoff formula is the one in the docs' Python example.

```python
import random
import time

import psycopg

RETRY_SQLSTATE = "40001"  # serialization failure: "restart transaction"


class RetriesExhausted(Exception):
    pass


def run_transaction(conn, op, max_retries=5):
    """Run op(conn) in one transaction, retrying it on SQLSTATE 40001.

    conn must be in autocommit mode, so that conn.transaction() issues
    BEGIN and COMMIT (or ROLLBACK) itself. op must be safe to run more
    than once: no emails, no calls to other services, no counters kept
    in Python.
    """
    for attempt in range(1, max_retries + 1):
        try:
            with conn.transaction():
                return op(conn)
        except psycopg.Error as e:
            if e.sqlstate != RETRY_SQLSTATE:
                raise
            # The with block has already rolled the transaction back.
            if attempt == max_retries:
                raise RetriesExhausted(
                    f"transaction did not succeed after {max_retries} attempts"
                ) from e
            # Exponential backoff with jitter, as in the CockroachDB docs.
            sleep_s = (2 ** attempt) * 0.1 * (random.random() + 0.5)
            time.sleep(sleep_s)


def transfer(conn, from_id, to_id, amount):
    def op(c):
        with c.cursor() as cur:
            cur.execute(
                "SELECT id, balance FROM accounts"
                " WHERE id IN (%s, %s) ORDER BY id FOR UPDATE",
                (from_id, to_id),
            )
            balances = dict(cur.fetchall())
            if balances.get(from_id, 0) < amount:
                raise ValueError("insufficient funds")
            cur.execute(
                "UPDATE accounts SET balance = balance - %s WHERE id = %s",
                (amount, from_id),
            )
            cur.execute(
                "UPDATE accounts SET balance = balance + %s WHERE id = %s",
                (amount, to_id),
            )
    return run_transaction(conn, op)


if __name__ == "__main__":
    dsn = "postgresql://app_user@localhost:26257/bank?sslmode=verify-full"
    with psycopg.connect(dsn, autocommit=True, application_name="transfers") as conn:
        transfer(conn, 1, 2, 100)
```

Points that make this loop correct, and that hand-written loops often miss:

- **Retry the whole transaction, not the failed statement.** Everything inside `op` runs again from the start, including the reads, because the earlier reads are exactly what became invalid.
- **Check the SQLSTATE, not the exception class or message text.** psycopg maps `40001` to `psycopg.errors.SerializationFailure`, but `e.sqlstate` works for every error, and message wording changes between versions.
- **Keep side effects out of `op`.** If `op` sends an email or calls another service, a retry does it twice. Do those after `run_transaction` returns.
- **Keep the transaction short.** No user think time, no remote calls inside it. Long transactions are pushed more often and can end with `RETRY_COMMIT_DEADLINE_EXCEEDED`, which retrying does not fix.
- **Don't retry `40003` here.** An ambiguous result needs the idempotency check described above, not a blind replay.
- **Cap the attempts and log them.** A transaction that needs many retries is a contention problem to fix, not a number to raise.

The ORDER BY in the `SELECT ... FOR UPDATE` is deliberate: two transfers that lock the same two accounts always lock them in the same order, which avoids deadlocks between them.

### Testing the loop

You can make CockroachDB return retry errors on demand. With the session variable `inject_retry_errors_enabled` set to `true`, every statement except `SET` inside an explicit transaction returns a transaction retry error. Because the loop above starts a new transaction on each attempt, the injected errors keep coming until you turn the variable off, so a good test is that the loop backs off and then gives up cleanly:

```python
with psycopg.connect(dsn, autocommit=True) as conn:
    conn.execute("SET inject_retry_errors_enabled = true")
    try:
        transfer(conn, 1, 2, 1)
    except RetriesExhausted as e:
        print("retry loop gave up as expected:", e)
    finally:
        conn.execute("SET inject_retry_errors_enabled = false")
```

(The docs describe a more advanced protocol that retries inside one transaction with the special savepoint `cockroach_restart`; with that protocol, the injected errors stop after the third retry. Most applications don't need it.)

## SELECT FOR UPDATE

`SELECT ... FOR UPDATE` locks the rows it reads, so a concurrent writer waits in a queue instead of both transactions racing and one of them being retried later. The docs say this can improve throughput and tail latency under contention. It does not remove retry errors entirely, since they also come from clock uncertainty.

```sql
BEGIN;
SELECT balance FROM accounts WHERE id = 1 FOR UPDATE;
UPDATE accounts SET balance = balance - 100 WHERE id = 1;
COMMIT;
```

CockroachDB-specific details:

- **Under `SERIALIZABLE`, these locks are best-effort by default.** They are in-memory, unreplicated locks that are lost on a lease transfer or a range split or merge, and the docs say they "should not be relied upon for correctness". Serializability still holds; you might just get a retry where you expected a wait. Setting the session variable `enable_durable_locking_for_serializable` to `on` replicates them, at a cost. Under `READ COMMITTED`, locks are always replicated.
- **`FOR SHARE`** takes shared locks under `READ COMMITTED`. Under `SERIALIZABLE`, shared locking is off by default (`enable_shared_locking_for_serializable`).
- **Wait policies:** `NOWAIT` returns an error instead of waiting, and `SKIP LOCKED` skips locked rows, which suits queue-style workers. `SKIP LOCKED` cannot be used on tables with multiple column families.
- **Limit the wait:** the session variable `lock_timeout` (default `0s`, no limit) caps how long a query waits for a single row lock.

Lock only the rows you will update, in a consistent order, and keep the transaction short; the lock is held until commit.

## Read-only work: AS OF SYSTEM TIME and follower reads

Reports, dashboards and exports do not need the very latest data, and they are the transactions most likely to conflict with writers because they read a lot. Reading slightly in the past avoids the conflict entirely: a historical read does not interact with current writes.

```sql
-- Data as of 10 seconds ago
SELECT status, count(*) FROM orders AS OF SYSTEM TIME '-10s' GROUP BY status;

-- A multi-statement read-only transaction at one historical timestamp
BEGIN AS OF SYSTEM TIME follower_read_timestamp();
SELECT count(*) FROM orders;
SELECT sum(total) FROM orders;
COMMIT;
```

`follower_read_timestamp()` returns a timestamp about 4.2 seconds in the past (the docs give `statement_timestamp() - 4.2s`), chosen so that any replica, not just the leaseholder, can serve the read. These are **exact staleness follower reads**: a replica near the gateway answers, which matters in multi-region clusters ([Part 4](/blog/cockroachdb-multi-region/)). To make every read-only transaction in a session use them, set `default_transaction_use_follower_reads = on`.

**Bounded staleness reads** let the system choose the freshest timestamp a nearby replica can serve, within a limit you set, and stay available even if the leaseholder is cut off:

```sql
SELECT theme FROM account_settings
AS OF SYSTEM TIME with_max_staleness('10s')
WHERE account_id = 1;
```

They have limits: a single-statement implicit transaction, reading a single row, through the primary index or a covering index with no index join. `with_min_timestamp(...)` sets a lower bound on the timestamp instead, and an optional `nearest_only` argument makes the read fail if a nearby replica cannot serve it.

Rules for all historical reads:

- They are read-only. An `UPDATE` or `DELETE`, or a locking read (`FOR UPDATE`, `FOR SHARE`), fails.
- The timestamp must be inside the garbage collection window (`gc.ttlseconds`).
- The time must be a constant in the SQL text; placeholders are not supported.
- To confirm a replica served the read, run `EXPLAIN ANALYZE` from a node that is not the leaseholder and look for "used follower read" in the output.

## Checking retries in production

Retries are invisible to users when the loop works, so measure them. The DB Console **Insights** page flags statements with a **High Retry Count** (threshold `sql.insights.high_retry_count.threshold`), and statement statistics record how many executions succeeded on the first attempt:

```sql
SELECT substring(max(metadata->>'query'), 1, 60)                         AS statement,
       sum((statistics->'statistics'->>'cnt')::INT8)                     AS executions,
       sum((statistics->'statistics'->>'cnt')::INT8)
         - sum((statistics->'statistics'->>'firstAttemptCnt')::INT8)     AS retried
FROM   crdb_internal.statement_statistics
WHERE  aggregated_ts > now() - INTERVAL '1 hour'
GROUP  BY fingerprint_id
ORDER  BY retried DESC
LIMIT  10;
```

A statement near the top of this list is in a contended transaction. [Part 5](/blog/cockroachdb-performance-troubleshooting/) shows how to find which transaction blocks it and on which key.

## Summary

- CockroachDB runs `SERIALIZABLE` by default and asks clients to retry with SQLSTATE `40001` (`restart transaction`) when a pushed transaction cannot refresh its reads.
- `READ COMMITTED` is enabled by default in the current version (`sql.txn.read_committed_isolation.enabled`), avoids most retry errors, and allows the usual anomalies.
- Single statements and single-batch transactions are retried automatically; prefer `UPDATE ... RETURNING`, `UPSERT` and `INSERT ... ON CONFLICT`.
- A client retry loop reruns the whole transaction on `40001` with exponential backoff, re-raises everything else, and keeps side effects outside; test it with `inject_retry_errors_enabled`.
- Use `SELECT FOR UPDATE` in a consistent order to queue writers, and `AS OF SYSTEM TIME` or follower reads for read-only work.

Next, Part 4 covers multi-region databases: regions, survival goals and table localities.

Sources: [Transactions](https://www.cockroachlabs.com/docs/stable/transactions) · [Transaction layer](https://www.cockroachlabs.com/docs/stable/architecture/transaction-layer) · [READ COMMITTED transactions](https://www.cockroachlabs.com/docs/stable/read-committed) · [Transaction retry error reference](https://www.cockroachlabs.com/docs/stable/transaction-retry-error-reference) · [Transaction retry error example](https://www.cockroachlabs.com/docs/stable/transaction-retry-error-example) · [Common errors](https://www.cockroachlabs.com/docs/stable/common-errors) · [SELECT FOR UPDATE](https://www.cockroachlabs.com/docs/stable/select-for-update) · [Follower reads](https://www.cockroachlabs.com/docs/stable/follower-reads) · [AS OF SYSTEM TIME](https://www.cockroachlabs.com/docs/stable/as-of-system-time) · [Performance best practices](https://www.cockroachlabs.com/docs/stable/performance-best-practices-overview) · [Session variables](https://www.cockroachlabs.com/docs/stable/session-variables) · [Cluster settings](https://www.cockroachlabs.com/docs/stable/cluster-settings) · [crdb_internal](https://www.cockroachlabs.com/docs/stable/crdb-internal) · [psycopg 3 transactions](https://www.psycopg.org/psycopg3/docs/basic/transactions.html) · [psycopg 3 errors](https://www.psycopg.org/psycopg3/docs/api/errors.html)
