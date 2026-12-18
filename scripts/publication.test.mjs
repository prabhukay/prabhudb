// Run against the built site so the checks include Markdown links and generated routes.
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join, relative, sep } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const output = new URL('../dist/', import.meta.url);
const origin = 'https://prabhudb.com';
const files = readdirSync(output, { recursive: true, withFileTypes: true })
	.filter((entry) => entry.isFile() && entry.name.endsWith('.html'));
const pages = new Map(files.map((entry) => {
	const file = join(entry.parentPath, entry.name);
	const pathname = '/' + relative(fileURLToPath(output), file).split(sep).join('/').replace(/index\.html$/, '');
	return [pathname, readFileSync(file, 'utf8')];
}));

function links(markup, pathname) {
	return Array.from(markup.matchAll(/<a\b[^>]*?\shref="([^"]+)"/gi), ([, href]) => new URL(href, origin + pathname))
		.filter((url) => url.origin === origin);
}

test('internal article, series, topic and tool links resolve in the static build', () => {
	assert.ok(pages.has('/blog/'));
	const broken = new Set();
	for (const [pathname, markup] of pages) {
		for (const url of links(markup, pathname)) {
			if (pages.has(url.pathname) || pages.has(url.pathname + '/')) continue;
			const file = statSync(new URL('.' + url.pathname, output), { throwIfNoEntry: false });
			if (!file?.isFile()) broken.add(pathname + ' → ' + url.pathname);
		}
	}
	assert.deepEqual([...broken], []);
});

test('the homepage and writing archive only recommend published articles', () => {
	for (const pathname of ['/', '/blog/']) {
		const articles = links(pages.get(pathname), pathname).filter((url) => /^\/blog\/.+\/$/.test(url.pathname));
		assert.ok(articles.length > 0, pathname);
		for (const { pathname: article } of articles) {
			assert.doesNotMatch(pages.get(article), /<meta\b[^>]*name="robots"[^>]*content="[^"]*noindex/i, article);
		}
	}
});

test('the homepage introduces database engineering and links to each area of coverage', () => {
	const home = pages.get('/');
	const main = home.match(/<main\b[^>]*>([\s\S]*?)<\/main>/i)?.[1];
	assert.ok(main, 'Homepage main content is missing');
	const headings = [...main.matchAll(/<h1\b[^>]*>([\s\S]*?)<\/h1>/gi)];
	assert.equal(headings.length, 1, 'Expected a single homepage heading');
	const heading = headings[0][1].replace(/<[^>]+>/g, ' ');
	assert.doesNotMatch(heading, /\b(?:GoldenGate|Replicat)\b/i);

	const entries = [...main.matchAll(/<a\b[^>]*?\shref="([^"]+)"[^>]*>([\s\S]*?)<\/a>/gi)]
		.map(([, href, body]) => ({
			url: new URL(href, origin + '/'),
			label: body.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' '),
		}));
	const areas = [/\bOracle\b/i, /\bPostgreSQL\b/i, /\bMongoDB\b/i, /\bGoldenGate\b/i,
		/\bPython\b/i, /\bETL\b/i, /\bAI\b/i, /\bbackups?\b/i, /\brecovery\b/i];
	for (const area of areas) {
		const reachable = entries.some(({ label, url }) => {
			if (!area.test(label) || url.origin !== origin || (url.pathname === '/' && !url.hash)) return false;
			const target = pages.get(url.pathname) ?? pages.get(url.pathname + '/');
			if (!target) return false;
			return !url.hash || target.includes(`id="${decodeURIComponent(url.hash.slice(1))}"`);
		});
		assert.ok(reachable, `No working homepage link labelled for ${area}`);
	}
});

test('the visible Databases row links to GoldenGate beside Oracle Database', () => {
	const row = pages.get('/').match(/<div class="database-links"[^>]*>([\s\S]*?)<\/div>/)?.[1];
	assert.ok(row, 'Expected the Databases row');
	const tags = links(row, '/').map((url) => url.pathname);
	const oracle = tags.indexOf('/tags/oracle/');
	assert.ok(oracle >= 0);
	assert.equal(tags[oracle + 1], '/tags/goldengate/');
});

test('GoldenGate and Python are direct links in both main menus', () => {
	const home = pages.get('/');
	const desktop = home.match(/<nav class="mast-nav"[^>]*>([\s\S]*?)<\/nav>/)?.[1];
	const mobile = home.match(/<div class="mobile-nav-links"[^>]*>([\s\S]*?)<\/div>/)?.[1];
	assert.ok(desktop && mobile, 'Expected both main menus');
	for (const [label, pathname] of [['GoldenGate', '/series/oracle-goldengate/'], ['Python', '/series/python-db-agents/']]) {
		const link = new RegExp('<a\\b[^>]*href="' + pathname + '"[^>]*>' + label + '</a>');
		assert.match(desktop.replace(/<details\b[\s\S]*?<\/details>/g, ''), link);
		assert.match(mobile, link);
		assert.ok(pages.has(pathname), pathname);
	}
});

test('the pipeline illustration links its five captions to the matching topic navigation destinations', () => {
	const main = pages.get('/').match(/<main\b[^>]*>([\s\S]*?)<\/main>/i)?.[1];
	const illustration = main?.match(/<img\b[^>]*\bsrcset="([^"]+)"[^>]*>/i);
	assert.ok(illustration, 'Expected a responsive illustration');
	assert.match(illustration[0], /\balt="[^"]+"/);
	const caption = main.match(/<figcaption\b[^>]*>([\s\S]*?)<\/figcaption>/i)?.[1];
	assert.ok(caption, 'Expected a visible pipeline caption');
	const items = [...caption.matchAll(/<li\b[^>]*>([\s\S]*?)<\/li>/gi)];
	const nav = main.match(/<nav\b[^>]*aria-label="Browse by topic"[^>]*>([\s\S]*?)<\/nav>/i)?.[1];
	assert.ok(nav, 'Expected the homepage topic navigation');
	const topicUrls = new Set(links(nav, '/').map((url) => url.href));
	const captions = items.map(([, item]) => {
		const anchors = links(item, '/');
		assert.equal(anchors.length, 1, item);
		const [destination] = anchors;
		assert.ok(topicUrls.has(destination.href), destination.href);
		assert.ok(pages.has(destination.pathname), destination.pathname);
		const label = item.match(/<a\b[^>]*>\s*<strong\b[^>]*>([^<]+)<\/strong>\s*<span\b[^>]*>[^<]+<\/span>\s*<\/a>/i);
		assert.ok(label, 'Both caption lines should be clickable');
		return [label[1], destination.pathname];
	});
	assert.deepEqual(captions, [
		['Cloud storage', '/tags/cloud/'],
		['GoldenGate', '/tags/goldengate/'],
		['Python ETL', '/tags/python/'],
		['PostgreSQL', '/tags/postgres/'],
		['AI assistant', '/tags/ai-agents/'],
	]);
	assert.ok(links(pages.get('/tags/goldengate/'), '/tags/goldengate/').some((url) => url.pathname.startsWith('/blog/goldengate-')));
	const versions = illustration[1].split(',').map((item) => item.trim().split(/\s+/)[0]);
	assert.ok(versions.length >= 2);
	for (const version of versions) {
		const url = new URL(version, origin);
		assert.equal(url.origin, origin);
		assert.ok(statSync(new URL('.' + url.pathname, output)).size > 0, url.pathname);
	}
});
