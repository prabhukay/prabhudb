---
title: 'How a database ''understands'' meaning: vectors and RAG without the math'
description: 'A plain-language guide to embeddings, similarity search, HNSW and IVF indexes, and retrieval-augmented generation: how a database finds text by meaning instead of keywords, where vectors are stored today, and the mistakes that make AI answers worse.'
pubDate: 2026-12-31
tags: ['ai-agents', 'postgres', 'mongodb']
draft: false
---

Type "my laptop won't turn on" into an old-style search box, and it looks for those exact words. The help article titled "Device does not power up" never shows, because it shares none of them. A person would see at once that they mean the same thing. For most of their history, databases could not.

That has changed, and it is the quiet machinery behind most AI assistants that answer questions about a company's own documents. The database does not understand anything in the human sense. It has been given a clever way to turn meaning into numbers, and a fast way to find numbers that are close together. This post explains both without equations, then shows how they come together in what the industry calls RAG.

## Meaning as a place on a map

Picture a huge map where every sentence ever written has a spot. The rule for placing them is simple: sentences that mean similar things sit near each other. "My laptop won't turn on" and "Device does not power up" are neighbors. "Best pasta recipes" is in a different city.

An **embedding** is the address of a sentence on that map. It is produced by an **embedding model**, a machine learning model trained on large amounts of text to place similar meanings close together. The address is just a list of numbers, the way a spot on a paper map is two numbers, east-west and north-south.

The difference is that real embedding maps have far more than two directions. Oracle's [vector search overview](https://docs.oracle.com/en/database/oracle/oracle-database/26/vecse/overview-ai-vector-search.html) gives examples: the open-source all-MiniLM-L6-v2 model produces 384 numbers per sentence, Cohere's embed-english-v3.0 produces 1,024 and OpenAI's text-embedding-3-large produces 3,072. Each extra direction gives the model more room to separate shades of meaning. Nobody can picture 1,024 directions, but you do not need to. Everything in this post works the same way on a flat two-number map.

A database calls that list of numbers a **vector**, and the rest of this post uses the two words almost interchangeably: the model makes an embedding, and the database stores it as a vector.

## Close means similar

Once every piece of text has an address, "find documents about this question" becomes "find the addresses nearest to the question's address". That is called **similarity search** or **nearest neighbor search**.

There is more than one way to measure "near":

- **Straight-line distance**, the way a crow flies between two points. Often called Euclidean or L2 distance.
- **Cosine distance**, which looks only at direction. Two arrows pointing the same way count as close even if one is longer. It is a common default for text.
- **Inner product**, a related measure that takes both direction and length into account.

You do not need to choose by theory. The embedding model's documentation usually says which one it was built for, and the rule is to use that one consistently.

## A tiny example

