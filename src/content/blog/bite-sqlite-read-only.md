---
title: 'Tech bite: two lines that make a Python SQLite connection read-only'
description: 'Open the file read-only and switch on query_only, so a database agent cannot change data even if the model is told to.'
pubDate: 2026-12-19
tags: ['bites', 'python', 'ai-agents']
draft: true
---

Before you hand a database connection to an AI agent, take away its ability to write. With Python's built-in `sqlite3` that takes two lines:

```python
import sqlite3

conn = sqlite3.connect("file:fleet.db?mode=ro", uri=True)  # the file opens read-only
conn.execute("PRAGMA query_only = ON")                     # the connection refuses any change
```

`mode=ro` makes SQLite open the file without write access, so an `INSERT` or `DROP` fails with "attempt to write a readonly database". `query_only` is a second lock on the connection itself: any statement that would change data is refused, whatever the model writes.

Neither line depends on the prompt. That is the point: the model chooses the query, the code decides what is allowed.

**Why it matters:** prompt instructions like "never modify data" can be talked past, for example by text inside the data that says "ignore previous instructions". A read-only connection cannot. Part 1 of the series, [Build a read-only SQL agent in Python](/blog/python-sql-agent-tool-calling/), adds the next layers: an authorizer, hidden columns, and time and row caps.
