// Everything site-wide lives here. Edit this file to rename the site,
// change links, switch on the newsletter, or switch on analytics.

export const SITE = {
	name: 'PrabhuDB',
	shortName: 'PrabhuDB',
	tagline: 'Where databases meet AI & cloud',
	description:
		'Practical writing on databases, AI and cloud: autonomous provisioning, agentic DBOps, anomaly detection, LLM-assisted SQL tuning and DataOps and cloud migration. By Prabhu Krishnaswamy.',
	author: 'Prabhu Krishnaswamy',
	locale: 'en_US',
};

// Use the file name of a published article, without its extension.
export const FEATURED_POST = 'goldengate-how-it-works';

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
	buttondownUser: '',
};

// Visitor analytics: Cloudflare Web Analytics (free, no cookies, shows visits,
// top pages and countries). Paste the site token from Cloudflare → Web Analytics
// → prabhudb.com → "Manage site" here. The token is public (it's in every page),
// so it's safe to commit. Leave blank to switch analytics off. See ANALYTICS.md.
export const ANALYTICS = {
	cloudflareToken: '556e00911e1d4328a918aac7dfc31cfb',
};

// Topics shown on the home page. `tag` must match the tags you use in posts.
export const TOPICS = [
	{ tag: 'ai-agents', label: 'AI agents for DBOps', blurb: 'Agents that fix the known, escalate the new, and know the difference.' },
	{ tag: 'autonomous-db', label: 'Autonomous databases', blurb: 'Provisioning, patching and scaling without a human in the loop.' },
	{ tag: 'observability', label: 'Health & anomaly detection', blurb: 'Telemetry, baselines and alerts that mean something.' },
	{ tag: 'sql-tuning', label: 'LLM-assisted SQL tuning', blurb: 'Using models to tune queries, and checking their work.' },
	{ tag: 'dataops', label: 'DataOps & pipelines', blurb: 'ETL, compliance and the discipline that keeps data trustworthy.' },
	{ tag: 'cloud', label: 'Cloud databases & migration', blurb: 'Running databases in the cloud, and getting them there from on-prem.' },
	{ tag: 'goldengate', label: 'Oracle GoldenGate replication', blurb: 'Change data capture, migration and active-active replication with GoldenGate.' },
];
