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
