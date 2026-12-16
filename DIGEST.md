# Tech Digest: how each daily edition is made

One JSON file per day in `src/content/digest/`, named `YYYY-MM-DD.json` (Pacific date). Copy the newest edition as a template. The site, `/digest/` pages and `/digest.xml` feed update automatically on push. This is the broad companion to the AI + DB Radar (`RADAR.md`), which stays focused on databases.

## Schema

```json
{
  "date": "YYYY-MM-DD",
  "headline": "One or two sentences on the day's main themes.",
  "items": [
    {
      "category": "ai | data | python | mongodb | etl",
      "title": "Headline of the source article (may be lightly shortened)",
      "url": "https://original-source",
      "source": "Publication name",
      "summary": "Two or three sentences in our own words: what happened, with the key specifics.",
      "why": "One sentence: why it matters to working engineers."
    }
  ]
}
```

## Categories

Focus on five topics only: AI, databases, Python, MongoDB and ETL. Skip everything else, including general cloud, security and dev-tool news (those keys exist only for older editions).

- `ai`: LLMs, agents, AI tooling and usage trends that matter to people who build with data
- `data`: databases in general (Postgres, MySQL, Oracle, lakehouse, vector search, query engines) and how they are run
- `python`: Python language and library releases, data and database libraries, agent frameworks, hands-on tutorials
- `mongodb`: MongoDB server, Atlas, drivers, vector search, and well-made guides
- `etl`: ETL and ELT, orchestration, streaming and batch pipelines, dbt, Airflow, Spark, Kafka, data quality

## Rules

- 6 to 10 items, spread across the five categories where there is real news (leave a category out rather than pad it). Prefer items from the last 48 hours; never repeat a URL from the previous 7 editions.
- **Useful tech bites only.** Pick items an engineer can learn from or act on: releases, tools, techniques, vulnerabilities and patches, benchmarks, usage data. Skip country, politics, policy, funding, deal and company-drama news, and don't balance the edition by region or source country.
- Every item links to the original or best available source. Prefer primary sources (vendor and project blogs, advisories, official statements) over aggregators.
- Summaries are written fresh in our own words. No quotes, no copied sentences.
- Verify every claim against a source you opened or a search result. If sources disagree on a number, say "more than" or note the disagreement. Mark unconfirmed reports as unconfirmed.
- Neutral tone. No investment advice, no rumours presented as fact, no political opinions.
- Nothing about the author's employer's internal systems, customers or unreleased plans.
- If a category has nothing worthwhile that day, leave it out rather than padding.
- Validate before pushing: `npm ci && npm run build` must succeed.
