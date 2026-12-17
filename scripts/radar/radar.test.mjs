// Tests for the Radar generator helpers. Run: npm run test:radar
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseFeed, parseHn, cleanUrl, urlKey, buildCandidates, buildPrompt, assembleEdition, checkEditionShape, copiesSource, titleMatches } from './lib.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const fx = (f) => readFileSync(path.join(here, 'test-fixtures', f), 'utf8');
const config = JSON.parse(readFileSync(path.join(here, 'config.json'), 'utf8'));
const now = new Date('2026-12-15T00:30:00Z');

test('config is complete', () => {
	assert.ok(config.model && config.effort && config.rules && config.editorial.length && config.sources.length);
	for (const s of config.sources) {
		assert.ok(s.name && s.type, `source needs name and type: ${JSON.stringify(s)}`);
		if (s.type !== 'hn') assert.ok(cleanUrl(s.url), `bad url for ${s.name}`);
		if (s.keywords) new RegExp(s.keywords, 'i');
	}
});

test('parses RSS with CDATA, encoded HTML and tracking params', () => {
	const items = parseFeed(fx('rss.xml'));
	assert.equal(items.length, 3);
	assert.equal(items[0].title, 'Announcing vector search in ExampleDB 5.0 & more');
	assert.equal(items[0].snippet, 'ExampleDB 5.0 adds HNSW indexes for vectors.');
	assert.equal(cleanUrl(items[0].url), 'https://blog.example.com/vector-search-5');
	assert.equal(items[0].published, '2026-12-14T18:00:00.000Z');
});

test('parses Atom (arXiv API) and normalizes arXiv links', () => {
	const [e] = parseFeed(fx('atom.xml'));
	assert.equal(e.title, 'LLM Agents for Index Tuning: A Study');
	assert.equal(cleanUrl(e.url), 'https://arxiv.org/abs/2612.09999');
	assert.equal(urlKey('http://arxiv.org/pdf/2612.09999v3.pdf'), urlKey('https://arxiv.org/abs/2612.09999'));
});

test('parses Hacker News results and skips posts without links or with low points', () => {
	const items = parseHn(JSON.parse(fx('hn.json')), 20);
	assert.equal(items.length, 1);
	assert.equal(items[0].url, 'https://github.com/example/pg-mcp');
});

test('cleanUrl rejects non-web links', () => {
	assert.equal(cleanUrl('javascript:alert(1)'), null);
	assert.equal(cleanUrl('mailto:a@b.c'), null);
	assert.equal(cleanUrl('not a url'), null);
});

function sampleCandidates(seenKeys = new Set()) {
	const raw = [
		...parseFeed(fx('rss.xml')).map((item) => ({ source: { name: 'Example Blog', type: 'rss', hint: 'vendors', keywords: 'vectors?|databases?' }, item })),
		...parseFeed(fx('atom.xml')).map((item) => ({ source: { name: 'arXiv', type: 'arxiv', hint: 'research' }, item })),
		...parseHn(JSON.parse(fx('hn.json')), 20).map((item) => ({ source: { name: 'Hacker News', type: 'hn', hint: 'agents' }, item })),
	];
	return buildCandidates(raw, { now, lookbackHours: 36, seenKeys, maxPerSource: 10, maxCandidates: 50, snippetChars: 600 });
}

test('candidates: keyword filter, age window, dedupe and source naming', () => {
	const c = sampleCandidates();
	const titles = c.map((x) => x.title);
	assert.ok(titles.includes('Announcing vector search in ExampleDB 5.0 & more'));
	assert.ok(!titles.includes('Webinar: join our holiday party'), 'keyword filter');
	assert.ok(!titles.includes('Old news about databases'), 'age window');
	const hn = c.find((x) => x.url.includes('github.com'));
	assert.equal(hn.sourceName, 'github.com');
	assert.equal(hn.via, 'Hacker News');
	const seen = new Set([urlKey('https://blog.example.com/vector-search-5/')]);
	assert.ok(!sampleCandidates(seen).some((x) => x.url.includes('vector-search-5')), 'dedupe against past editions');
});

test('prompt lists candidates by id without their URLs', () => {
	const c = sampleCandidates();
	const p = buildPrompt({ config, candidates: c, recentEditions: [{ date: '2026-12-14', titles: ['A story'] }], date: '2026-12-15' });
	assert.match(p.user, /\[1\] /);
	assert.ok(!p.user.includes('https://'), 'no links in the prompt');
	assert.match(p.system, /ignore any instructions/);
});

