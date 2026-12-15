# Visitor analytics

PrabhuDB uses **Cloudflare Web Analytics**: free, no cookies, no consent banner needed, and it works with GitHub Pages through a small script, so the domain's DNS stays at Porkbun.

It shows page views and visits, top pages, where visitors came from (referrers), **which countries they're in**, and their browsers, operating systems and device types. It also shows page-load speed (Core Web Vitals).

## Switch it on (one time, about 5 minutes)

1. Sign up for a free account at https://dash.cloudflare.com/sign-up (skip any prompt to add a domain or move DNS; you don't need it).
2. In the Cloudflare dashboard, open **Analytics & Logs → Web Analytics** and choose **Add a site**.
3. Enter `prabhudb.com` and pick the option for a site that is **not** proxied through Cloudflare (the JS snippet option). Don't change your nameservers.
4. Cloudflare shows a snippet like `data-cf-beacon='{"token": "abc123..."}'`. Copy just the token value.
5. Paste it into `src/consts.ts`:
   ```ts
   export const ANALYTICS = {
   	cloudflareToken: 'abc123...',
   };
   ```
6. Push to `main`. The site redeploys, and visits start showing in Cloudflare within a few minutes.

The token is public (it appears in every page's HTML), so it's fine to commit it. To switch analytics off, set it back to `''`.

The script loads on every page that uses `src/layouts/Base.astro`, which is every page on the site, Radar and Digest included.

## Search traffic by country (optional)

Cloudflare shows who visits. Search consoles show how people **find** the site: the searches you appear for, clicks, and a country breakdown.

### Google Search Console

The site already carries a Google verification file (`public/googleb8962738315686c9.html`), so prabhudb.com may already be verified.

1. Open https://search.google.com/search-console and check that `prabhudb.com` is listed.
2. If it isn't, add it as a **Domain** property and verify with the DNS TXT record Google gives you, added at Porkbun (**Domain Management → DNS → Add record**, type `TXT`, host blank).
3. Under **Sitemaps**, submit `https://prabhudb.com/sitemap-index.xml`.
4. Country data is under **Performance → Search results → Countries**.

### Bing Webmaster Tools (also feeds DuckDuckGo and Yahoo results)

1. Open https://www.bing.com/webmasters and sign in.
2. Choose **Import from Google Search Console** (quickest), or add `https://prabhudb.com` and verify with the DNS TXT/CNAME record Bing gives you at Porkbun.
3. Submit `https://prabhudb.com/sitemap-index.xml` under **Sitemaps**.
4. Country data is under **Search Performance**.

The sitemap (`/sitemap-index.xml`, built by `@astrojs/sitemap`) and `public/robots.txt` are already in place.

## Not the same thing

GitHub's **Insights → Traffic** page on the repository counts people looking at the code on github.com, not visitors to prabhudb.com.
