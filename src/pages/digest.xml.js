import rss from '@astrojs/rss';
import { SITE } from '../consts';
import { getDigests, DIGEST_CATEGORIES } from '../lib/digest';
import { longDate } from '../lib/radar';

const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

export async function GET(context) {
	const base = import.meta.env.BASE_URL.replace(/\/$/, '');
	const editions = (await getDigests()).slice(0, 30);
	return rss({
		title: `Tech Digest · ${SITE.name}`,
		description: 'A daily, curated digest of tech news for engineers worldwide.',
		site: new URL(import.meta.env.BASE_URL, context.site).href,
		items: editions.map((e) => ({
			title: `Tech Digest: ${longDate(e.data.date)}`,
			description: e.data.headline,
			pubDate: e.data.date,
			link: `${base}/digest/${e.id}/`,
			content: (e.data.fromBlog ?? [])
				.map((b) => `<p><strong>From PrabhuDB:</strong> <a href="${b.url}">${esc(b.title)}</a>. ${esc(b.summary)}</p>`)
				.join('') + e.data.items
				.map((i) => `<p><strong>${esc(DIGEST_CATEGORIES[i.category])}:</strong> <a href="${i.url}">${esc(i.title)}</a> (${esc(i.source)}${i.region ? ', ' + esc(i.region) : ''}). ${esc(i.summary)}${i.why ? ' Why it matters: ' + esc(i.why) : ''}</p>`)
				.join(''),
		})),
	});
}
