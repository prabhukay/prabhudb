---
title: 'How to evaluate an AI-generated SQL recommendation before it reaches production'
description: 'A repeatable, seven-step check for LLM tuning advice: catch invented objects, prove a rewrite returns the same rows, test an index without building it, and price its write cost.'
pubDate: 2026-12-14
tags: ['sql-tuning', 'ai-agents']
draft: true
---

Ask a language model to tune a slow query and you will get an answer. You will almost always get an answer. It will be fluent, it will cite a plausible mechanism, and it will often be right. The problem is the "often". A recommendation that is right nine times out of ten is a fine input to an engineer and a dangerous input to a production database.

This post is a procedure for the tenth time. It treats model output the way you would treat a change request from a capable new colleague who has never seen your system: assume good intent, verify everything, and keep the evidence. The examples use PostgreSQL because every step can be reproduced on a laptop, but each step has a direct equivalent in Oracle, SQL Server and MySQL.

<div class="callout">

**Try it alongside:** the [AI SQL recommendation risk checker](/prabhudb/tools/ai-sql-risk/) turns this procedure into ten questions and tells you which checks you have not done yet.

</div>

## Why model advice fails in specific, predictable ways

Model-generated tuning advice tends to fail in five ways. Naming them makes the checks obvious.

1. **Invented objects.** A column called `total_amount` when yours is `amount`. A hint your engine does not support. A parameter that was renamed two versions ago.
2. **Changed semantics.** A rewrite that is faster because it returns different rows. Outer joins quietly turned into inner joins and `NOT IN` swapped for `NOT EXISTS` over nullable columns are the classics.
3. **Right at small scale, wrong at large scale.** The model reasoned about the query text. The optimizer reasons about cardinalities. An index that helps on a development copy can be ignored, or harmful, at production volume.
4. **Local win, global loss.** The new index makes one report faster and every insert into a hot table slower. The parameter change fixes one plan and regresses forty others.
5. **No way back.** The change is applied fleet-wide at once, with no baseline to prove it helped and no tested rollback when it does not.

Each step below targets one or more of these.

## Step 1: Give the model real context, not just the query text

Most bad advice starts with a bad prompt. If the model only sees SQL text, it is guessing at table sizes, data distribution and existing indexes. Give it what the optimizer sees.

```sql
-- The statement's actual runtime profile
SELECT queryid,
       calls,
       round(total_exec_time::numeric, 1) AS total_ms,
       round(mean_exec_time::numeric, 2)  AS mean_ms,
       rows,
       shared_blks_hit + shared_blks_read AS buffers
FROM   pg_stat_statements
ORDER  BY total_exec_time DESC
LIMIT  10;

-- Column statistics the planner uses for estimates
SELECT attname, n_distinct, null_frac, most_common_vals
FROM   pg_stats
WHERE  schemaname = 'public' AND tablename = 'orders';
```

Add the table DDL with its existing indexes, and the plan from `EXPLAIN (ANALYZE, BUFFERS)` captured on production-sized data. Strip or mask literal values that could contain personal data before anything leaves your environment.

A useful instruction to include in the prompt: *"For each recommendation, state which line of the plan it addresses and what you expect to change in that line."* That turns a vague suggestion into a testable prediction.

## Step 2: Check that everything it references exists

Before reasoning about whether advice is good, confirm it is about your database. The script below extracts every table and column a statement references, checks them against the catalog, and then asks the database to plan the statement without executing it.

