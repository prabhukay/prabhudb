---
title: "MongoDB's $or bug: check in ten minutes whether your queries lose documents"
description: 'MongoDB says some $or queries on 8.0 and 8.3 can silently return fewer documents than they should. Who is affected, a version check, a canary test, a script that flags risky filters, and what to change today.'
pubDate: 2026-12-17
tags: ['mongodb', 'data-integrity']
---

On December 15, 2026 MongoDB posted a data integrity alert: on some 8.0 and 8.3 releases, certain `$or` queries can return **fewer documents than they should, with no error**. The query looks fine, the result looks plausible, and the missing documents are simply not there.

This post covers who is affected, how to check your own servers and queries, and what to change. Everything about the bug itself comes from MongoDB's [alerts page](https://www.mongodb.com/resources/products/alerts), the issue [SERVER-131802](https://jira.mongodb.org/browse/SERVER-131802) and the [8.0](https://www.mongodb.com/docs/manual/release-notes/8.0-changelog/) and [8.3](https://www.mongodb.com/docs/manual/release-notes/8.3-changelog/) changelogs. Where those sources are silent, I say so.

## The short version

| | |
|---|---|
| Affected | MongoDB 8.0.0 to 8.0.36, and 8.3.0 to 8.3.15 |
| Fixed in | 8.0.37 and 8.3.16 (both changelogs list the fix) |
| What goes wrong | An `$or` that contains a condition and its opposite can be rewritten into something stricter, so documents are dropped |
| Error raised | None |
| Workarounds | Upgrade, turn off the boolean simplifier, or rewrite the query |

## What actually happens

Since 7.2, MongoDB's query optimizer simplifies boolean expressions before planning: it merges branches, removes duplicates and folds conditions that are always true or always false. That usually makes queries cheaper.

The bug is in that simplifier. When an `$or` ends up holding a condition and its negation, for example `a = 1` and `a != 1`, one of the two can overwrite the other internally. Instead of "always true", the result becomes just `a = 1`, and every document where `a` is not 1 disappears from the result.

MongoDB's own reproduction is a filter that should match every document:

```js
{ $or: [ { a: { $ne: 1 } }, { a: 1, b: { $ne: 1 } }, { a: 1, b: 1 } ] }
```

Read it out loud: "a is not 1, or a is 1 and b is not 1, or a is 1 and b is 1". That covers everything. While simplifying, the optimizer merges the two `a: 1` branches into `a = 1`, which leaves `a != 1 OR a = 1`, and that is the step where the bug turns it into `a = 1`.

According to the issue, you need all three of these:

- a `find`, or an aggregation with a `$match` stage,
- an `$or` with several conditions that, taken together, should match broadly,
- opposite conditions on the same field that the simplifier produces while rewriting.

The issue also says a plain `a = 1 OR a != 1` written directly is **not** affected. The trap is the version that only becomes `a = 1 OR a != 1` after the optimizer has merged other branches, which is exactly the kind of filter that query builders, UI filter panels and AI-generated queries produce.

## Who is affected

- **Self-managed 8.0 and 8.3:** check the version numbers above.
- **MongoDB Atlas:** Atlas runs the same server releases, so the version on your cluster is what matters. Check it the same way.
- **7.0 and 9.0:** neither appears on the alert. The fix went into 9.0 before its release (9.0.0-rc4).
- **8.2:** the issue asked for a backport to 8.2, but 8.2 isn't on the alert, and I found no 8.2 changelog entry for the fix. I couldn't confirm either way, so if you run 8.2, treat it as unknown and test it with the canary below.

## Check 1: your server version

Run this in `mongosh` against each deployment. In a sharded cluster, connect to each shard as well as `mongos`, because the query filter is evaluated on the shards.

```js
function orBugAffected(version) {
  const [major, minor, patch] = version.split(/[.-]/).map(Number);
  if (major === 8 && minor === 0) return patch <= 36;
  if (major === 8 && minor === 3) return patch <= 15;
  return false;
}

const v = db.version();
print(`${v}: ${orBugAffected(v) ? 'AFFECTED, plan the patch upgrade' : 'not on the alert list'}`);
```

## Check 2: a canary on a scratch collection

This uses MongoDB's reproduction on four documents in a throwaway database. All four match the filter, so the right answer is 4.

```js
const c = db.getSiblingDB('scratch').or_bug_canary;
c.drop();
c.insertMany([{ a: 1, b: 1 }, { a: 1, b: 2 }, { a: 2, b: 1 }, { a: 2, b: 2 }]);

const filter = { $or: [ { a: { $ne: 1 } }, { a: 1, b: { $ne: 1 } }, { a: 1, b: 1 } ] };
print('find:           ', c.find(filter).itcount(), '(expected 4)');
print('countDocuments: ', c.countDocuments(filter), '(expected 4)');
printjson(c.find(filter).explain().queryPlanner.parsedQuery);
```

