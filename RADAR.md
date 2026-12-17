# AI + DB Radar: how each daily edition is made

One JSON file per day in `src/content/radar/`, named `YYYY-MM-DD.json` (UTC date). The site, home page and `/radar.xml` feed update automatically on push.

## Who writes the daily edition

A scheduled Claude run writes each day's edition around 00:15 UTC (4:15 PM Pacific, 5:45 AM in India), following the schema, categories and rules in this file, and pushes it to `main`. You can still add or edit an edition by hand.

The GitHub Action below can do the same job with the Claude API, but it has no schedule, so the two never publish twice. Use it for manual runs, or switch the daily job over to it by adding the API key and restoring the cron line noted at the top of `.github/workflows/radar.yml`.

## The GitHub Action (optional, needs an API key)

`.github/workflows/radar.yml`, when started from the Actions tab:

1. Reads the feeds listed in `scripts/radar/config.json` (vendor blogs, arXiv, community sources) and keeps items from the last 36 hours (72 if it's a slow day) that haven't appeared in the last 14 editions.
2. Sends the candidates to Claude (`claude-opus-5-5`) with the editorial rules from the config. Claude scores each one, drops weak items rather than filling a quota, and writes a 2 to 3 sentence summary plus a "why it matters" line for each pick.
3. Checks the result before anything is published:
   - every link comes from the fetched feeds, never from Claude, and each pick's title has to match the feed item it points at
   - links that return 404 are dropped
   - summaries that copy the source text or contain links are dropped
   - picks below the minimum score are dropped
   - if fewer than 4 items survive, nothing is published that day
4. Saves the edition, builds the site to make sure it still works, commits to `main` and starts the Pages deploy.

Each run's summary on the Actions tab lists what was published or why the day was skipped.

**Setup, only if you use the Action:** in the repo, go to **Settings → Secrets and variables → Actions → New repository secret**, name it `ANTHROPIC_API_KEY` and paste a key from the Claude Console (console.anthropic.com → API keys). Never put the key in a file or a commit.

**Run it by hand:** Actions tab → "AI + DB Radar (manual)" → Run workflow. Tick "dry run" to see the edition in the log without publishing, or "force" to replace today's edition.

**Locally:**

```bash
npm ci
npm run radar:candidates          # list today's candidates; no API key needed
ANTHROPIC_API_KEY=... npm run radar -- --dry-run   # print the edition without saving
npm run test:radar                # tests for the generator
```

**Tuning it** (all in `scripts/radar/config.json`):

- `sources`: add or remove feeds. Each has a `name` (shown as the source), `url`, a `hint` category, a `region`, and optional `keywords` (a regex; only matching items are kept, useful for broad news feeds). The `hn` source searches Hacker News for its `queries` and keeps stories with at least `minPoints`.
- `editorial`: the selection rules Claude follows. Plain sentences; edit freely.
- `rules`: `minItems` / `maxItems` per edition, `minScore` (1 to 10), look-back windows, how many past editions to dedupe against, and `checkLinks`.
- `model` and `effort`: the Claude model and how hard it thinks (`high` by default).

**Cost:** each run sends roughly 15k to 30k tokens of candidates and gets a few thousand back, so expect about $0.15 to $0.45 a day on `claude-opus-5-5`, or roughly $5 to $14 a month. Each run's log prints the exact token counts.

## Time zones

Editions are dated in UTC. Each edition stores `publishedAt` (UTC), and the Radar pages show it, and the daily schedule, in each reader's own time zone and locale, with UTC as the fallback when JavaScript is off.

## Schema

```json
{
  "date": "YYYY-MM-DD",
  "publishedAt": "YYYY-MM-DDTHH:MM:SSZ (optional, UTC)",
  "headline": "One sentence on the day's main theme.",
  "items": [
    {
      "category": "agents | python | vendors | replication | vector | research",
      "title": "Headline of the source article (may be lightly shortened)",
      "url": "https://original-source",
      "source": "Publication name",
      "summary": "Two or three sentences in our own words: what happened, with the key specifics.",
      "why": "Optional. One sentence on why it matters to DBAs and data engineers."
    }
  ]
}
```

## Categories

- `agents`: AI agents, AIOps and LLMs for database operations (tuning, triage, provisioning, text-to-SQL in ops)
- `python`: Python for databases and AI agents: drivers and ORMs (SQLAlchemy, psycopg, python-oracledb, PyMongo), agent frameworks with SQL, MongoDB and vector stores (LangChain, LlamaIndex), MCP servers for databases, text-to-SQL libraries and hands-on tutorials
- `vendors`: Oracle, AWS, Azure, Google Cloud, MongoDB, Snowflake, Databricks, Postgres/MySQL ecosystem AI features and releases
- `replication`: Oracle GoldenGate (releases, features, OCI GoldenGate, migration and replication how-tos), plus change data capture and database replication more broadly. GoldenGate items count even without an AI angle; include one when there is a strong one, never force it
- `vector`: vector search, pgvector, MongoDB Atlas Vector Search, vector databases, RAG data infrastructure
- `research`: arXiv, VLDB, SIGMOD, CIDR and similar papers on LLMs + databases or learned database systems

## Rules

- 4 to 6 items (the automation aims for 5 to 6 and never pads). Prefer items published in the last 36 hours; never repeat a URL from the previous 14 editions.
- Every item links to the original source. Prefer primary sources (vendor blogs, docs, release notes, arXiv) over aggregators.
- Summaries are written fresh in our own words. No quotes, no copying sentences from the source.
- Vendor-neutral tone. No opinions on stocks, no rumours presented as fact.
- Nothing about the author's employer's internal systems, customers or unreleased plans.
- If a category has nothing worthwhile that day, leave it out rather than padding.
- Validate before pushing: `npm ci && npm run build` must succeed.
