# Techno Tavern Plovdiv

Independent Bulgarian news stream from Plovdiv.

Visit [technotavern.com](https://technotavern.com)

## Local Development

To view the site locally with full functionality:

### Start server locally
```sh
npm run start
```

### Fetch latest news
```sh
npm run fetch-news
```

### Note about file:// protocol
Opening `index.html` directly in your browser (file:// protocol) will fail to load the news feed due to CORS restrictions. Use the local server above to see the actual news.json data.

## Pages

- **News** (`/`): Evening digest of the day's top stories plus a timeline of the latest headlines from 11 sources (auto-updated every 3 hours). `/news/` redirects here; feed data still lives in `news/data/`.
- **Digest archive** (`/obzor/`, `/obzor/YYYY-MM-DD/`): one permanent page per evening digest, generated from `news/data/digests/`. Also published as `/feed.xml` (RSS) and `/news-sitemap.xml` (Google News). `npm run backfill-digests` rebuilds old digests from git history.
- **Blog** (`/blog/`): Mastodon feed from @Technotavern@masto.bg, pre-rendered at build time
- **How it works** (`/about/`)
- **Archive**: Politics (`/politics/`) and Stocks (`/stocks/`). The stock screener is not scheduled: its GitHub Actions workflows were removed and `stocks/data/weekly.json` is the last manual scan (2026-12-07, model v3: fair value from three methods, 30% margin of safety, five safety checks). Rerun with `python3 stocks/undervalued_stocks.py --output stocks/data/weekly.json`.

## Automated Jobs & Schedules

Background cron jobs and Hermes agent tasks are documented in detail in [CRONS.md](./CRONS.md). Project map and rules for AI agents: [AGENTS.md](./AGENTS.md).
