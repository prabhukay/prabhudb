import { getCollection, type CollectionEntry } from 'astro:content';

export type Post = CollectionEntry<'blog'>;

/** A post is live when it is not a draft and its pubDate has arrived (checked at build time). */
export function isLive(p: Post): boolean {
	return !p.data.draft && p.data.pubDate.valueOf() <= Date.now();
}

/** Live posts, newest first. Future-dated posts are built as unlisted previews until their date. */
export async function getPosts(): Promise<Post[]> {
	const posts = await getCollection('blog', (p) => isLive(p));
	return posts.sort((a, b) => b.data.pubDate.valueOf() - a.data.pubDate.valueOf());
}

export function readingTime(body: string | undefined): number {
	const words = (body ?? '').trim().split(/\s+/).filter(Boolean).length;
	return Math.max(1, Math.round(words / 220));
}

export function formatDate(d: Date): string {
	return d.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' });
}

export function tagCounts(posts: Post[]): [string, number][] {
	const m = new Map<string, number>();
	for (const p of posts) for (const t of p.data.tags) m.set(t, (m.get(t) ?? 0) + 1);
	return [...m.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

/** Every post including drafts. Drafts get built as unlisted (noindex) preview pages. */
export async function getAllPosts(): Promise<Post[]> {
	const posts = await getCollection('blog');
	return posts.sort((a, b) => b.data.pubDate.valueOf() - a.data.pubDate.valueOf());
}

/** Published posts sharing the most tags with `post`. */
export function relatedPosts(post: Post, pool: Post[], n = 3): Post[] {
	const tags = new Set(post.data.tags);
	return pool
		.filter((p) => p.id !== post.id && isLive(p))
		.map((p) => ({ p, score: p.data.tags.filter((t) => tags.has(t)).length }))
		.filter((x) => x.score > 0)
		.sort((a, b) => b.score - a.score || b.p.data.pubDate.valueOf() - a.p.data.pubDate.valueOf())
		.slice(0, n)
		.map((x) => x.p);
}
