// Article series. Each part is either a published post (by its slug) or a planned title.
// Published parts take their title from the post; planned parts show as "coming next".

export interface SeriesPart {
	slug?: string; // file name in src/content/blog without the extension
	planned?: string; // title of a part that is not written yet
	blurb?: string;
}

export interface Series {
	id: string; // URL: /series/<id>/
	title: string;
	description: string;
	repo?: string; // where the runnable code lives
	parts: SeriesPart[];
}

export const SERIES: Series[] = [
	{
		id: 'python-db-agents',
		title: 'Python for database AI agents',
		description:
			'A hands-on series: build AI agents in Python that work with SQL databases and MongoDB, with guardrails enforced in code and in the database, not in the prompt. Every part has runnable code and tests.',
		repo: 'https://github.com/prabhukay/prabhudb/tree/main/examples/python-db-agents',
		parts: [
			{ slug: 'python-sql-agent-tool-calling', blurb: 'Tool calling, a read-only connection and a SQL guard, on SQLite.' },
			{ slug: 'python-mongodb-agent-pymongo', blurb: 'Safe aggregation pipelines, hidden fields and time limits with PyMongo.' },
			{ slug: 'mongodb-vector-search-runbook-agent', blurb: 'Retrieval over runbooks with MongoDB Vector Search and Voyage embeddings.' },
			{ slug: 'python-mcp-server-database', blurb: 'One read-only MCP server that any agent can use: Claude Code, Claude Desktop, your own.' },
			{ planned: 'Human approval for database changes: an approval queue for agent actions', blurb: 'Guarded actions wait for a person, with the evidence attached.' },
			{ planned: 'Testing database agents: a scripted model, golden questions and pytest', blurb: 'Catch regressions in tools, guards and answers without paying for every run.' },
			{ planned: 'The same retrieval agent on PostgreSQL with pgvector', blurb: 'A side-by-side with Part 3 so you can choose on evidence.' },
			{ planned: 'Agents at scale: async Python, connection pools, timeouts and cost budgets', blurb: 'What changes when fifty agents share one database.' },
		],
	},
];

export function seriesFor(slug: string): { series: Series; index: number } | undefined {
	for (const series of SERIES) {
		const index = series.parts.findIndex((p) => p.slug === slug);
		if (index >= 0) return { series, index };
	}
	return undefined;
}
