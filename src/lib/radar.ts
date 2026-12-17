import { getCollection, type CollectionEntry } from 'astro:content';

export type Edition = CollectionEntry<'radar'>;

export const CATEGORIES = {
	agents: 'AI agents & LLMs for DB ops',
	python: 'Python for databases & AI agents',
	vendors: 'Vendor & cloud database news',
	replication: 'GoldenGate & replication',
	vector: 'Vector & AI-native databases',
	research: 'Research papers',
} as const;

export async function getEditions(): Promise<Edition[]> {
	const all = await getCollection('radar');
	return all.sort((a, b) => b.data.date.valueOf() - a.data.date.valueOf());
}

export function longDate(d: Date): string {
	return d.toLocaleDateString('en-US', { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric', timeZone: 'UTC' });
}
