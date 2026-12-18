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

/** Uses the newest-first editions returned by getDigests(). */
export function latestEtlPath(editions: DigestEdition[]): string | undefined {
	const edition = editions.find((edition) => edition.data.items.some((item) => item.category === 'etl'));
	return edition && `/digest/${edition.id}/#etl`;
}