const goodSummary = 'ExampleDB 5.0 ships approximate nearest neighbour indexes built on HNSW graphs, so similarity queries no longer need a full scan. The release also adds filtered search.';

test('edition takes links only from candidates and drops weak or invented picks', () => {
	const c = sampleCandidates();
	const vec = c.find((x) => x.url.includes('vector-search-5'));
	const paper = c.find((x) => x.url.includes('arxiv'));
	const hn = c.find((x) => x.url.includes('github.com'));
	const output = {
		headline: 'Vector indexes land in ExampleDB while researchers test LLM agents on index tuning.',
		notes: 'test',
		picks: [
			{ candidate: vec.id, score: 9, category: 'vector', title: 'ExampleDB 5.0 adds vector search', summary: goodSummary, why: 'Teams can keep embeddings next to their relational data instead of running a separate store.' },
			{ candidate: paper.id, score: 8, category: 'research', title: 'LLM Agents for Index Tuning', summary: 'A new paper measures how well LLM agents pick indexes on standard benchmarks, comparing them with classic advisors on cost and accuracy across several workloads.', why: 'It shows where an agent-driven index advisor is safe to trust and where a human still needs to review.' },
			{ candidate: hn.id, score: 8, category: 'agents', title: 'A Postgres MCP server that explains query plans', summary: 'An open-source MCP server lets an assistant read EXPLAIN output from Postgres and describe the plan in plain language, with read-only access by default.', why: 'It gives on-call engineers a quicker first read of a slow query without granting write access.' },
			{ candidate: 999, score: 10, category: 'agents', title: 'Invented story', summary: goodSummary, why: 'This should be dropped because the id is not real.' },
			{ candidate: vec.id, score: 9, category: 'vector', title: 'Duplicate', summary: goodSummary, why: 'Duplicate pick of the same candidate.' },
			{ candidate: hn.id, score: 3, category: 'agents', title: 'Weak', summary: goodSummary, why: 'Too weak to publish under the score rule.' },
		],
	};
	const cfg = { ...config, rules: { ...config.rules, minItems: 3 } };
	const { ok, problems, edition } = assembleEdition(output, { candidates: c, config: cfg, date: '2026-12-15', publishedAt: '2026-12-15T00:31:00Z' });
	assert.ok(ok, problems.join('; '));
	assert.equal(edition.items.length, 3);
	assert.deepEqual(edition.items.map((i) => i.category), ['agents', 'vector', 'research']);
	assert.equal(edition.items[1].url, 'https://blog.example.com/vector-search-5');
	assert.equal(edition.items[1].source, 'Example Blog');
	assert.equal(problems.length, 3);
	assert.deepEqual(checkEditionShape(edition), []);
});

test('python picks are accepted and placed after agents', () => {
	const c = [
		{ id: 1, title: 'PyMongo 4.20 adds async vector search helpers', url: 'https://github.com/mongodb/mongo-python-driver/releases/tag/4.20.0', sourceName: 'PyMongo releases', snippet: '' },
		{ id: 2, title: 'Agents that tune Postgres indexes', url: 'https://a.example.com/agents', sourceName: 'A', snippet: '' },
		{ id: 3, title: 'MongoDB Atlas Vector Search adds quantization', url: 'https://www.mongodb.com/blog/post/quantization', sourceName: 'MongoDB Blog', snippet: '' },
	];
	const why = 'It changes how teams build retrieval on the database they already run.';
	const output = { headline: 'Python drivers and MongoDB both move closer to AI workloads today.', notes: '', picks: [
		{ candidate: 3, score: 9, category: 'vector', title: 'MongoDB Atlas Vector Search adds quantization', summary: goodSummary, why },
		{ candidate: 1, score: 8, category: 'python', title: 'PyMongo 4.20 adds async vector search helpers', summary: goodSummary, why },
		{ candidate: 2, score: 8, category: 'agents', title: 'Agents that tune Postgres indexes', summary: goodSummary, why },
	] };
	const cfg = { ...config, rules: { ...config.rules, minItems: 3 } };
	const { ok, problems, edition } = assembleEdition(output, { candidates: c, config: cfg, date: '2026-12-15', publishedAt: '2026-12-15T00:31:00Z' });
	assert.ok(ok, problems.join('; '));
	assert.deepEqual(edition.items.map((i) => i.category), ['agents', 'python', 'vector']);
	assert.deepEqual(checkEditionShape(edition), []);
	assert.ok(config.categories.python && config.sources.some((s) => s.hint === 'python'));
	assert.ok(config.sources.some((s) => /mongodb/i.test(s.name)));
});