```python
"""Check that an AI-suggested SQL statement only references objects that exist,
then ask the database to parse and plan it without executing it."""
import sys
import psycopg
import sqlglot
from sqlglot import exp

def referenced(sql: str, dialect: str = "postgres"):
    tree = sqlglot.parse_one(sql, read=dialect)
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    tables = {t.name.lower() for t in tree.find_all(exp.Table)} - ctes
    columns = {c.name.lower() for c in tree.find_all(exp.Column)}
    return tables, columns

def check(conn, sql: str) -> list[str]:
    problems = []
    tables, columns = referenced(sql)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = ANY(current_schemas(false)) AND table_name = ANY(%s)",
            (list(tables),),
        )
        known = {}
        for t, c in cur.fetchall():
            known.setdefault(t, set()).add(c)
        for t in sorted(tables - known.keys()):
            problems.append(f"table not found: {t}")
        all_cols = set().union(*known.values()) if known else set()
        for c in sorted(columns - all_cols):
            problems.append(f"column not found in referenced tables: {c}")
        if not problems:
            try:
                cur.execute("EXPLAIN " + sql)  # parses and plans, never executes
            except psycopg.Error as e:
                problems.append(f"database rejected it: {e.diag.message_primary}")
                conn.rollback()
    return problems

if __name__ == "__main__":
    dsn, sql = sys.argv[1], sys.stdin.read()
    with psycopg.connect(dsn) as conn:
        issues = check(conn, sql)
    print("\n".join(issues) if issues else "OK: all objects exist and the statement plans")
    sys.exit(1 if issues else 0)
```

Run it with `pip install sqlglot "psycopg[binary]"` and pipe the suggested statement in:

```sh
echo "SELECT o.order_id, o.total_amount FROM orders o
      JOIN customer c ON c.customer_id = o.customer_id" \
  | python3 check_sql.py "host=localhost dbname=app user=readonly"
# table not found: customer
# column not found in referenced tables: total_amount
```

Two notes. Plain `EXPLAIN` plans without executing, so it is safe for `SELECT`. Never run `EXPLAIN ANALYZE` on suggested DML outside a disposable environment, because it executes the statement. And note what this check does *not* catch: a comment-style hint such as `/*+ IndexScan(o) */` parses fine in PostgreSQL and is silently ignored unless the `pg_hint_plan` extension is installed. If the advice depends on a hint, confirm that the hint mechanism exists and that the plan actually changes.

## Step 3: Prove a rewrite returns the same rows

Faster but wrong is worse than slow. When the advice is a rewrite, compare the old and new result sets directly with multiset difference in both directions. `EXCEPT ALL` respects duplicates, which matters.

Here is a rewrite that models produce regularly. The original counts open orders per customer, including customers with none. The "optimized" version moves the status filter from the join condition into `WHERE`:

```sql
WITH original AS (
  SELECT c.customer_id, count(o.order_id) AS open_orders
  FROM   customers c
  LEFT   JOIN orders o
         ON o.customer_id = c.customer_id AND o.status = 'open'
  GROUP  BY c.customer_id
),
rewrite AS (
  SELECT c.customer_id, count(o.order_id) AS open_orders
  FROM   customers c
  LEFT   JOIN orders o ON o.customer_id = c.customer_id
  WHERE  o.status = 'open'
  GROUP  BY c.customer_id
)
SELECT 'only_in_original' AS side, count(*) FROM (
  SELECT * FROM original EXCEPT ALL SELECT * FROM rewrite) x
UNION ALL
SELECT 'only_in_rewrite', count(*) FROM (
  SELECT * FROM rewrite EXCEPT ALL SELECT * FROM original) y;
```

The `WHERE` clause discards the NULL-extended rows the outer join produced, so the outer join has become an inner join. Every customer with zero open orders vanishes from the rewrite. The new version is genuinely faster, and the speed-up is exactly the rows it stopped returning.

Run the comparison on production-like data, and deliberately include the awkward cases: NULLs in join and filter columns, duplicate keys, empty inputs, and time-zone boundaries if dates are involved. If both counts are zero across those cases, you have evidence of equivalence. You do not have proof, but you have far more than "it looked right".

## Step 4: Test an index without building it

Building an index on a large table to see whether the optimizer will use it is slow and has side effects. PostgreSQL's [HypoPG](https://github.com/HypoPG/hypopg) extension creates hypothetical indexes that exist only for the planner in your session:

