import rss from '@astrojs/rss';
import { SITE } from '../consts';
import { getPosts } from '../lib/posts';

export async function GET(context) {
	const posts = (await getPosts()).filter((p) => !p.data.draft);
	return rss({
		title: `${SITE.name} · ${SITE.tagline}`,
		description: SITE.description,
		site: new URL(import.meta.env.BASE_URL, context.site).href,
		items: posts.map((post) => ({
			title: post.data.title,
			description: post.data.description,
			pubDate: post.data.pubDate,
			categories: post.data.tags,
			link: `${import.meta.env.BASE_URL.replace(/\/$/, '')}/blog/${post.id}/`,
		})),
	});
}
