// @ts-check
import { defineConfig } from 'astro/config';
import mdx from '@astrojs/mdx';
import sitemap from '@astrojs/sitemap';
import { readdirSync, readFileSync } from 'node:fs';

// Draft and future-dated posts are built as unlisted previews; keep them out of the sitemap.
const now = Date.now();
// Last-modified date per post (updatedDate, else pubDate), for <lastmod> in the sitemap.
const postDates = Object.fromEntries(
	readdirSync('./src/content/blog')
		.filter((f) => /\.mdx?$/.test(f))
		.map((f) => {
			const text = readFileSync(`./src/content/blog/${f}`, 'utf8');
			const date = text.match(/^updatedDate:\s*['"]?([0-9-]+)/m)?.[1] ?? text.match(/^pubDate:\s*['"]?([0-9-]+)/m)?.[1];
			return [f.replace(/\.mdx?$/, ''), date];
		})
		.filter(([, date]) => date),
);
// Radar and digest editions are dated by their file name (YYYY-MM-DD.json).
const editionDate = (url) => url.match(/\/(?:radar|digest)\/(\d{4}-\d{2}-\d{2})\/$/)?.[1];

const hiddenSlugs = readdirSync('./src/content/blog')
	.filter((f) => /\.mdx?$/.test(f))
	.filter((f) => {
		const text = readFileSync(`./src/content/blog/${f}`, 'utf8');
		const date = text.match(/^pubDate:\s*['"]?([0-9-]+)/m)?.[1];
		return /^draft:\s*true\s*$/m.test(text) || (date && Date.parse(date) > now);
	})
	.map((f) => f.replace(/\.mdx?$/, ''));

// Site lives at https://prabhudb.com (custom domain; public/CNAME holds the domain).
export default defineConfig({
	site: 'https://prabhudb.com',
	integrations: [
		mdx(),
		sitemap({
			filter: (page) => !hiddenSlugs.some((s) => page.includes(`/blog/${s}/`)) && !page.includes('/search/'),
			serialize: (item) => {
				const slug = item.url.match(/\/blog\/([^/]+)\/$/)?.[1];
				const date = (slug && postDates[slug]) || editionDate(item.url);
				if (date) item.lastmod = new Date(date).toISOString();
				return item;
			},
		}),
	],
	markdown: {
		shikiConfig: { theme: 'github-dark-dimmed', wrap: false },
	},
});