```sql
CREATE EXTENSION IF NOT EXISTS hypopg;

SELECT * FROM hypopg_create_index('CREATE INDEX ON orders (customer_id, status)');

EXPLAIN (COSTS OFF)
SELECT order_id, amount FROM orders WHERE customer_id = 4242 AND status = 'open';
--  Index Scan using "<13605>btree_orders_customer_id_status" on orders
--    Index Cond: ((customer_id = 4242) AND (status = 'open'::text))

SELECT hypopg_reset();  -- discard it
```

If the plan does not change, the index will not help this statement, however convincing the explanation was. If it does change, you have earned the right to build it in a test environment and measure. Other engines have equivalents: Oracle's invisible indexes and SQL Tuning Advisor, and SQL Server's hypothetical indexes through the Database Engine Tuning Advisor.

Check the plan against several representative parameter values, not one. An index on a skewed column can be ideal for rare values and ignored for common ones.

## Step 5: Measure before and after on production-sized data

Timing alone is noisy: cache warmth, concurrent load and plan caching all move it. Compare three things for each change, on a clone or branch with production-sized data:

| Evidence | PostgreSQL source | Why it matters |
|---|---|---|
| Plan shape | `EXPLAIN (ANALYZE, BUFFERS)` | Confirms the change did what the model predicted |
| Logical I/O | `Buffers: shared hit=… read=…` | Stable across runs; the most honest efficiency measure |
| Elapsed time | Median of several warm runs | What users feel, once the above agree |

Record the before and after with the change request. If the model predicted "the sequential scan on `orders` becomes an index range scan", check that line of the plan specifically.

## Step 6: Price the write-side cost

An index is not free. Every insert, every update to an indexed column and every delete pays for it, and so does vacuum and replication. Before adding one, look at how write-heavy the table is and whether existing indexes are earning their keep:

```sql
-- How much write traffic the table absorbs
SELECT relname, n_tup_ins, n_tup_upd, n_tup_hot_upd, n_tup_del
FROM   pg_stat_user_tables
WHERE  relname = 'orders';

-- Indexes on the table and how often each is used
SELECT indexrelname, idx_scan, pg_size_pretty(pg_relation_size(indexrelid)) AS size
FROM   pg_stat_user_indexes
WHERE  relname = 'orders'
ORDER  BY idx_scan;
```

If the new index would duplicate the leading columns of an existing one, extend the existing index instead. If the table is write-heavy, replay a representative write workload with and without the index and compare throughput, not just the read query.

For parameter or statistics changes the same principle applies at a larger scale: capture plan hashes for your top statements before and after, and investigate every one that changed, not just the one you were trying to fix.

## Step 7: Roll out like you might be wrong

Even after all of the above, apply the change as though it might regress something you did not test:

- **Prefer reversible forms.** Create indexes concurrently (or online), and in engines that support it, introduce them invisible and make them visible once checked. Pin plans with an expiry or review date.
- **Stage the rollout.** One database or shard first, observed for at least one full business cycle, then widen.
- **Have a tested rollback.** Written, run once in the test environment, and attached to the change.
- **Keep the evidence.** The prompt, the model's answer, the checks you ran and the before/after measurements belong in the change record. Six months later, that is how someone works out why the index exists.

## A one-page version

| Check | Catches |
|---|---|
| Model given plan, stats and DDL | Guessing at cardinalities |
| Objects and syntax validated against the real catalog | Invented columns, hints and parameters |
| Result sets compared both ways with `EXCEPT ALL` | Rewrites that change semantics |
| Hypothetical index tested against several parameter values | Indexes the optimizer will not use |
| Before/after plan, buffers and time on production-sized data | Wins that only exist at small scale |
| Write workload and overlapping indexes reviewed | Local win, global loss |
| Staged, reversible rollout with evidence kept | Irreversible mistakes |

None of this is specific to AI. It is what good DBAs have always done before applying advice from anyone. What changes with a model is the volume: you can now get fifty plausible recommendations in a minute. The procedure is what lets you take advantage of that volume without inheriting its error rate.
