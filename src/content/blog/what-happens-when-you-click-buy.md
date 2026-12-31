---
title: 'What happens inside a database when you click ''Buy'''
description: 'Follow one online order through a PostgreSQL database: the connection pool, the transaction, a row lock on the last item in stock, the write-ahead log that makes COMMIT survive a crash, replicas, caches, and what happens when the payment fails or two people want the same thing.'
pubDate: 2027-01-15
tags: ['postgres', 'data-integrity', 'replication']
draft: false
---

You press **Buy**. A spinner turns for a moment, and the page says *Order confirmed*. In that moment the database made you three promises: the mug is yours, nobody else got the same last mug, and your order will still be there even if the server loses power one second later.

This post follows one order through the pieces that keep those promises, using PostgreSQL as the example. Other relational databases do the same jobs under different names.

## The shop's tables

A tiny shop needs four tables: products, the items in each cart, orders, and the lines of each order.

```sql
CREATE TABLE products (
  product_id bigint PRIMARY KEY,
  name       text NOT NULL,
  price      numeric(10,2) NOT NULL CHECK (price > 0),
  stock      integer NOT NULL CHECK (stock >= 0)
);

CREATE TABLE cart_items (
  cart_id    bigint  NOT NULL,
  product_id bigint  NOT NULL REFERENCES products,
  quantity   integer NOT NULL CHECK (quantity > 0),
  PRIMARY KEY (cart_id, product_id)
);

CREATE TABLE orders (
  order_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  customer_id bigint NOT NULL,
  status      text   NOT NULL DEFAULT 'pending_payment',
  total       numeric(10,2) NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE order_items (
  order_id   bigint  NOT NULL REFERENCES orders,
  product_id bigint  NOT NULL REFERENCES products,
  quantity   integer NOT NULL,
  unit_price numeric(10,2) NOT NULL,
  PRIMARY KEY (order_id, product_id)
);
```

These rules are the database's own safety net. [Per the docs](https://www.postgresql.org/docs/19/ddl-constraints.html), a `CHECK` constraint raises an error when a row would break it, so stock can never go below zero. A foreign key (`REFERENCES`) makes it impossible to order a product that does not exist. A primary key must be unique and not null, and declaring one automatically creates a unique index on it. Keep that last point in mind; it comes back in step 3.

The shop has one Blue mug left: `product_id` 42, price 12.50, stock 1.

## Step 1: borrow a connection

Before the shop's application can run any SQL, it needs a connection to the database. In PostgreSQL that is not cheap. The docs describe a ["process per user" model](https://www.postgresql.org/docs/19/connect-estab.html): every new connection makes the server spawn a new backend process to serve it.