Here is the idea in PostgreSQL with the [pgvector](https://github.com/pgvector/pgvector) extension, using three-number vectors made up by hand so you can see them. Real vectors come from a model and are much longer.

```sql
CREATE EXTENSION vector;

CREATE TABLE help_articles (
  id        bigserial PRIMARY KEY,
  title     text,
  embedding vector(3)
);

INSERT INTO help_articles (title, embedding) VALUES
  ('Device does not power up',  '[0.9, 0.1, 0.0]'),
  ('Battery drains overnight',  '[0.7, 0.3, 0.1]'),
  ('Best pasta recipes',        '[0.0, 0.1, 0.9]');

-- "My laptop won't turn on", after the embedding model has turned it into numbers
SELECT title, embedding <=> '[0.8, 0.2, 0.0]' AS distance
FROM   help_articles
ORDER  BY embedding <=> '[0.8, 0.2, 0.0]'
LIMIT  2;
```

The `<=>` operator is pgvector's cosine distance. Its README lists the others: `<->` for straight-line (L2) distance, `<#>` for negative inner product and `<+>` for L1 distance. Smaller numbers mean closer, so `ORDER BY ... LIMIT 2` returns the two nearest articles. With these hand-made numbers, the two hardware articles come back and the pasta recipe does not, which is the whole point: no shared keywords were needed.

## Why exact search gets slow

The query above compares the question with every row in the table. pgvector's README says that by default it "performs exact nearest neighbor search, which provides perfect recall", meaning it never misses the true nearest match. Oracle's documentation on [exact search](https://docs.oracle.com/en/database/oracle/oracle-database/23/vecse/perform-exact-similarity-search.html) describes the same approach, which compares the query "against every other vector", and notes that its perfect quality comes "at the cost of significant search times."

Think of finding the nearest coffee shop by measuring the distance to every coffee shop on the planet. It is accurate, and on a table of a few thousand rows it is fine. At tens of millions of rows, each with hundreds of numbers, it becomes too slow for an assistant that has to answer in a second or two.

## Approximate indexes: a little accuracy for a lot of speed

The fix is an **approximate nearest neighbor index**. It organizes the vectors so a search looks at only a small part of them. The cost is that it can occasionally miss a true nearest match. In pgvector's words, an approximate index "trades some recall for speed", and you "will see different results for queries after adding an approximate index." Two designs dominate.

**HNSW (Hierarchical Navigable Small World).** Picture a road network. The top layer has a few highways linking distant regions. Lower layers add main roads, then local streets. A search starts on the highways, gets close to the right region quickly, then drops down to local streets to finish. The method comes from a [2016 paper by Malkov and Yashunin](https://arxiv.org/abs/1603.09320), which describes "a multi-layer structure consisting from hierarchical set of proximity graphs." pgvector's README says HNSW has a better speed-to-recall trade-off than its IVF index, but slower build times and more memory use.

**IVF (inverted file).** Picture a library that sorts its books into a few hundred sections by topic. To find a book, you go to the few sections that match best and search only those shelves. pgvector describes its version, IVFFlat, as dividing vectors "into lists" and searching "a subset of those lists." It builds faster and uses less memory than HNSW. Because the sections are worked out from the data, the README says to create the index after the table has some data in it.

Both come with a dial. In pgvector, `hnsw.ef_search` (40 by default) sets how many candidates an HNSW search keeps in view, and `ivfflat.probes` (1 by default) sets how many IVF lists are searched. Turn the dial up and recall improves while queries slow down. Oracle lets you state a target accuracy directly in SQL instead, and [MongoDB Vector Search](https://www.mongodb.com/docs/atlas/atlas-vector-search/vector-search-overview/) offers both approximate search, using HNSW, and exact search. The trade-off is the same everywhere.

## RAG: giving the model an open book

A large language model (LLM) answers from what it learned in training. It has never seen your runbooks, your product manuals or last week's policy change, and when it does not know, it may produce a fluent answer that is wrong.

**Retrieval-augmented generation (RAG)** is the fix most teams use. The name comes from a [2020 paper by Lewis and colleagues](https://arxiv.org/abs/2005.11401), which described models that "combine pre-trained parametric and non-parametric memory". In plain words: what the model learned, plus a library it can look things up in. In a typical setup, the database is that library.

It works in two phases.

**Ahead of time:**

1. Split each document into passages, called **chunks**, of a few paragraphs each.
2. Run each chunk through the embedding model.
3. Store the chunk's text, its vector and useful labels (source, date, product) in the database.

**When someone asks a question:**

1. Run the question through the same embedding model.
2. Ask the database for the few chunks nearest to the question.
3. Give those chunks to the LLM along with the question, and tell it to answer from them and say which ones it used.

The model is now taking an open-book exam rather than answering from memory. It can still make mistakes, but its answers can be traced to a passage a person can check. I built a working version of this for database runbooks, first on [MongoDB](/blog/mongodb-vector-search-runbook-agent/) and then on [PostgreSQL with pgvector](/blog/pgvector-runbook-agent-postgresql/).

## Where vectors live

You do not need a special database for this, although you can use one.

| Option | What it is |
|---|---|
| PostgreSQL with pgvector | An extension that adds a `vector` column type, distance operators, and HNSW and IVFFlat indexes |
| Oracle AI Vector Search | A built-in `VECTOR` type, a `VECTOR_DISTANCE` function, and HNSW and IVF indexes |
| MongoDB Vector Search | A vector index that, per its docs, runs "in the same cluster as your app data" and is queried in an aggregation pipeline |
| Dedicated vector databases | Systems built only for storing and searching vectors |

The main argument for keeping vectors in the database you already run is that the search sits next to everything else: the same backups, the same access controls, and the same query, so "nearest chunks, but only from this product and this year" is one request. The argument for a dedicated system is usually scale or specialized features. For most teams starting out, the first argument wins.

## Where it goes wrong

The technology is simple to demo and easy to get subtly wrong. Four mistakes come up again and again.

**Stale embeddings.** A vector is a snapshot of the text at the moment it was embedded. If someone edits a document and nobody re-embeds it, search keeps finding the old meaning. Worse, if you switch to a new embedding model, every stored vector has to be regenerated. Vectors from two different models live on two different maps, and comparing them is meaningless. Record which model made each vector, and treat a model change like a schema migration.

**Bad chunking.** Chunks that are too large blur several topics into one address, so none of them is found reliably. Chunks that are too small lose context: "Restart it afterwards" means nothing without the paragraph before it. There is no universal size. Split on natural boundaries such as headings, and store the title with each chunk so it carries its context.

**Mixing filters with approximate search.** Real questions come with conditions: only this product, only current documents. pgvector's README shows how this bites. With approximate indexes, "filtering is applied *after* the index is scanned", so if a condition matches 10% of rows, an HNSW search with the default settings returns only about 4 matching rows on average, not the 10 or 20 you asked for. Newer pgvector versions add iterative index scans that keep searching until enough rows match. MongoDB lets you index fields for pre-filtering, which applies the condition as part of the search. Whatever you use, test filtered queries specifically.

**Never measuring.** Teams often judge a search system by trying five questions and nodding. Instead, write down a set of real questions with the passages that should come back, and run them every time you change the model, the chunking or the index settings. Compare the approximate results with an exact search to see what the index is missing. Then check the final answers the same way you would check any [AI-generated recommendation](/blog/evaluating-ai-sql-recommendations/): assume the output is plausible, and verify it anyway.

## The takeaway

A database does not understand meaning. It stores addresses on a map that an embedding model drew, and finds the addresses closest to a question. Exact search measures every distance and is slow at scale. Approximate indexes such as HNSW and IVF skip most of the work and accept an occasional miss. RAG puts that search in front of a language model so its answers come from your documents instead of its memory.

None of this requires a new kind of database. It requires the same discipline as any other data system: keep the data fresh, design it for the questions people ask, and measure whether it works.
