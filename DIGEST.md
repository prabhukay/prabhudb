# Tech Digest: how each daily edition is made

One JSON file per day in `src/content/digest/`, named `YYYY-MM-DD.json` (Pacific date). Copy the newest edition as a template. The site, `/digest/` pages and `/digest.xml` feed update automatically on push. This is the broad companion to the AI + DB Radar (`RADAR.md`), which stays focused on databases.

## Schema

```json
{
  "date": "YYYY-MM-DD",
  "headline": "One or two sentences on the day's main themes.",
  "fromBlog": [
    {
      "title": "Title of a PrabhuDB article",
      "url": "https://prabhudb.com/blog/<slug>/",
      "summary": "One or two sentences in our own words on what the reader will learn."
    }
  ],
  "items": [
    {
      "category": "oracle | ai | clouddb | mongodb | goldengate | hana | data | python | etl",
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

Six main topics, in this order: Oracle Database, AI, cloud database services, MongoDB, Oracle GoldenGate and SAP HANA. Three smaller ones (other databases, Python, ETL) take an item only when the news is strong. Skip everything else, including general cloud, security and dev-tool news (the `cloud`, `security` and `dev` keys exist only for older editions).

- `oracle`: Oracle Database releases, release updates and patches, new features (26ai and later), performance, security fixes, Exadata, and well-made how-tos. Public material only: Oracle's blogs, docs and release notes, and practitioner blogs
- `ai`: LLMs, agents, AI tooling and usage trends that matter to people who build with data
- `clouddb`: managed database services: Oracle Autonomous Database and OCI database services, Amazon RDS and Aurora, Azure SQL and Cosmos DB, Google Cloud SQL, AlloyDB and Spanner, and similar. New features, pricing or limit changes, outages with lessons, migration guides
- `mongodb`: MongoDB server, Atlas, drivers, vector search, and well-made guides. Look for one interesting MongoDB item every day (a release, a new Atlas or vector search feature, a performance or schema-design technique, a security fix, a hands-on guide) in the MongoDB blog, release notes, docs and community posts; skip marketing-only posts
- `goldengate`: Oracle GoldenGate and replication: GoldenGate releases, patches and features, OCI GoldenGate, zero-downtime migration, change data capture (Debezium and similar), and practical replication how-tos. Good sources: Oracle's Data Integration blog (blogs.oracle.com/dataintegration), the GoldenGate documentation and release notes, Oracle community and practitioner blogs
- `hana`: SAP HANA and HANA Cloud: releases and support packages, new features, security notes that are public, performance and administration how-tos. Good sources: the SAP Community blogs, SAP HANA Cloud "What's New" pages and the SAP help portal
- `data`: other databases (Postgres, MySQL, SQL Server, lakehouse, vector search, query engines) and how they are run
- `python`: Python language and library releases, data and database libraries, agent frameworks, hands-on tutorials
- `etl`: ETL and ELT, orchestration, streaming and batch pipelines, dbt, Airflow, Spark, Kafka, data quality

Aim for one solid item in each of the six main topics every day, but never force one: leave a topic out when there is nothing worth an engineer's time.

## From PrabhuDB (our own articles)

Every edition features one of the site's own articles in `fromBlog` (two at most), shown above the news as "From PrabhuDB".

- Pick from the published posts in `src/content/blog/` (skip `draft: true` and the post template). The link is `https://prabhudb.com/blog/<file name without .md>/`.
- A post published in the last two days always goes first. Otherwise rotate, favouring the Oracle GoldenGate series (`goldengate-*`) and the MongoDB articles (`mongodb-*`, `python-mongodb-*`), and tie the pick to the day's news when one fits (a GoldenGate release, a MongoDB feature).
- Don't feature the same article again within 10 editions.
- The summary is one or two sentences in our own words on what the reader will learn. Don't count it toward the 6 to 12 news items.

## Rules

- 6 to 12 news items, spread across the categories where there is real news (leave a category out rather than pad it). Prefer items from the last 48 hours; never repeat a URL from the previous 7 editions.
- **Useful tech bites only.** Pick items an engineer can learn from or act on: releases, tools, techniques, vulnerabilities and patches, benchmarks, usage data. Skip country, politics, policy, funding, deal and company-drama news, and don't balance the edition by region or source country.
- Every item links to the original or best available source. Prefer primary sources (vendor and project blogs, advisories, official statements) over aggregators.
- Summaries are written fresh in our own words. No quotes, no copied sentences.
- Verify every claim against a source you opened or a search result. If sources disagree on a number, say "more than" or note the disagreement. Mark unconfirmed reports as unconfirmed.
- Neutral tone. No investment advice, no rumours presented as fact, no political opinions.
- Nothing about the author's employer's internal systems, customers or unreleased plans.
- If a category has nothing worthwhile that day, leave it out rather than padding.
- Validate before pushing: `npm ci && npm run build` must succeed.