So applications keep a **connection pool** of connections opened in advance and lent out to requests, often with a pooler such as [PgBouncer](https://pgbouncer.org/features) in between. In its transaction pooling mode, "a server connection is assigned to a client only during a transaction," then goes back to the pool for the next customer.

## Step 2: BEGIN, and what ACID means

The application starts a **transaction** with `BEGIN`. The [PostgreSQL tutorial](https://postgresql.org/docs/19/tutorial-transactions.html) gives the idea in one line: a transaction "bundles multiple steps into a single, all-or-nothing operation." Without an explicit `BEGIN`, each statement runs in its own implicit transaction, which is not enough for an order made of several steps.

The famous four letters describe what a transaction guarantees. In plain words, following the [PostgreSQL glossary](https://www.postgresql.org/docs/19/glossary.html):

| Letter | Property | What it means for your order |
|---|---|---|
| A | Atomicity | Either the whole order happens (stock down, order rows in) or none of it does. Never half an order. |
| C | Consistency | Every rule in the schema holds. A change that breaks one, such as stock below zero, is rejected with an error. |
| I | Isolation | Other shoppers cannot see your half-finished order until it commits. |
| D | Durability | Once the shop says "confirmed", the order survives a crash or power failure. |

## Step 3: read the cart, with an index

```sql
BEGIN;

SELECT product_id, quantity
FROM   cart_items
WHERE  cart_id = 7001;
```

A busy shop has millions of cart rows. Without an index, the docs' [introduction to indexes](https://www.postgresql.org/docs/19/indexes-intro.html) says the system "would have to scan the entire" table "row by row." Here the primary key `(cart_id, product_id)` already gave us an index, and since `cart_id` is its leading column, the database can [use it to find just this cart's rows](https://www.postgresql.org/docs/19/indexes-multicolumn.html) by walking a few levels down a tree.

Indexes are not free: every insert, update and delete has to keep them in sync. Choosing which ones to add is its own topic, covered in [when to index in PostgreSQL, and when not to](/blog/postgres-when-to-index/).

What does this read see? In PostgreSQL's default isolation level, Read Committed, [a plain `SELECT`](https://www.postgresql.org/docs/19/transaction-iso.html) "sees only data committed before the query began." It never sees another shopper's unfinished work.

## Step 4: check the stock, and lock it

Now the important part. The application must check that the mug is in stock and take it, without anyone else taking it in between. It asks for a **row lock**:

```sql
SELECT stock, price
FROM   products
WHERE  product_id = 42
FOR UPDATE;
-- stock = 1, so go ahead

UPDATE products
SET    stock = stock - 1
WHERE  product_id = 42;
```

`FOR UPDATE` [locks the selected rows](https://www.postgresql.org/docs/19/explicit-locking.html) "as though for update." Until this transaction ends, any other transaction that tries to update, delete or lock the same row has to wait. People who are only browsing are not affected: the docs say row-level locks "block only writers and lockers to the same row," so plain reads carry on.

## Step 5: two people, one mug

Suppose Asha and Ben press Buy at nearly the same moment. Both transactions reach the `FOR UPDATE` on product 42:

| Time | Asha's transaction | Ben's transaction |
|---|---|---|
| 1 | `SELECT ... FOR UPDATE` returns stock 1, row locked | |
| 2 | `UPDATE` sets stock to 0 | `SELECT ... FOR UPDATE` waits |
| 3 | Inserts the order, then `COMMIT` | still waiting |
| 4 | Done | Lock granted. The query returns stock **0** |

Ben's query did not return the old value: the docs say `SELECT FOR UPDATE` waits for the other transaction and "will then lock and return the updated row." Ben's application sees stock 0, rolls back and shows "Sorry, sold out." Nobody is charged for a mug that does not exist.

There is a shorter way to write the same check, with one statement that only takes stock if there is some:

```sql
UPDATE products
SET    stock = stock - 1
WHERE  product_id = 42
AND    stock >= 1
RETURNING stock;
```

If another transaction changed the row first, Read Committed makes this statement wait, then [re-evaluates the `WHERE` clause](https://www.postgresql.org/docs/19/transaction-iso.html) against the new version of the row. For Ben, `stock >= 1` is now false, so the update touches zero rows and the application knows the mug is gone. Either way, the `CHECK (stock >= 0)` constraint stays as the last line of defense: an update that would make stock negative fails with an error.

Real carts hold more than one item, and that is where **deadlocks** come from. If Asha's transaction locks the mug and then the teapot, while Ben's locks the teapot and then the mug, each would wait for the other forever. PostgreSQL [detects this](https://www.postgresql.org/docs/19/explicit-locking.html) and aborts one of the transactions so the other can finish. The docs' advice is to take locks "in a consistent order," for example always by `product_id`, and to retry a transaction that was aborted. The same problem on other engines is covered in [InnoDB locking and deadlocks](/blog/mysql-locking-deadlocks/) and [Oracle lock contention and deadlocks](/blog/oracle-lock-contention-deadlocks/).

## Step 6: write the order

With the stock taken, the order rows go in:

```sql
INSERT INTO orders (customer_id, total)
VALUES (501, 12.50)
RETURNING order_id;            -- say it returns 1001

INSERT INTO order_items (order_id, product_id, quantity, unit_price)
VALUES (1001, 42, 1, 12.50);

DELETE FROM cart_items WHERE cart_id = 7001;
```

The foreign keys check that order 1001 and product 42 exist. The primary key indexes get new entries. And because of isolation, [no other transaction can see](https://postgresql.org/docs/19/tutorial-transactions.html) any of these rows yet: "The updates made so far by an open transaction are invisible to other transactions until the transaction completes."

## Step 7: the payment fails

Suppose the card is declined. The application runs:

```sql
ROLLBACK;
```

Everything since `BEGIN` disappears: the stock goes back to 1, the order rows vanish and the cart is still there. Nobody else ever saw those changes. That is atomicity and isolation working together.

There is a design lesson here. Row locks are held [until the transaction ends](https://www.postgresql.org/docs/19/explicit-locking.html). If the application calls a slow payment service while its transaction is still open, every other buyer of that mug waits for the payment service too. A common pattern is to commit the order quickly with a status like `pending_payment`, call the payment provider outside the transaction, and then run a second short transaction: mark the order paid, or cancel it and put the stock back.

## Step 8: COMMIT, and why it survives a crash

Now assume the payment goes through and the application sends `COMMIT`. What makes "confirmed" safe?

It is not that the changed table pages were written to disk. They usually were not. PostgreSQL uses a **write-ahead log** (WAL), a journal of every change. The docs give the [central rule](https://www.postgresql.org/docs/19/wal-intro.html): changes to data files "must be written only after those changes have been logged," that is, after their WAL records reach permanent storage. At commit, "only the WAL file needs to be flushed to disk to guarantee that a transaction is committed, rather than every data file changed by the transaction."

If the server crashes a second after the commit, PostgreSQL replays the log on restart: "any changes that have not been applied to the data pages can be redone from the WAL records." The docs call this roll-forward recovery, or REDO. Your order comes back.

The setting behind this is [`synchronous_commit`](https://www.postgresql.org/docs/19/runtime-config-wal.html), which defaults to `on`: commit waits until the WAL is flushed. Setting it to `off` makes commits faster, at a price the docs spell out: after a crash, "some recent allegedly-committed transactions" can be lost, although the database stays consistent. For orders and payments, keep the default.

## Step 9: copies on another server

A shop that cannot afford to lose orders keeps at least one **replica**: a second server that receives the primary's WAL and replays it. If the primary dies, the replica can take over, and it can also serve read-only queries, which the docs call a [hot standby](https://www.postgresql.org/docs/19/warm-standby.html).

Two details matter. First, streaming replication is asynchronous by default, so there is a small delay before a commit shows up on the replica, "typically under one second" according to the docs. If your "My orders" page reads from a replica, it can briefly show no order right after you bought something. The usual fix is to read from the primary right after a write.

Second, if the primary crashes, "some transactions that were committed may not have been replicated to the standby server, causing data loss," in proportion to the delay. For data that must not be lost, PostgreSQL offers synchronous replication, where each commit waits until the standby has also written it to its WAL. The cost is a slower commit. [MySQL GTID replication](/blog/mysql-replication-gtid/) covers the same trade-off on MySQL.

## Step 10: caches

Not every read goes to disk. PostgreSQL keeps recently used pages in memory, sized by [`shared_buffers`](https://www.postgresql.org/docs/19/runtime-config-resource.html) (128 MB by default), and also relies on the operating system's file cache. Applications often add their own cache for product pages too. That is fine for browsing, but a cached "1 left" can be out of date; the answer that counts is the one read under the row lock in step 4.

## The takeaway

"Order confirmed" is a promise kept by a few old, well-tested ideas: transactions so work is all or nothing, locks so two people cannot take the same thing, a log written first so a crash loses nothing committed, and replicas so one machine is not a single point of failure. The application still decides where transactions begin and end and where it reads from. Get those choices right and the database does the hard part every time someone clicks Buy.

Sources: [Constraints](https://www.postgresql.org/docs/19/ddl-constraints.html) · [How connections are established](https://www.postgresql.org/docs/19/connect-estab.html) · [PgBouncer features](https://pgbouncer.org/features) · [Tutorial: transactions](https://postgresql.org/docs/19/tutorial-transactions.html) · [Glossary](https://www.postgresql.org/docs/19/glossary.html) · [Introduction to indexes](https://www.postgresql.org/docs/19/indexes-intro.html) · [Multicolumn indexes](https://www.postgresql.org/docs/19/indexes-multicolumn.html) · [Transaction isolation](https://www.postgresql.org/docs/19/transaction-iso.html) · [Explicit locking](https://www.postgresql.org/docs/19/explicit-locking.html) · [Write-ahead logging](https://www.postgresql.org/docs/19/wal-intro.html) · [WAL settings](https://www.postgresql.org/docs/19/runtime-config-wal.html) · [Log-shipping standby servers](https://www.postgresql.org/docs/19/warm-standby.html) · [Resource consumption](https://www.postgresql.org/docs/19/runtime-config-resource.html)
