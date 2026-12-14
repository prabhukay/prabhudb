import { getCollection, type CollectionEntry } from 'astro:content';

export type DigestEdition = CollectionEntry<'digest'>;

export const DIGEST_CATEGORIES = {
	ai: 'AI & machine learning',
	cloud: 'Cloud & infrastructure',
	data: 'Data & analytics',
	security: 'Security & reliability',
	dev: 'Developer tools & open source',
} as const;

export async function getDigests(): Promise<DigestEdition[]> {
	const all = await getCollection('digest');
	return all.sort((a, b) => b.data.date.valueOf() - a.data.date.valueOf());
}
