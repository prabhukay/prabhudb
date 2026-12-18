# PrabhuDB — Database field notes

Personal blog of Prabhu Krishnaswamy, built with [Astro](https://astro.build) and hosted free on GitHub Pages.

## Run it locally

You need Node.js 22 or newer.

```bash
npm install
npm run dev        # http://localhost:4321 (drafts are visible here)
npm run build      # production build into dist/
```

The homepage offers two ways into the writing: database engines and subjects. Edit `selectedReads` in `src/pages/index.astro` to change the short reading list. Run `npm run test:publication` to check links and article visibility in the built site.

## Write a post

1. Copy `src/content/blog/post-template.md` to a new file, e.g. `src/content/blog/evaluating-ai-sql-recommendations.md`.
   The file name becomes the URL: `/blog/evaluating-ai-sql-recommendations/`.
2. Edit the front matter (`title`, `description`, `pubDate`, `tags`).
3. Write in Markdown (or `.mdx` if you want components).
4. Set `draft: false` and push to `main`. The site rebuilds and deploys automatically in about a minute.

Published posts appear in the topic directory under their front matter tags. Display names, descriptions and groupings for curated topics live in `src/consts.ts`. The ETL link points to the latest Tech Digest edition that actually covers pipelines.

Republishing a trade article? Add `canonicalURL: 'https://original-url'` so search engines credit the original.

## Daily AI + DB Radar

The Radar at `/radar/` gets a new edition every day from a scheduled Claude run. `.github/workflows/radar.yml` can also write one with the Claude API when started by hand. The schema, categories, rules and the Action's setup are in [RADAR.md](RADAR.md).

## Live site

https://prabhudb.com (repo: https://github.com/prabhukay/prabhudb)

## Publish on GitHub Pages (one-time setup)

1. Create a new **public** repository on GitHub, e.g. `prabhudb`.
2. Push this folder:
   ```bash
   git init && git add . && git commit -m "Launch PrabhuDB"
   git branch -M main
   git remote add origin https://github.com/<your-username>/prabhudb.git
   git push -u origin main
   ```
3. In the repo: **Settings → Pages → Build and deployment → Source: GitHub Actions**.
4. The workflow in `.github/workflows/deploy.yml` builds and deploys on every push.

### Custom domain

1. Buy the domain (e.g. `prabhudb.dev`) from any registrar (Cloudflare, Porkbun, Namecheap, Google/Squarespace).
2. At the registrar, add DNS records:
   - `A` records for the apex (`@`): `185.199.108.153`, `185.199.109.153`, `185.199.110.153`, `185.199.111.153`
   - `CNAME` for `www` → `<your-username>.github.io`
3. In the repo: **Settings → Pages → Custom domain**, enter the domain, then tick **Enforce HTTPS** once it's available.
4. Make sure `public/CNAME`, `site` in `astro.config.mjs` and `public/robots.txt` all use the same domain.

The site runs on the custom domain prabhudb.com. To fall back to github.io: delete `public/CNAME`, set `site: 'https://prabhukay.github.io'` and `base: '/prabhudb'` in `astro.config.mjs`.

## Customize

Everything site-wide is in **`src/consts.ts`**: site name, tagline, LinkedIn/GitHub/email links, newsletter, and topic definitions.

- **Newsletter:** sign up free at [buttondown.com](https://buttondown.com), then set `NEWSLETTER.buttondownUser`. The subscribe form switches on automatically.
- **Book purchase link:** see the comment in `src/pages/books.astro`.
- **Colors and fonts:** top of `src/styles/global.css`.

## Structure

```
src/
  consts.ts              site settings
  content/blog/          posts (Markdown / MDX)
  pages/                 home, blog, tags, books, about, rss.xml, 404
  layouts/Base.astro     header, footer, SEO tags
  components/            post list, newsletter box
  styles/global.css      design
public/                  favicon, CNAME, robots.txt, images
```

## Image and type credits

The [homepage illustration](src/assets/runbook-pipeline.jpg) depicts a possible cloud source for a runbook search pipeline. The linked pgvector walkthrough uses sample runbooks and shows how Python chunks and embeds passages, how PostgreSQL indexes them, and how the assistant cites retrieved text. Astro serves responsive WebP versions.

<details>
<summary>Illustration prompt (built-in ImageGen)</summary>

> A 3:2 landscape editorial illustration for a database engineer’s field notebook. Build a single left-to-right pipeline as a tactile cut-paper relief on dark petrol-teal board. Four large, distinct objects in the central horizontal band: an ivory cloud releasing runbook pages; a copper feed roller dividing a page into neat strips; a stacked teal database cylinder holding index cards; a square inference chip returning one highlighted cream passage with a small source tab. A simple copper trace joins each neighbor in sequence. Three-quarter view, raking side light, visible paper edges, warm amber and ivory highlights. Restrained midcentury engineering-manual art, legible at phone size. No words, numbers, labels, logos, people, dashboards, or glowing effects.

</details>

Space Grotesk is used for headings and Source Sans 3 for body text. Both are hosted locally under the SIL Open Font License. [Space Grotesk](https://fonts.google.com/specimen/Space+Grotesk) · [Source Sans 3](https://fonts.google.com/specimen/Source+Sans+3) · [License files](public/font-licenses/).
