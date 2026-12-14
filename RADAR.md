# AI + DB Radar: how each daily edition is made

One JSON file per day in `src/content/radar/`, named `YYYY-MM-DD.json` (Pacific date). Copy the newest edition as a template. The site, home page and `/radar.xml` feed update automatically on push.

## Schema

```json
{
  "date": "YYYY-MM-DD",
  "headline": "One sentence on the day's main theme.",
  "items": [
    {
      "category": "agents | vendors | vector | research",
      "title": "Headline of the source article (may be lightly shortened)",
      "url": "https://original-source",
      "source": "Publication name",
      "summary": "One or two sentences in our own words on why it matters to DBAs / platform engineers."
    }
  ]
}
```

## Categories

- `agents`: AI agents, AIOps and LLMs for database operations (tuning, triage, provisioning, text-to-SQL in ops)
- `vendors`: Oracle, AWS, Azure, Google Cloud, Snowflake, Databricks, Postgres/MySQL ecosystem AI features and releases
- `vector`: vector search, pgvector, vector databases, RAG data infrastructure
- `research`: arXiv, VLDB, SIGMOD, CIDR and similar papers on LLMs + databases or learned database systems

## Rules

- 5 to 10 items. Prefer items published in the last 48 hours; never repeat a URL from the previous 7 editions.
- Every item links to the original source. Prefer primary sources (vendor blogs, docs, release notes, arXiv) over aggregators.
- Summaries are written fresh in our own words. No quotes, no copying sentences from the source.
- Vendor-neutral tone. No opinions on stocks, no rumours presented as fact.
- Nothing about the author's employer's internal systems, customers or unreleased plans.
- If a category has nothing worthwhile that day, leave it out rather than padding.
- Validate before pushing: `npm ci && npm run build` must succeed.
