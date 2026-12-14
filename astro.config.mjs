// @ts-check
import { defineConfig } from 'astro/config';
import mdx from '@astrojs/mdx';
import sitemap from '@astrojs/sitemap';
import { readdirSync, readFileSync } from 'node:fs';

// Draft and future-dated posts are built as unlisted previews; keep them out of the sitemap.
const now = Date.now();
const hiddenSlugs = readdirSync('./src/content/blog')
	.filter((f) => /\.mdx?$/.test(f))
	.filter((f) => {
		const text = readFileSync(`./src/content/blog/${f}`, 'utf8');
		const date = text.match(/^pubDate:\s*['"]?([0-9-]+)/m)?.[1];
		return /^draft:\s*true\s*$/m.test(text) || (date && Date.parse(date) > now);
	})
	.map((f) => f.replace(/\.mdx?$/, ''));

// Site lives at https://prabhukay.github.io/prabhudb/.
// If you move to a custom domain (e.g. prabhudb.dev): set `site` to it, remove `base`,
// and add public/CNAME containing the domain.
export default defineConfig({
	site: 'https://prabhukay.github.io',
	base: '/prabhudb',
	integrations: [
		mdx(),
		sitemap({
			filter: (page) => !hiddenSlugs.some((s) => page.includes(`/blog/${s}/`)) && !page.includes('/search/'),
		}),
	],
	markdown: {
		shikiConfig: { theme: 'github-dark-dimmed', wrap: false },
	},
});