On an affected build MongoDB's issue says the query can return only the `a: 1` documents, so you would see 2. I haven't run this against an affected build myself, so treat a 4 as "this exact shape is fine here", not as proof that every query on that server is. The `parsedQuery` line should show the filter after the optimizer has rewritten it; if it has collapsed to something like `{ a: { $eq: 1 } }`, that is the bug at work. Drop the `scratch` database when you're done.

## Check 3: find the filters that look like this

The version tells you whether the bug is present. The harder question is whether any of your queries have the shape. This function flags any field that is used both positively and negated inside the same `$or` (or `$nor`). It flags more than the bug strictly needs, on purpose: anything it finds is worth a look.

```js
const NEGATIONS = new Set(['$ne', '$nin', '$not']);

// Fields that appear both "positively" and "negated" somewhere under an $or.
function riskyOrFields(filter) {
  const hits = new Set();
  const walk = (node, insideOr, pos, neg) => {
    if (Array.isArray(node)) { node.forEach(n => walk(n, insideOr, pos, neg)); return; }
    if (node === null || typeof node !== 'object') return;
    for (const [key, value] of Object.entries(node)) {
      if (key === '$or' || key === '$nor') {
        const p = new Set(), n = new Set();
        walk(value, true, p, n);
        for (const f of p) if (n.has(f)) hits.add(f);
        if (key === '$nor') p.forEach(f => n.add(f));
        p.forEach(f => pos.add(f)); n.forEach(f => neg.add(f));
      } else if (key === '$and') {
        walk(value, insideOr, pos, neg);
      } else if (!key.startsWith('$')) {
        const ops = value && typeof value === 'object' && !Array.isArray(value)
          ? Object.keys(value).filter(k => k.startsWith('$')) : [];
        if (ops.some(op => NEGATIONS.has(op))) neg.add(key);
        if (ops.length === 0 || ops.some(op => !NEGATIONS.has(op))) pos.add(key);
      }
    }
  };
  walk(filter, false, new Set(), new Set());
  return [...hits];
}
```

Some examples of what it returns:

```js
riskyOrFields({ $or: [ { a: { $ne: 1 } }, { a: 1, b: { $ne: 1 } }, { a: 1, b: 1 } ] }); // [ 'a', 'b' ]
riskyOrFields({ $or: [ { status: 'open' }, { status: { $nin: ['open', 'closed'] } } ] }); // [ 'status' ]
riskyOrFields({ $or: [ { a: 1 }, { b: 2 } ] });                                          // []
```

I tested the function with Node on these and other filters. To run it over real traffic, turn on the profiler for a while (or use the queries already in it) and scan what it captured:

```js
db.system.profile.find({ ns: /^yourdb\./ }).forEach(p => {
  const cmd = p.command || {};
  const filters = [cmd.filter, ...(cmd.pipeline || []).map(s => s.$match)].filter(Boolean);
  for (const f of filters) {
    const fields = riskyOrFields(f);
    if (fields.length) print(p.ns, JSON.stringify(fields), JSON.stringify(f));
  }
});
```

The profiler loop is a sketch I haven't run against a live server; the profiler stores `find` filters under `command.filter` and aggregation stages under `command.pipeline`. Also search your code for `$or` built next to `$ne`, `$nin` or `$not`, especially in code that assembles filters from user input.

## What to change

MongoDB lists three ways out. In order of preference:

1. **Upgrade to a fixed patch:** 8.0.37 or later, or 8.3.16 or later. It's a patch release, so no feature compatibility change is involved. MongoDB's alerts page also lists security fixes dated December 8 that need 8.0.39 or later, so if you're on 8.0, going straight to the newest 8.0 patch covers both.
2. **Turn off the boolean simplifier** until you can upgrade. MongoDB names the parameter `internalQueryEnableBooleanExpressionsSimplifier` and warns that turning it off can make other queries slower. It's an internal parameter, and MongoDB's sources don't say whether it can be changed at runtime, so try it on a test system first:

   ```js
   db.adminCommand({ getParameter: 1, internalQueryEnableBooleanExpressionsSimplifier: 1 });
   db.adminCommand({ setParameter: 1, internalQueryEnableBooleanExpressionsSimplifier: false });
   ```

   As far as I know, Atlas doesn't let you set internal parameters yourself, so ask MongoDB support there.
3. **Rewrite the query** so it no longer holds a condition and its opposite. If the `$or` really means "everything", drop it. If a filter builder produces it, fix the builder so it doesn't emit `x = v` and `x != v` side by side.

## The part people forget: writes based on short reads

MongoDB calls this a query correctness issue with no direct damage to stored data. But if your application **read with an affected query and then wrote based on what it saw**, for example "archive everything not returned", "recalculate totals" or "mark the rest as processed", the writes may be wrong too. MongoDB says there is no automatic fix for that case.

If Check 3 finds a risky filter in a code path that writes, work out when that code ran on an affected version and compare the results against a fixed server or a corrected query.

## Why this one is worth ten minutes

Most bugs announce themselves with an error or a crash. This one returns a smaller, perfectly plausible result. It's the same lesson as `NOT IN` meeting a NULL in SQL: the dangerous failures are the quiet ones. If you let AI tools or query builders write filters, add "an `$or` with a field and its negation" to the list of shapes you check.
