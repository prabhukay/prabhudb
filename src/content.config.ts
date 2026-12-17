import { defineCollection } from 'astro:content';
import { glob } from 'astro/loaders';
import { z } from 'astro/zod';

const blog = defineCollection({
	loader: glob({ base: './src/content/blog', pattern: '**/[^_]*.{md,mdx}' }),
	schema: z.object({
		title: z.string(),
		description: z.string(),
		pubDate: z.coerce.date(),
		updatedDate: z.coerce.date().optional(),
		tags: z.array(z.string()).default([]),
		draft: z.boolean().default(false),
		// Optional: where this was first published (e.g. a trade outlet).
		canonicalURL: z.string().url().optional(),
	}),
});

// Daily "AI + DB Radar" editions: one JSON file per day, e.g. 2026-12-14.json.
const radar = defineCollection({
	loader: glob({ base: './src/content/radar', pattern: '*.json' }),
	schema: z.object({
		date: z.coerce.date(), // edition date (UTC)
		publishedAt: z.coerce.date().optional(), // exact publish time (UTC); shown in each reader's own time zone
		headline: z.string(), // one-sentence summary of the day
		items: z.array(
			z.object({
				category: z.enum(['agents', 'python', 'vendors', 'replication', 'vector', 'research']),
				title: z.string(),
				url: z.string().url(),
				source: z.string(),
				summary: z.string(), // two or three sentences, in our own words
				why: z.string().optional(), // one sentence: why it matters to DBAs and data engineers
			}),
		),
	}),
});

// Daily "Tech Digest" editions: broad tech news from around the world, one JSON file per day.
const digest = defineCollection({
	loader: glob({ base: './src/content/digest', pattern: '*.json' }),
	schema: z.object({
		date: z.coerce.date(),
		headline: z.string(),
		items: z.array(
			z.object({
				category: z.enum(['oracle', 'ai', 'clouddb', 'mongodb', 'goldengate', 'hana', 'data', 'python', 'etl', 'cloud', 'security', 'dev']),
				title: z.string(),
				url: z.string().url(),
				source: z.string(),
				summary: z.string(),
				why: z.string().optional(), // one sentence: why it matters to practitioners
			}),
		),
		// "From PrabhuDB": one or two of the site's own articles, shown above the news
		fromBlog: z
			.array(
				z.object({
					title: z.string(),
					url: z.string().url().refine((u) => u.startsWith('https://prabhudb.com/blog/'), {
						message: 'fromBlog links must point to a https://prabhudb.com/blog/ article',
					}),
					summary: z.string(),
				}),
			)
			.max(2)
			.optional(),
	}),
});

export const collections = { blog, radar, digest };
