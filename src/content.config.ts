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
		date: z.coerce.date(),
		headline: z.string(), // one-sentence summary of the day
		items: z.array(
			z.object({
				category: z.enum(['agents', 'vendors', 'vector', 'research']),
				title: z.string(),
				url: z.string().url(),
				source: z.string(),
				summary: z.string(), // one or two sentences, in our own words
			}),
		),
	}),
});

export const collections = { blog, radar };
