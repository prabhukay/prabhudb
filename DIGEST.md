# Tech Digest: how each daily edition is made

One JSON file per day in `src/content/digest/`, named `YYYY-MM-DD.json` (Pacific date). Copy the newest edition as a template. The site, `/digest/` pages and `/digest.xml` feed update automatically on push. This is the broad companion to the AI + DB Radar (`RADAR.md`), which stays focused on databases.

## Schema

```json
{
  "date": "YYYY-MM-DD",
  "headline": "One or two sentences on the day's main themes.",
  "items": [
    {
      "category": "ai | cloud | data | security | dev",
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

- `ai`: models, agents, AI products and usage trends
- `cloud`: cloud providers, infrastructure, GPUs and data centers, sovereignty, quantum
- `data`: databases, lakehouse, streaming, analytics (database-specific items also belong in the Radar)
- `security`: vulnerabilities, major incidents, patches, reliability and outages
- `dev`: open source releases, languages, developer tools

## Rules

- 6 to 10 items. Prefer items from the last 48 hours; never repeat a URL from the previous 7 editions.
- **Useful tech bites only.** Pick items an engineer can learn from or act on: releases, tools, techniques, vulnerabilities and patches, benchmarks, usage data. Skip country, politics, policy, funding, deal and company-drama news, and don't balance the edition by region or source country.
- Every item links to the original or best available source. Prefer primary sources (vendor and project blogs, advisories, official statements) over aggregators.
- Summaries are written fresh in our own words. No quotes, no copied sentences.
- Verify every claim against a source you opened or a search result. If sources disagree on a number, say "more than" or note the disagreement. Mark unconfirmed reports as unconfirmed.
- Neutral tone. No investment advice, no rumours presented as fact, no political opinions.
- Nothing about the author's employer's internal systems, customers or unreleased plans.
- If a category has nothing worthwhile that day, leave it out rather than padding.
- Validate before pushing: `npm ci && npm run build` must succeed.
