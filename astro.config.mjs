// @ts-check
import { defineConfig } from 'astro/config';
import mdx from '@astrojs/mdx';
import sitemap from '@astrojs/sitemap';

// Change `site` to your real domain once you've registered it.
// If you deploy to https://<user>.github.io/<repo>/ without a custom domain,
// also set `base: '/<repo>'`.
export default defineConfig({
	site: 'https://prabhukay.github.io',
	base: '/prabhudb',
	integrations: [mdx(), sitemap()],
	markdown: {
		shikiConfig: { theme: 'github-dark-dimmed', wrap: false },
	},
});
