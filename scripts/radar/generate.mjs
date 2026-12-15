#!/usr/bin/env node
// Writes one AI + DB Radar edition: gathers the past day's items from the feeds in
// config.json, asks Claude to pick and summarize the best ones, validates the result
// and saves src/content/radar/YYYY-MM-DD.json (UTC date).
//
// Usage:
//   node scripts/radar/generate.mjs                 # write today's edition
//   node scripts/radar/generate.mjs --candidates    # only list candidates (no API call, no key needed)
//   node scripts/radar/generate.mjs --dry-run       # call Claude, print the edition, write nothing
//   node scripts/radar/generate.mjs --date 2026-12-16 --force
//
// Needs ANTHROPIC_API_KEY (except with --candidates). Exit codes: 0 written or skipped
// on purpose, 1 error. When running in GitHub Actions it also sets step outputs.

import { readFileSync, writeFileSync, readdirSync, existsSync, appendFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import Anthropic from '@anthropic-ai/sdk';
import { parseFeed, parseHn, buildCandidates, buildPrompt, assembleEdition, checkEditionShape, urlKey, utcDate, OUTPUT_SCHEMA } from './lib.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '../..');
const radarDir = path.join(root, 'src/content/radar');

const args = process.argv.slice(2);
const flag = (n) => args.includes(n);
const opt = (n) => {
	const i = args.indexOf(n);
	return i >= 0 ? args[i + 1] : undefined;
};

const config = JSON.parse(readFileSync(process.env.RADAR_CONFIG ?? path.join(here, 'config.json'), 'utf8'));
const now = new Date();
const date = opt('--date') ?? utcDate(now);
const outFile = path.join(radarDir, `${date}.json`);

function log(...a) {
	console.log(...a);
}

function setOutput(name, value) {
	if (process.env.GITHUB_OUTPUT) appendFileSync(process.env.GITHUB_OUTPUT, `${name}=${value}\n`);
}

function summary(md) {
	if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, md + '\n');
}

async function fetchText(url, { timeoutMs = 20000, accept = 'application/rss+xml, application/atom+xml, application/xml, text/xml, application/json;q=0.9, */*;q=0.8' } = {}) {
	const res = await fetch(url, {
		headers: { 'user-agent': config.userAgent, accept },
		redirect: 'follow',
		signal: AbortSignal.timeout(timeoutMs),
	});
	if (!res.ok) throw new Error(`HTTP ${res.status}`);
	return res.text();
}

async function gather() {
	const raw = [];
	const report = [];
	const sinceSec = Math.floor(now.getTime() / 1000) - config.rules.widenLookbackHours * 3600;
	await Promise.all(
		config.sources.map(async (source) => {
			try {
				let items = [];
				if (source.type === 'hn') {
					for (const q of source.queries ?? []) {
						const u = `https://hn.algolia.com/api/v1/search_by_date?tags=story&hitsPerPage=50&query=${encodeURIComponent(q)}&numericFilters=${encodeURIComponent(`created_at_i>${sinceSec}`)}`;
						items.push(...parseHn(JSON.parse(await fetchText(u)), source.minPoints ?? 0));
					}
				} else {
					items = parseFeed(await fetchText(source.url));
				}
				for (const item of items) raw.push({ source, item });
				report.push(`${source.name}: ${items.length}`);
			} catch (err) {
				report.push(`${source.name}: FAILED (${err.message})`);
			}
		}),
	);
	return { raw, report: report.sort() };
}

function loadRecentEditions() {
	const files = existsSync(radarDir) ? readdirSync(radarDir).filter((f) => /^\d{4}-\d{2}-\d{2}\.json$/.test(f)).sort().reverse() : [];
	const recent = [];
	const seenKeys = new Set();
	for (const f of files) {
		if (f === `${date}.json`) continue;
		const e = JSON.parse(readFileSync(path.join(radarDir, f), 'utf8'));
		if (recent.length < config.rules.dedupeEditions) {
			recent.push({ date: e.date, titles: e.items.map((i) => i.title) });
			for (const i of e.items) {
				const k = urlKey(i.url);
				if (k) seenKeys.add(k);
			}
		}
	}
	return { recent: recent.slice(0, 7), seenKeys };
}

async function linkWorks(url) {
	try {
		const res = await fetch(url, { headers: { 'user-agent': config.userAgent }, redirect: 'follow', signal: AbortSignal.timeout(15000) });
		res.body?.cancel().catch(() => {});
		// 401/403/429 usually mean "bots not welcome", not a dead link; 404/410 mean gone.
		return res.status !== 404 && res.status !== 410;
	} catch {
		return false;
	}
}

