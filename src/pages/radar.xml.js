import rss from '@astrojs/rss';
import { SITE } from '../consts';
import { getEditions, longDate, CATEGORIES } from '../lib/radar';

const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

export async function GET(context) {
	const base = import.meta.env.BASE_URL.replace(/\/$/, '');
	const editions = (await getEditions()).slice(0, 30);
	return rss({
		title: `AI + DB Radar · ${SITE.name}`,
		description: 'A daily, curated feed of news and research on AI for databases.',
		site: new URL(import.meta.env.BASE_URL, context.site).href,
		items: editions.map((e) => ({
			title: `AI + DB Radar: ${longDate(e.data.date)}`,
			description: e.data.headline,
			pubDate: e.data.publishedAt ?? e.data.date,
			link: `${base}/radar/${e.id}/`,
			content: e.data.items
				.map((i) => `<p><strong>${esc(CATEGORIES[i.category])}:</strong> <a href="${esc(i.url)}">${esc(i.title)}</a> (${esc(i.source)}). ${esc(i.summary)}${i.why ? ` <em>Why it matters:</em> ${esc(i.why)}` : ''}</p>`)
				.join(''),
		})),
	});
}
