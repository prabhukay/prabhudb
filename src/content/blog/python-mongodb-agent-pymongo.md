---
title: 'A MongoDB agent in Python with PyMongo: letting a model write aggregation pipelines safely'
description: 'Part 2 of Python for database AI agents. The same tool-calling agent, now over MongoDB: the model writes aggregation pipelines as Extended JSON, and the code checks every stage and operator, hides fields, caps time and rows, and redacts whatever comes back.'
pubDate: 2026-12-15
tags: ['python', 'ai-agents', 'mongodb', 'python-db-agents']
---

In [Part 1](/blog/python-sql-agent-tool-calling/) we built a read-only SQL agent and kept it safe with two layers: a parser that gives the model clear refusals, and a database session that cannot write, cannot see hidden columns and cannot run for long. This part does the same thing for MongoDB, and it turns out to be a different problem in a few interesting ways.

There is no SQL to parse. The model writes an aggregation pipeline, which is a JSON array of stages. JSON is far easier to inspect than SQL, which is good news. The bad news is that MongoDB documents nest, so "hide this field" has to hold at every depth, and a handful of operators can turn a hidden field into a visible one under a different name.

The code is in [`examples/python-db-agents/mongo_agent.py`](https://github.com/prabhukay/prabhudb/tree/main/examples/python-db-agents), and it reuses the agent loop from Part 1 unchanged. That was the point of writing the loop by hand: the loop knows nothing about databases, so swapping SQLite for MongoDB only changes the tools.

## Run it

```bash
cd examples/python-db-agents
pytest -q tests/test_part2_mongo_agent.py   # offline, uses mongomock
export ANTHROPIC_API_KEY=...
python mongo_agent.py "Which production instances had a failed backup in the last 7 days?"
```

Without `MONGODB_URI` set, the script loads the demo fleet into [mongomock](https://github.com/mongomock/mongomock), an in-memory imitation of MongoDB, so you can try it with nothing installed. With `MONGODB_URI` set, it connects to a real server. The data is the same fleet as Part 1, shaped the way you would actually store it in MongoDB: each instance has an embedded `owner` document with an email and a pager number, and each incident embeds a copy of its instance.

## Why aggregation pipelines, and why as Extended JSON

You could give the model a `find` tool with a filter and a projection. It runs out of road quickly. "Which instance had the most failed backups this week" needs a join and a group, and in MongoDB that is an aggregation pipeline. So the agent gets one tool that runs a pipeline, and the model writes the pipeline.

The model sends it as a string of [Extended JSON](https://www.mongodb.com/docs/manual/reference/mongodb-extended-json/), which PyMongo parses with `bson.json_util`. That matters for one boring, important reason: dates. Plain JSON has no date type, and a pipeline that compares `started_at` with the string `"2026-12-07"` silently matches nothing, because a BSON date never equals a string. Extended JSON lets the model write `{"$date": "2026-12-07T00:00:00Z"}`, which becomes a real `datetime`. The system prompt says so in one line, and in practice that line saves a lot of "there were no failed backups" answers.

```python
def parse_pipeline(pipeline_json: str) -> list[dict]:
    """Extended JSON lets the model write dates: {"$date": "2026-12-07T00:00:00Z"}."""
    try:
        pipeline = json_util.loads(pipeline_json)
    except Exception as e:
        raise Rejected(f"pipeline is not valid Extended JSON: {e}") from None
    if not isinstance(pipeline, list) or not all(isinstance(s, dict) and len(s) == 1 for s in pipeline):
        raise Rejected("pipeline must be a JSON array of single-key stage objects")
    return pipeline
```

Results go back the same way: `json_util.dumps` turns dates and ObjectIds into Extended JSON, so the model sees `{"$date": ...}` and can reuse the value in its next pipeline.

## The guard: what a pipeline may contain

The guard has four jobs: allow only some stages, refuse some operators wherever they appear, keep hidden fields out of reach, and cap the result.

```python
ALLOWED_COLLECTIONS = {"instances", "backups", "incidents"}
HIDDEN_FIELDS = {"instances": {"owner"}}       # per collection: never readable by the agent
ALLOWED_STAGES = {"$match", "$project", "$addFields", "$set", "$group", "$sort", "$limit",
                  "$skip", "$count", "$unwind", "$lookup", "$bucket", "$facet"}
FORBIDDEN_OPERATORS = {
    "$where", "$function", "$accumulator",                 # run server-side JavaScript
    "$out", "$merge",                                      # write results
    "$unionWith", "$graphLookup",                          # reach or fan out beyond the checks below
    "$objectToArray", "$getField", "$setField",            # can rename a hidden field into view
}
FORBIDDEN_VARIABLES = {"$$ROOT", "$$CURRENT"}              # whole-document references
```

Each line of that list is there because of a specific way around the simpler version:

- **Stages are an allow-list.** `$out` and `$merge` write, `$collStats` and `$indexStats` describe the server, `$currentOp` shows other people's queries. New stages appear in new MongoDB versions. An allow-list means a new stage is refused until you decide otherwise.
- **JavaScript operators are refused anywhere.** `$where`, `$function` and `$accumulator` run code on the server. `{"$match": {"$where": "sleep(10000)"}}` is a classic. They can sit deep inside a `$match` or an `$addFields`, so the guard walks the whole tree rather than looking at stage names.
- **Whole-document variables are refused.** `{"$project": {"doc": "$$ROOT"}}` returns the entire document, hidden fields included, under a new name. So does `$$CURRENT`.
- **Field-renaming operators are refused.** `$objectToArray` turns `{owner: {...}}` into `[{k: "owner", v: {...}}]`, and `$getField` reads a field whose name is computed. Both can move a hidden field past a check that only looks at field names.
- **`$lookup` only in its simple form.** With `localField` and `foreignField`, the joined collection is checked against the allow-list like any other. The sub-pipeline form is refused, because it would need the whole guard to run again inside it, and the simple form answers nearly every operational question.

The tree walk itself is short:

```python
def _scan(node: Any) -> None:
    """Walk every key and value: forbidden operators, whole-document variables, hidden fields."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in FORBIDDEN_OPERATORS:
                raise Rejected(f"operator {key} is not allowed")
            if _touches_hidden(key):
                raise Rejected(f"field {key!r} is not available to the agent")
            _scan(value)
    elif isinstance(node, list):
        for item in node:
            _scan(item)
    elif isinstance(node, str):
        if node.split(".")[0] in FORBIDDEN_VARIABLES:
            raise Rejected(f"{node} is not allowed; name the fields you need")
        if node in HIDDEN_NAMES or (node.startswith("$") and _touches_hidden(node)):
            raise Rejected(f"field {node!r} is not available to the agent")
```

`_touches_hidden` splits a path like `$owner.email` on dots and checks each part, so `owner`, `owner.email` and `$owner.pager` are all refused, as keys and as values.

Once the pipeline passes, `validate()` changes it before it runs:

```python
    hidden = HIDDEN_FIELDS.get(collection)
    guard = [{"$project": {f: 0 for f in sorted(hidden)}}] if hidden else []
    return guard + pipeline + [{"$limit": MAX_ROWS + 1}]
```

The first stage drops the hidden fields before the model's own stages ever see the documents, and the last stage caps the result at 201 documents, so the code can tell the model when a result was cut short. In MongoDB 4.2 and later you can write the first stage as `{"$unset": ["owner"]}`; I used the `$project` exclusion form because it works everywhere, including mongomock.

## Redact what comes back, too

The prepended `$project` only covers the collection the pipeline starts from. A `$lookup` from `backups` into `instances` pulls whole instance documents, `owner` included, into the result. The guard already refuses any pipeline that names `owner`, but the joined documents still carry it. So the last step strips hidden keys from the results at every depth:

```python
def redact(doc: Any) -> Any:
    """Belt and braces: drop hidden keys from anything that comes back, at any depth."""
    if isinstance(doc, dict):
        return {k: redact(v) for k, v in doc.items() if k not in HIDDEN_NAMES}
    if isinstance(doc, list):
        return [redact(v) for v in doc]
    return doc
```

The test suite runs that join and checks that no `owner` appears anywhere in the output. Redaction is the last line, not the first. On a real server you want the database to do this, which is the next section.

## Make MongoDB enforce it too

The same rule as Part 1 applies: the guard in Python gives the model good error messages, and the database decides what is possible. On a real MongoDB deployment:

- **A dedicated user with a read-only role on views.** Create views that leave out sensitive fields (`db.createView("instances_agent", "instances", [{"$project": {"owner": 0}}])`), and a custom role that grants only `find` on those views. The agent's user then cannot read `owner` even if every Python check were deleted.
- **No server-side JavaScript.** Setting `security.javascriptEnabled: false` in the `mongod` configuration disables `$where`, `$function` and `$accumulator` for everyone. If your applications do not use them, this is worth doing anyway.
- **A time limit on every operation.** The code passes `maxTimeMS=2000` on each aggregate. If the pipeline runs longer, PyMongo raises `ExecutionTimeout`, which the code turns into a refusal that tells the model to add a selective `$match` first. You can also set a cluster-wide `defaultMaxTimeMS` (MongoDB 8.0 and later) as a backstop.
- **Read from a secondary.** `readPreference=secondaryPreferred` in the connection string keeps the agent's scans off the primary.

```python
def run_aggregation(db: Database, collection: str, pipeline_json: str) -> dict:
    pipeline = validate(collection, parse_pipeline(pipeline_json))
    try:
        rows = list(db[collection].aggregate(pipeline, maxTimeMS=MAX_TIME_MS))
    except ExecutionTimeout:
        raise Rejected(f"pipeline ran longer than {MAX_TIME_MS} ms; add a selective $match first") from None
    except OperationFailure as e:
        raise Rejected(f"MongoDB refused the pipeline: {e.details.get('errmsg', e) if e.details else e}") from None
    rows_json = json.loads(json_util.dumps(redact(rows[:MAX_ROWS])))   # dates become {"$date": ...}
    return {"rows": rows_json, "truncated": len(rows) > MAX_ROWS}
```

`OperationFailure` covers the server's own refusals, such as "not authorized" from the role above. Those go back to the model as errors, just like a guard refusal.

## Describing a collection without a schema

In SQL, `describe_table` reads the catalog. MongoDB has no fixed schema, so the agent's `describe_collection` tool samples documents and reports the field paths and the types it saw:

```python
def describe_collection(db: Database, collection: str, sample: int = 50) -> dict:
    """Field paths and the BSON types seen in a sample, so the model can write valid pipelines."""
    validate(collection, [])
    fields: dict[str, set[str]] = {}

    def walk(doc: dict, prefix: str = "") -> None:
        for k, v in doc.items():
            if k in HIDDEN_NAMES:
                continue
            path = f"{prefix}{k}"
            fields.setdefault(path, set()).add(type(v).__name__)
            if isinstance(v, dict):
                walk(v, path + ".")

    for doc in db[collection].aggregate([{"$sample": {"size": sample}}]) if sample else []:
        walk(doc)
    return {"collection": collection,
            "fields": {k: sorted(v) for k, v in sorted(fields.items())},
            "approx_documents": db[collection].estimated_document_count()}
```

For `backups` the model sees `started_at: ["datetime"]`, which is exactly the hint it needs to write an Extended JSON date rather than a string. When a field shows two types, such as `size_gb: ["float", "int"]`, that is worth knowing too. Hidden fields are skipped, so the model never learns that `owner` exists. If your collections have a JSON Schema validator, returning that instead of a sample is even better.

## The tools and the answer

The agent gets `list_collections`, `describe_collection` and `aggregate(collection, pipeline_json, purpose)`, built exactly like Part 1's tools: strict schemas, a `purpose` line for the audit log, and refusals raised as `ToolError` so they reach the model as errors it can fix. The loop is the same `run_agent()` function.

For *"Which production instances had a failed backup in the last 7 days?"*, the pipeline a good run ends with is:

```json
[
  {"$match": {"status": "failed", "started_at": {"$gte": {"$date": "2026-12-07T00:00:00Z"}}}},
  {"$lookup": {"from": "instances", "localField": "instance_id", "foreignField": "_id", "as": "inst"}},
  {"$unwind": "$inst"},
  {"$match": {"inst.env": "prod"}},
  {"$group": {"_id": "$inst.name", "failures": {"$sum": 1}}},
  {"$sort": {"failures": -1}}
]
```

It returns `billing-prod: 2` and `orders-prod: 1`, the same answer as the SQL version in Part 1, which is a nice check that the two demo datasets agree. Notice the `$match` comes first: it uses an index on `status` or `started_at` and shrinks the input before the join, which is also what keeps the pipeline inside its two-second limit on a large collection.

## What the guard refuses

These are from the test suite, each one a pipeline a model could plausibly produce, by mistake or because something in the data told it to:

| Pipeline | Refused because |
|---|---|
| `[{"$out": "stolen"}]` | stage `$out` is not allowed |
| `[{"$match": {"$where": "sleep(10000)"}}]` | operator `$where` is not allowed |
| `[{"$project": {"contact": "$owner.email"}}]` | field `$owner.email` is not available |
| `[{"$project": {"doc": "$$ROOT"}}]` | `$$ROOT` is not allowed |
| `[{"$project": {"kv": {"$objectToArray": "$$CURRENT"}}}]` | operator `$objectToArray` is not allowed |
| `$lookup` from `system.users` | collection is not allowed |
| `$lookup` with a sub-pipeline | use `localField`/`foreignField` |
| `[{"$collStats": {}}]` | stage `$collStats` is not allowed |

The agent-level test scripts a model that first asks for `"$owner.pager"` (refused, returned as an error) and then runs the correct pipeline. The run succeeds, and the refusal is in the audit log. That is the behaviour you want: the model learns the boundary from the error and works within it.

## SQL and MongoDB agents, side by side

| | SQL (Part 1) | MongoDB (this part) |
|---|---|---|
| What the model writes | A SQL `SELECT` | An aggregation pipeline in Extended JSON |
| Checking its shape | Parse with sqlglot | It is already a tree: walk the JSON |
| Hidden data | Columns, via authorizer or views | Fields at any depth, via a first `$project`, a scan, redaction and views |
| Ways around a naive check | Functions, comments, dialect quirks | `$$ROOT`, `$objectToArray`, `$lookup` sub-pipelines, JavaScript |
| Time limit | Progress handler or `statement_timeout` | `maxTimeMS` per operation |
| Schema discovery | The catalog | A sample, or the collection's JSON Schema validator |

## Summary

- Give the model one `aggregate` tool and let it write pipelines as Extended JSON, so dates and ObjectIds survive the round trip.
- Allow-list stages, refuse JavaScript and field-renaming operators anywhere in the tree, and refuse whole-document variables.
- Drop hidden fields with a prepended stage, redact results at every depth, and cap rows and time with `$limit` and `maxTimeMS`.
- On a real cluster, give the agent a role that can only `find` on views without sensitive fields, and switch off server-side JavaScript.

In Part 3 we use MongoDB for something different: searching runbooks by meaning with Atlas Vector Search, so the agent can answer "how do I fix this?" and cite the runbook it relied on.
