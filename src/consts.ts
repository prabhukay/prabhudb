// Everything site-wide lives here. Edit this file to rename the site,
// change links, switch on the newsletter, or switch on analytics.

export const SITE = {
	name: 'PrabhuDB',
	shortName: 'PrabhuDB',
	tagline: 'Field notes on database engineering',
	description:
		'Prabhu Krishnaswamy writes about Oracle, PostgreSQL, MySQL, MongoDB, DynamoDB, Redshift and CockroachDB, with field notes on replication, Python, AI, backup and recovery, and a digest covering ETL.',
	author: 'Prabhu Krishnaswamy',
	locale: 'en_US',
};

export const LINKS = {
	scholar: 'https://scholar.google.com/citations?user=qG4Yl5cAAAAJ',
	// Fill these in (or leave blank to hide them).
	linkedin: '',
	github: 'https://github.com/prabhukay',
	email: '',
};

// Newsletter: create a free account at https://buttondown.com, then put your
// Buttondown username here. Leave blank to show a "coming soon" note instead.
export const NEWSLETTER = {
	buttondownUser: 'prabhu23',
};

// Visitor analytics: Cloudflare Web Analytics (free, no cookies, shows visits,
// top pages and countries). Paste the site token from Cloudflare → Web Analytics
// → prabhudb.com → "Manage site" here. The token is public (it's in every page),
// so it's safe to commit. Leave blank to switch analytics off. See ANALYTICS.md.
export const ANALYTICS = {
	cloudflareToken: '556e00911e1d4328a918aac7dfc31cfb',
};

// Each topic corresponds to a tag in article frontmatter.
export const TOPICS = [
	{ group: 'Database engines', tag: 'oracle', label: 'Oracle Database', blurb: 'Supplemental logging, Data Pump and the SCN that ties a copy to a redo stream.' },
	{ group: 'Database engines', tag: 'postgres', label: 'PostgreSQL', blurb: 'Read a query plan, test a proposed index and search runbooks with pgvector.' },
	{ group: 'Database engines', tag: 'mysql', label: 'MySQL', blurb: 'Read InnoDB from the inside, tune with EXPLAIN ANALYZE and run GTID replication.' },
	{ group: 'Database engines', tag: 'mongodb', label: 'MongoDB', blurb: 'Build aggregation pipelines with PyMongo and retrieve runbooks with vector search.' },
	{ group: 'Database engines', tag: 'dynamodb', label: 'Amazon DynamoDB', blurb: 'Model access patterns, size capacity, find hot keys and write safely with conditions.' },
	{ group: 'Database engines', tag: 'redshift', label: 'Amazon Redshift', blurb: 'Choose distribution and sort keys, load with COPY and tune warehouse queries.' },
	{ group: 'Database engines', tag: 'cockroachdb', label: 'CockroachDB', blurb: 'Ranges and Raft, keys without hotspots, retry loops and multi-region tables.' },
	{ group: 'Database engines', tag: 'sqlite', label: 'SQLite', blurb: 'Restore a snapshot on your laptop or use the SQLite authorizer to restrict a SQL tool.' },
	{ group: 'Languages & tools', tag: 'python', label: 'Python', blurb: 'Database drivers, connection pools and tests you can run with a scripted model.' },
	{ group: 'Languages & tools', tag: 'ai-agents', label: 'AI for database operations', blurb: 'Limit what an agent can execute, check its answers and send risky changes for approval.' },
	{ group: 'Languages & tools', tag: 'goldengate', label: 'Oracle GoldenGate', blurb: 'Follow changes from capture to apply, measure lag and plan a cutover.' },
	{ group: 'Languages & tools', tag: 'emr', label: 'Amazon EMR', blurb: 'Run Spark on EMR or EMR Serverless, land database tables in Iceberg and keep the bill in check.' },
	{ group: 'Database operations', tag: 'backup-recovery', label: 'Backup & recovery', blurb: 'Restore a copy and reconcile it against a transaction the application acknowledged.' },
	{ group: 'Database operations', tag: 'sql-tuning', label: 'SQL tuning', blurb: 'Check query semantics, test an index and measure what the optimizer actually does.' },
	{ group: 'Database operations', tag: 'troubleshooting', label: 'Production troubleshooting', blurb: 'Find the blocker in a hung database, free a stuck archiver and read an ORA-00600.' },
	{ group: 'Database operations', tag: 'observability', label: 'Observability', blurb: 'Set seasonal alert thresholds and measure replication lag with heartbeats.' },
	{ group: 'Database operations', tag: 'dataops', label: 'DataOps', blurb: 'Check what arrived after an initial load, a schema change or a restore.' },
	{ group: 'Database operations', tag: 'cloud', label: 'Cloud & migration', blurb: 'Move a live database, plan the cutover and keep a path back.' },
	{ group: 'Database operations', tag: 'autonomous-db', label: 'Autonomous databases', blurb: 'Detect abnormal database behavior and decide when an automated runbook can act.' },
];
