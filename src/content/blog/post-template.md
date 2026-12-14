---
title: 'Post template: copy me'
description: 'A formatting reference for new posts. It is a draft, so it only appears when running locally.'
pubDate: 2026-12-14
tags: ['sql-tuning']
draft: true
---

Copy this file, rename it (the file name becomes the URL, e.g. `my-new-post.md` → `/blog/my-new-post/`), edit the front matter at the top, and set `draft: false` when it's ready.

## Headings

Use `##` for sections and `###` for subsections. The title comes from the front matter, so don't add an `#` heading.

## Code

```sql
SELECT sql_id,
       plan_hash_value,
       ROUND(elapsed_time / NULLIF(executions, 0) / 1e3, 1) AS avg_ms
FROM   v$sql
WHERE  executions > 0
ORDER  BY elapsed_time DESC
FETCH FIRST 10 ROWS ONLY;
```

```python
def is_known_failure(event: dict, runbook: dict) -> bool:
    """Act only on signatures the runbook already covers."""
    return event["signature"] in runbook
```

Inline code looks like `DBMS_STATS.GATHER_TABLE_STATS`.

## Tables

| Signal | Baseline | Alert when |
|---|---|---|
| Avg active sessions | p95 over 14 days | > 1.5 × baseline for 10 min |
| Redo generation | p95 over 7 days | > 2 × baseline |

## Quotes and images

> Automate what you understand. Escalate what you don't.

Put images in `public/images/` and reference them as `![Alt text](/images/file.png)`.

## Republishing a trade article

If a post first appeared elsewhere, add `canonicalURL: 'https://...'` to the front matter so search engines credit the original.