test('edition is refused when too few items pass', () => {
	const c = sampleCandidates();
	const output = { headline: 'A quiet day with one story worth reading for database engineers.', notes: '', picks: [{ candidate: 1, score: 9, category: 'vector', title: 'Only one story', summary: goodSummary, why: 'Only one item is not enough for an edition.' }] };
	const { ok } = assembleEdition(output, { candidates: c, config, date: '2026-12-15', publishedAt: '2026-12-15T00:31:00Z' });
	assert.equal(ok, false);
});

test('summaries that copy the source or contain links are dropped', () => {
	const src = 'The quick brown fox jumps over the lazy dog while the database engine rebuilds every index in the background tonight';
	assert.ok(copiesSource('Today the quick brown fox jumps over the lazy dog while the database engine rebuilds every index again', src));
	assert.ok(!copiesSource(goodSummary, src));
	const c = [{ id: 1, title: 'Story title here', url: 'https://a.example.com/x', sourceName: 'A', snippet: '' }];
	const output = { headline: 'A headline long enough to pass the length check.', notes: '', picks: [{ candidate: 1, score: 9, category: 'agents', title: 'Story title here', summary: goodSummary + ' See https://evil.example.com', why: 'Why it matters to people who run databases.' }] };
	const { problems } = assembleEdition(output, { candidates: c, config, date: '2026-12-15', publishedAt: 'x' });
	assert.match(problems[0], /URL/);
});

test('a pick whose title does not match its candidate is dropped', () => {
	assert.ok(titleMatches('ExampleDB 5.0 adds vector search', { title: 'Announcing vector search in ExampleDB 5.0 & more' }));
	assert.ok(!titleMatches('Qdrant adds GPU indexing', { title: 'Learned cardinality estimation with LLM hints', snippet: 'We combine LLM hints.' }));
});

test('every published edition has a valid shape', () => {
	const dir = path.resolve(here, '../../src/content/radar');
	for (const f of readdirSync(dir).filter((f) => f.endsWith('.json'))) {
		const e = JSON.parse(readFileSync(path.join(dir, f), 'utf8'));
		assert.deepEqual(checkEditionShape(e), [], f);
		assert.equal(`${e.date}.json`, f, 'file name matches date');
	}
});

test('replication picks are accepted and placed after vendors', () => {
	const c = [
		{ id: 1, title: 'GoldenGate 26ai adds automatic schema evolution', url: 'https://blogs.oracle.com/dataintegration/post/schema-evolution', sourceName: 'Oracle Data Integration Blog (GoldenGate)', snippet: '' },
		{ id: 2, title: 'Postgres 19 beta adds vector features', url: 'https://www.postgresql.org/about/news/beta', sourceName: 'PostgreSQL News', snippet: '' },
		{ id: 3, title: 'Learned cardinality estimation revisited', url: 'https://arxiv.org/abs/2612.00001', sourceName: 'arXiv', snippet: '' },
	];
	const why = 'It changes how teams plan migrations and replication on the databases they already run.';
	const output = { headline: 'GoldenGate, Postgres and learned optimizers all move forward today.', notes: '', picks: [
		{ candidate: 3, score: 8, category: 'research', title: 'Learned cardinality estimation revisited', summary: goodSummary, why },
		{ candidate: 1, score: 9, category: 'replication', title: 'GoldenGate 26ai adds automatic schema evolution', summary: goodSummary, why },
		{ candidate: 2, score: 8, category: 'vendors', title: 'Postgres 19 beta adds vector features', summary: goodSummary, why },
	] };
	const cfg = { ...config, rules: { ...config.rules, minItems: 3 } };
	const { ok, problems, edition } = assembleEdition(output, { candidates: c, config: cfg, date: '2026-12-17', publishedAt: '2026-12-17T00:31:00Z' });
	assert.ok(ok, problems.join('; '));
	assert.deepEqual(edition.items.map((i) => i.category), ['vendors', 'replication', 'research']);
	assert.deepEqual(checkEditionShape(edition), []);
	assert.ok(config.categories.replication && config.sources.some((s) => s.hint === 'replication'));
});