async function askClaude(prompt) {
	const client = new Anthropic();
	const stream = client.beta.messages.stream({
		model: config.model,
		max_tokens: config.maxOutputTokens,
		betas: ['server-side-fallback-2026-07-01'],
		fallbacks: 'default',
		thinking: { type: 'adaptive' },
		output_config: {
			effort: config.effort,
			format: { type: 'json_schema', schema: OUTPUT_SCHEMA },
		},
		system: prompt.system,
		messages: [{ role: 'user', content: prompt.user }],
	});
	const msg = await stream.finalMessage();
	const u = msg.usage ?? {};
	log(`Claude: model ${msg.model}, stop ${msg.stop_reason}, input ${u.input_tokens} tokens, output ${u.output_tokens} tokens`);
	setOutput('input_tokens', u.input_tokens ?? 0);
	setOutput('output_tokens', u.output_tokens ?? 0);
	if (msg.stop_reason === 'refusal') throw new Error(`Claude declined the request (${msg.stop_details?.category ?? 'no category'})`);
	if (msg.stop_reason === 'max_tokens') throw new Error('Claude ran out of output tokens; raise maxOutputTokens in config.json');
	const text = msg.content.filter((b) => b.type === 'text').map((b) => b.text).join('');
	return { output: JSON.parse(text), usage: u };
}

async function main() {
	if (existsSync(outFile) && !flag('--force') && !flag('--candidates')) {
		log(`Edition ${date} already exists; nothing to do (use --force to replace it).`);
		setOutput('written', 'false');
		summary(`Radar ${date}: already published, skipped.`);
		return;
	}

	const { recent, seenKeys } = loadRecentEditions();
	const { raw, report } = await gather();
	log('Feeds:\n  ' + report.join('\n  '));

	const base = { now, seenKeys, maxPerSource: config.rules.maxPerSource, maxCandidates: config.rules.maxCandidates, snippetChars: config.rules.snippetChars };
	let candidates = buildCandidates(raw, { ...base, lookbackHours: config.rules.lookbackHours });
	if (candidates.length < config.rules.widenIfFewerThan) {
		log(`Only ${candidates.length} candidates in ${config.rules.lookbackHours}h; widening to ${config.rules.widenLookbackHours}h.`);
		candidates = buildCandidates(raw, { ...base, lookbackHours: config.rules.widenLookbackHours });
	}
	log(`Candidates: ${candidates.length}`);

	if (flag('--candidates')) {
		for (const c of candidates) log(`[${c.id}] ${c.published?.slice(0, 16) ?? '?'}  ${c.sourceName}  ${c.title}\n      ${c.url}`);
		return;
	}

	if (candidates.length < config.rules.minItems) {
		log('Too few candidates to make an edition; skipping today.');
		setOutput('written', 'false');
		summary(`Radar ${date}: skipped, only ${candidates.length} candidates.\n\nFeeds:\n\n- ${report.join('\n- ')}`);
		return;
	}

	if (!process.env.ANTHROPIC_API_KEY && !process.env.ANTHROPIC_AUTH_TOKEN) {
		throw new Error('ANTHROPIC_API_KEY is not set. Add it as a repository secret (see RADAR.md).');
	}

	const prompt = buildPrompt({ config, candidates, recentEditions: recent, date });
	const { output } = await askClaude(prompt);
	log(`Editor notes: ${output.notes}`);

	const publishedAt = new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
	let { ok, problems, edition } = assembleEdition(output, { candidates, config, date, publishedAt, seenKeys });

	if (config.rules.checkLinks && edition.items.length) {
		const checks = await Promise.all(edition.items.map((i) => linkWorks(i.url)));
		const dead = edition.items.filter((_, i) => !checks[i]);
		for (const d of dead) problems.push(`dropped dead link: ${d.url}`);
		edition.items = edition.items.filter((_, i) => checks[i]);
		ok = ok && edition.items.length >= config.rules.minItems;
	}

	if (problems.length) log('Validation notes:\n  ' + problems.join('\n  '));
	const shape = checkEditionShape(edition);
	if (shape.length) {
		problems.push(`shape: ${shape.join(', ')}`);
		ok = false;
	}

	if (!ok) {
		log(`Not publishing: ${edition.items.length} good items (need ${config.rules.minItems}).`);
		setOutput('written', 'false');
		summary(`Radar ${date}: not published, only ${edition.items.length} items passed the checks.\n\n- ${problems.join('\n- ') || 'no details'}\n\nEditor notes: ${output.notes}`);
		return;
	}

	const json = JSON.stringify(edition, null, 2) + '\n';
	if (flag('--dry-run')) {
		log(json);
		setOutput('written', 'false');
		return;
	}
	writeFileSync(outFile, json);
	log(`Wrote ${path.relative(root, outFile)} with ${edition.items.length} items.`);
	setOutput('written', 'true');
	setOutput('file', path.relative(root, outFile));
	summary(`Radar ${date}: published ${edition.items.length} items.\n\n${edition.items.map((i) => `- **${i.category}**: [${i.title}](${i.url}) (${i.source})`).join('\n')}\n\nEditor notes: ${output.notes}`);
}

main().catch((err) => {
	console.error(`Radar generation failed: ${err?.stack ?? err}`);
	if (err instanceof Anthropic.APIError) console.error(`API status ${err.status}`);
	setOutput('written', 'false');
	process.exit(1);
});
