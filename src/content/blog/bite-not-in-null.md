---
title: 'Tech bite: one NULL makes NOT IN return nothing'
description: 'A NOT IN subquery that meets a single NULL returns zero rows, with no error. Use NOT EXISTS instead, and check AI-written SQL for this pattern.'
pubDate: 2026-12-17
tags: ['bites', 'sql-tuning']
draft: true
---

This query looks like it finds customers who never ordered:

```sql
SELECT c.id, c.name
FROM customers c
WHERE c.id NOT IN (SELECT o.customer_id FROM orders o);
```

If even one row in `orders` has a NULL `customer_id`, it returns **no rows at all**, and no error tells you why. `NOT IN` checks `c.id <> x` for every value in the list, and `c.id <> NULL` is unknown, not true, so the whole condition is never true.

Write it with `NOT EXISTS`, which ignores the NULL rows the way you meant:

```sql
SELECT c.id, c.name
FROM customers c
WHERE NOT EXISTS (
  SELECT 1 FROM orders o WHERE o.customer_id = c.id
);
```

**Why it matters:** models write `NOT IN` subqueries often, and the result looks plausible: an empty list. Add this to your review checklist for AI-generated SQL. The full checklist is in [How to evaluate an AI-generated SQL recommendation](/blog/evaluating-ai-sql-recommendations/).
