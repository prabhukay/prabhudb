import { getCollection, type CollectionEntry } from 'astro:content';

export type DigestEdition = CollectionEntry<'digest'>;

export const DIGEST_CATEGORIES = {
	oracle: 'Oracle Database',
	ai: 'AI & LLMs',
	clouddb: 'Cloud database services',
	mongodb: 'MongoDB',
	goldengate: 'Oracle GoldenGate & replication',
	hana: 'SAP HANA',
	data: 'Other databases',
	python: 'Python',
	etl: 'ETL & data pipelines',
	// Older editions only
	cloud: 'Cloud & infrastructure',
	security: 'Security & reliability',
	dev: 'Developer tools & open source',
} as const;

export async function getDigests(): Promise<DigestEdition[]> {
	const all = await getCollection('digest');
	return all.sort((a, b) => b.data.date.valueOf() - a.data.date.valueOf());
}
