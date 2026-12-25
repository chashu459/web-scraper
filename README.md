# Web Scraper → EPUB

Download novels and articles as EPUB ebooks. **Start with `grab.py`** —
give it any novel URL and it picks the right scraper, walking you through
anything missing (like a chapter-list URL for WordPress blogs):

```bash
./.venv/bin/python grab.py https://www.wuxiaworld.com/novel/rebirth-of-tang-san -o rts.epub
```

## Common recipes

```bash
# A novel, 2-chapter test first (~1 minute)
./.venv/bin/python grab.py <novel-url> -o test.epub --start 1 --end 2 --min-delay 1 --max-delay 2

# The whole novel (takes a few hours at the polite default pace)
./.venv/bin/python grab.py <novel-url> -o book.epub

# A chapter won't download? Diagnose the URL instead of guessing
./.venv/bin/python diagnose.py <chapter-url>

# Sanity-check a cache for gaps, dupes, or bad chapters
./.venv/bin/python eval_cache.py .cache/<slug>

# Rebuild the EPUB from the local cache only (no network)
./.venv/bin/python grab.py <novel-url> -o book.epub --offline

# Articles: one URL per chapter
./.venv/bin/python scrape.py https://example.com/article -o article.epub
```

`grab.py` handles novellunar, wuxiaworld, webnovel, shadowslave.space,
akknovel.com, storyseedling.com, and WordPress translation blogs. Webnovel needs Playwright (it
blocks plain HTTP clients): `./.venv/bin/pip install playwright` then
`./.venv/bin/playwright install chromium`. `--browser` logs in / clears the
site check in a real Chromium window first — for novellunar URLs it clears
the Cloudflare check, for wuxiaworld URLs it logs in to wuxiaworld and
fetches locked chapters through the live browser, so they come back in
full instead of as teasers (other adapters refuse it). During a
free-chapter event, add `--wait-for-full-text` to wuxiaworld runs: the
page renders the teaser first and swaps in the full text a second or two
later, and the flag waits for that swap before reading the page. See
`grab.py --help`, or `grab.py --dry-run <url>` to preview what it would run.

## Scripts

**Novels** — normally run through `grab.py`, which forwards flags
untouched:

- **`novel.py`** — novellunar.com: full novel as one EPUB, with cover,
  title, author, synopsis, and genres filled in automatically.
- **`wuxia_novel.py`** — wuxiaworld.com: full novel as one EPUB; the
  chapter URL prefix and total count are discovered from the novel page.
- **`webnovel.py`** — webnovel.com: drives a real Chromium via Playwright;
  volumes become sections in the table of contents.
- **`shadowslave.py`** — shadowslave.space: Shadow Slave as one EPUB
  (3,250 chapters); the chapter list comes from the list page's embedded
  data, chapter text from each page's server-rendered `<article>`.
- **`akknovel.py`** — akknovel.com: any series page as one EPUB; the
  chapter list comes from the series page's `div#chapters`, chapter text
  from each page's server-rendered `<article id="chapter-content">`.
- **`storyseedling.py`** — storyseedling.com: any series page as one
  EPUB; chapter text comes from the site's WordPress REST API
  (`?rest_route=`, URL-encoded route) instead of the chapter pages,
  whose text is obfuscated behind a custom webfont — see its section
  below.
- **`wp_novel.py`** — WordPress translation blogs (e.g.
  bluesilvertranslations, infinitenoveltranslations.net): takes the
  blog's **chapter-list page** URL (grab.py will ask for it if you give
  the blog home page); chapter text comes from the embedded Google Docs
  each post links to, or from the post's own paragraphs when the blog
  carries the text inline.

**Articles:**

- **`scrape.py`** — extracts the main article text from any web page(s),
  one chapter per URL; navigation, ads, and comments stripped.

**Cache maintenance:**

- **`dedup_cache.py`** — removes duplicate chapters from a cache
  directory.
- **`eval_cache.py`** — evaluates a chapter cache: contiguous numbering,
  duplicates, missing titles, empty or suspiciously short chapters.
- **`diagnose.py`** — probes one chapter URL and classifies why the fetch
  fails (Cloudflare block, plain 403, rate limit, soft-404, teaser-gated
  content, JS-rendered page), with the suggested fix.

**Special cases** live in `special/` (see `special/README.md`) — one-off
combinations like `novel_wuxia.py` (novellunar text with wuxiaworld
titles, built for Soul Land 5) that don't fit the normal pattern.

## Setup from scratch

You need **Python 3.9+**. Check with `python3 --version`
(macOS: `brew install python` if you don't have it).

```bash
# 1. Go to the folder containing scrape.py and novel.py
cd web-scraper

# 2. Create an isolated environment (avoids messing with system Python)
python3 -m venv .venv

# 3. Install the dependencies
./.venv/bin/pip install requests trafilatura ebooklib beautifulsoup4 lxml pillow lxml_html_clean
```

On **Windows**, step 3 uses backslashes instead:

```bat
.venv\Scripts\pip install requests trafilatura ebooklib beautifulsoup4 lxml pillow lxml_html_clean
```

and you run the scripts with `.venv\Scripts\python novel.py ...`.

## Usage

### scrape.py — articles to EPUB

```bash
./.venv/bin/python scrape.py URL [URL ...] [-o book.epub] [--title "My Book"] [--lang en]
```

| Option | What it does |
|---|---|
| `-o, --output` | Output file (default: auto-named like `scraped-20261007-013000.epub`) |
| `--title` | Book title (default: "Scraped articles") |
| `--lang` | Language code (default: `en`) |

Example — bundle several articles into one reading list:

```bash
./.venv/bin/python scrape.py URL1 URL2 URL3 -o reading-list.epub --title "Weekend reading"
```

### novel.py — novels to EPUB

```bash
./.venv/bin/python novel.py NOVEL_URL [-o book.epub] [--start N] [--end N]
    [--min-delay 2] [--max-delay 4] [--title "Title"] [--no-cover] [--no-meta]
```

| Option | What it does |
|---|---|
| `-o, --output` | Output file (default: `<novel-slug>.epub`) |
| `--title` | Book title (default: taken from the novel page) |
| `--start` / `--end` | Chapter range, e.g. `--start 1 --end 100` (supports numbers like `1.1`) |
| `--min-delay` / `--max-delay` | Random pause between chapters in seconds (default: 2–4) |
| `--no-cover` | Skip downloading the cover image |
| `--no-meta` | Skip fetching title/author/synopsis metadata |
| `--cache-dir` | Where to keep downloaded chapters (default: `./.cache/<slug>/`) |
| `--refresh` | Ignore the cache and re-download everything |
| `--offline` | Don't fetch anything online; rebuild the EPUB from cached chapters only |
| `--no-dedup` | Keep chapters with identical text (default: skip duplicates) |

The novel URL looks like `https://novellunar.com/novel/<slug>` — just paste
the novel's main page.

### wuxia_novel.py — Wuxiaworld novels to EPUB

```bash
./.venv/bin/python wuxia_novel.py NOVEL_URL [-o book.epub] [--start N] [--end N]
    [--min-delay 2] [--max-delay 4] [--title "Title"] [--no-cover] [--no-meta]
```

| Option | What it does |
|---|---|
| `-o, --output` | Output file (default: `<novel-slug>.epub`) |
| `--title` | Book title (default: taken from the novel page) |
| `--start` / `--end` | Chapter range, e.g. `--start 0 --end 100` |
| `--min-delay` / `--max-delay` | Random pause between chapters in seconds (default: 2–4) |
| `--no-cover` | Skip downloading the cover image |
| `--no-meta` | Skip fetching title/author/count metadata (not supported for wuxiaworld) |
| `--cache-dir` | Where to keep downloaded chapters (default: `./.cache/wuxia-<slug>/`) |
| `--refresh` | Ignore the cache and re-download everything |
| `--no-dedup` | Keep chapters with identical text (default: skip duplicates) |
| `--browser` | Log in via a real Chromium window; locked chapters fetch through it |
| `--wait-for-full-text` | With `--browser`: wait for the teaser→full-text swap (free-chapter events) |
| `--no-stop-at-champion` | Keep scanning past Champion early-access chapters |

The novel URL looks like `https://www.wuxiaworld.com/novel/<slug>`. Chapter
numbers on wuxiaworld start at **0** (chapter 0 is usually the prologue).
The novel-specific chapter URL prefix (e.g. `sl5-chapter-`) and the total
chapter count are discovered from the novel page automatically. The total
counts split parts as separate entries, so it can exceed the highest
chapter number.

Split chapters (e.g. Beastmaster of the Ages 2007, whose plain URL 404s
and whose parts live at `-1` … `-6`) are detected when the plain URL
doesn't exist: part URLs are probed and merged into one chapter.

Champion early-access chapters (the "Early access chapter for Champions"
banner) end the run at the first one, since the remaining chapters will
be early-access too; `--no-stop-at-champion` scans past them. Regular
locked/teaser chapters are skipped and scanning continues.

Known limitation: the newest/final chapter of a novel may be login-gated on
the site (only a teaser renders for anonymous visitors). Such chapters are
skipped and reported at the end of the run rather than failing it.

### shadowslave.py — Shadow Slave to EPUB

```bash
./.venv/bin/python shadowslave.py https://shadowslave.space/ [-o shadow-slave.epub]
    [--start N] [--end N] [--min-delay 2] [--max-delay 4]
    [--title "Title"] [--no-cover] [--no-meta]
```

Same options as `novel.py` (see its table above), with the cache in
`./.cache/shadow-slave/`. The chapter list (all 3,250 titles) comes from
the `/chapters/` page's embedded data in a single request; each chapter's
text is parsed from its server-rendered `<article>`, with the header and
the "read this chapter online" footer stripped. Site chapter titles like
"Shadow Slave Chapter 1 - Chapter 1 - 1: Nightmare Begins" become
"Chapter 1: Nightmare Begins" in the book.

### akknovel.py — akknovel.com novel to EPUB

```bash
./.venv/bin/python akknovel.py https://www.akknovel.com/series/<slug> [-o <slug>.epub]
    [--start N] [--end N] [--min-delay 2] [--max-delay 4]
    [--title "Title"] [--no-cover] [--no-meta]
```

Same options as `novel.py` (see its table above), with the cache in
`./.cache/akknovel-<slug>/`. The chapter list comes from the series page's
`div#chapters` in a single request; each chapter's text is parsed from its
server-rendered `<article id="chapter-content">`. Site chapter titles like
"Ch.1 Enter the Palace with a Decree" become "Chapter 1: Enter the Palace
with a Decree" in the book. Plain HTTP works — no login, cookies, or
browser needed.

### storyseedling.py — storyseedling.com novel to EPUB

```bash
./.venv/bin/python storyseedling.py https://storyseedling.com/series/22874/ [-o <slug>.epub]
    [--start N] [--end N] [--min-delay 2] [--max-delay 4]
    [--title "Title"] [--no-cover] [--no-meta]
```

Same options as `novel.py` (see its table above), with the cache in
`./.cache/storyseedling-<slug>/`. The chapter pages are deliberately
obfuscated — every letter is swapped for a CJK character and a custom
webfont draws it back as Latin, so the page text reads as garbage to a
scraper — but the site's WordPress REST API serves the same chapters as
clean Latin text, so this script uses that instead: series meta from
`/wp/v2/series/<id>`, chapters from `/wp/v2/chapter?parent=<id>` in
`id` order (the table-of-contents order; date order is not reliable).
The API is reached via `?rest_route=` with the route URL-encoded — the
plain `/wp-json/` path is Cloudflare-blocked, and a literal (unencoded)
`rest_route` value 404s to the homepage HTML. The list response already
carries each chapter's full text, so a whole novel is a handful of
paginated requests rather than one per chapter. Footnote tooltips keep
only their visible label text; the anti-scraping watermark on the
rendered pages is not in the API content. Plain HTTP works — no login,
cookies, or browser needed.

### special/novel_wuxia.py — novellunar text with wuxiaworld titles

A special case (see `special/README.md`): built for one novel, Soul Land 5.
Run it from the repo root:

```bash
./.venv/bin/python special/novel_wuxia.py NOVEL_URL --wuxia-slug WUXIA_SLUG
    [-o book.epub] [--start N] [--end N] [--title-offset -1]
    [--min-delay 2] [--max-delay 4] [--title "Title"]
    [--no-cover] [--no-meta]
```

| Option | What it does |
|---|---|
| `--wuxia-slug` | **(required)** the novel's slug on wuxiaworld.com, e.g. `rebirth-of-tang-san` |
| `--title-offset` | Wuxiaworld chapter number = novellunar number + offset (default: `-1`) |
| `--title-cache-dir` | Where to keep fetched titles (default: `./.cache/wuxia-titles-<slug>/`) |
| `--auth` | Path to exported wuxiaworld login cookies — enables downloading full chapter **text** for chapters past novellunar's range (see below) |
| `--wuxia-last` | Last wuxiaworld chapter number to include (default: auto from the novel page) |
| `--wuxia-prefix` | Chapter URL prefix, e.g. `sl5-chapter-` (default: auto-discovered) |
| `--cookies` | Cookie-Editor JSON export sent with novellunar requests — reuse a `cf_clearance` cookie after solving a Cloudflare challenge in a real browser |
| `--impersonate` | Mimic a real browser's TLS fingerprint via curl_cffi, e.g. `--impersonate chrome` (needs `pip install curl_cffi`) |
| `--chapter-count` | Skip the chapter-list API and assume chapters 1..N (that endpoint can be bot-blocked while chapter pages still work; empty chapters are skipped) |
| `--browser` | Fetch tail chapters through a real Chromium window (persistent profile) — log in manually once; use when `--auth` cookies don't authenticate |
| `--wuxia-profile` | Browser profile directory for `--browser` (default: `./.wuxia-profile/`) |
| `--headless` | With `--browser`, hide the window (only after the login is saved) |

Chapter text comes from novellunar (whose titles are generic "Chapter N"),
and each chapter is re-titled with the matching wuxiaworld chapter title.
The offset was verified for Soul Land 5 (novellunar ch. 1 = wuxiaworld ch. 0
"Prologue"); adjust it if another novel's numbering differs. Text caching is
shared with `novel.py`, so chapters you already downloaded are reused.
Wuxiaworld renders chapter titles even for login-gated chapters (only the
body is gated), so titles work without logging in; the " (Teaser)" suffix on
gated titles is stripped automatically.

**Tail chapters past novellunar's range.** Novellunar sometimes stops
before wuxiaworld does (Soul Land 5: novellunar ends at ch. 1101 =
wuxiaworld 1100, wuxiaworld goes to 1183). With `--auth`, the script logs
into wuxiaworld with your cookies and downloads the tail chapters' full
text too, producing one complete EPUB. Tail chapters are cached in
`./.cache/wuxia-unlocked-<slug>/` (shared with `fetch_unlocked.py`), so
re-running only fetches newly unlocked ones; a chapter still locked for
your session is skipped with a note — unlock it on wuxiaworld first, then
re-run. Without `--auth`, the script prints how many tail chapters exist
and skips them.

Exporting cookies for `--auth`: in Chrome/Edge, log in to wuxiaworld.com,
install the "Cookie-Editor" extension, open a wuxiaworld.com tab, then
Cookie-Editor → Export and save the JSON to e.g. `wuxia-cookies.json`.
The script accepts that raw export (a list of `{"name","value",...}`
entries) or `{"cookies": {name: value}, "headers": {...}}`. Keep the file
private — it is your login session — and re-export when downloads start
coming back locked (cookies expire).

```bash
./.venv/bin/python special/novel_wuxia.py https://novellunar.com/novel/soul-land-5-the-rebirth-of-tang-san \
    --wuxia-slug rebirth-of-tang-san --auth wuxia-cookies.json \
    -o soul-land-5-complete.epub
```

**If cookie export doesn't authenticate** (the site may keep session state
outside cookies), use `--browser` instead of `--auth`: the script opens a
real Chromium window with a persistent profile (`./.wuxia-profile/`) —
log in to wuxiaworld manually once in that window and press Enter in the
terminal. The login is remembered, so later runs just work (add
`--headless` once it's saved). Needs `pip install playwright` +
`playwright install chromium` (already set up for `webnovel.py`).

**If novellunar shows a captcha / 403s your requests:** the site sits behind
Cloudflare, which sometimes challenges script traffic. Either solve the
challenge once in your real browser (open the novel page, click through
"Verify you are human"), export cookies with Cookie-Editor, and pass them
via `--cookies` — the `cf_clearance` cookie lets the script through — or
pass `--impersonate chrome` (needs `pip install curl_cffi`) so the
script's TLS fingerprint looks like real Chrome. The two can be combined.
Keep the polite delays; hammering a challenged IP can extend the block.
The same `--cookies` / `--impersonate` flags exist on `novel.py`.

### webnovel.py — webnovel.com books to EPUB

```bash
./.venv/bin/python webnovel.py BOOK_URL [-o book.epub] [--start N] [--end N]
    [--min-delay 2] [--max-delay 4] [--title "Title"] [--no-cover] [--no-meta]
    [--headed]
```

| Option | What it does |
|---|---|
| `-o, --output` | Output file (default: `webnovel-<bookId>.epub`) |
| `--title` | Book title (default: taken from the book page) |
| `--start` / `--end` | Chapter range, e.g. `--start 0 --end 50` |
| `--min-delay` / `--max-delay` | Random pause between chapters in seconds (default: 3–6) |
| `--no-cover` | Skip downloading the cover image |
| `--no-meta` | Skip fetching title/author/synopsis metadata |
| `--cache-dir` | Where to keep downloaded chapters (default: `./.cache/webnovel-<id>/`) |
| `--refresh` | Ignore the cache and re-download everything |
| `--offline` | Don't open the browser at all; rebuild the EPUB from cached chapters only |
| `--no-dedup` | Keep chapters with identical text (default: skip duplicates) |
| `--headed` | Show the browser window (useful if Cloudflare challenges the headless browser) |
| `--profile` | Browser profile dir (default: `./.webnovel-profile/`); Cloudflare clearance cookies persist here, so you only solve the challenge once |
| `--cdp` | Attach to your own running Chrome, e.g. `--cdp http://localhost:9222` (see below) |

The book URL looks like `https://www.webnovel.com/book/<id>`. Unlike the
other scripts, this one drives a real Chromium browser via Playwright
(async API), because webnovel.com serves a Cloudflare JavaScript challenge
to plain HTTP clients. Run it on your own machine — a residential
connection plus a real browser passes the challenge. The chapter list is
read from the book's `/catalog` page (volumes become sections in the book's
table of contents), and chapter text comes from each chapter's
server-rendered `div.cha-words` element. Locked (paywalled) chapters are
skipped with a warning. If the site starts answering with "too many
requests" pages, the script waits with exponential backoff (1m, 2m, 4m) and
retries each chapter instead of recording it as empty — rerunning resumes
where it left off. An empty chapter container is treated the same way (the
server sometimes withholds text from throttled sessions), with a fallback
to the paragraph markup embedded in the page's JSON-LD metadata. Failed
sub-requests are logged to help diagnose stubborn pages. When a chapter
yields no text for another reason, the page HTML is saved as
`webnovel-debug-ch-<id>.html` for diagnosis.

If the "Verifying you are human" challenge keeps looping: first try
`--headed` and click the checkbox in the visible window — the clearance is
saved in the profile. As a last resort, quit Chrome, reopen it with
`--remote-debugging-port=9222`, visit webnovel.com once in it, then run the
script with `--cdp http://localhost:9222`; it will drive a tab in your real
browser, which Cloudflare already trusts.

### Finishing Soul Land 5 via wuxiaworld's daily unlocks

Wuxiaworld login-gates its newest chapters, but logged-in readers get free
daily check-in keys plus Wait-to-Unlock free chapters. Two helpers support
that flow:

- **`fetch_unlocked.py`** — downloads the full text of chapters you've
  unlocked on your wuxiaworld account, using a session exported from your
  logged-in browser (the browser never sees the prose; it only exports the
  session cookies/tokens as JSON):
  ```bash
  ./.venv/bin/python fetch_unlocked.py --auth wuxia-cookies.json --chapters 1101-1110
  ```
  Saves to `./.cache/wuxia-unlocked-rebirth-of-tang-san/`.
- **`build_sl5_epub.py`** — assembles the complete book: novellunar chapters
  1–1101 plus every unlocked wuxiaworld chapter 1101–1183:
  ```bash
  ./.venv/bin/python build_sl5_epub.py -o soul-land-5.epub
  ```
  Re-run it as more chapters unlock; the book grows each time. Add `--offline`
  to rebuild purely from the local caches, without fetching metadata or the
  cover from the network.

### Duplicate chapters

Some sites list stale duplicate chapters (same text under two different
numbers — e.g. chapter 2 duplicating chapter 1.1). The tool hashes each
chapter's text and skips exact duplicates so the book doesn't repeat
itself, logging which chapter each dupe matched. Deduplication is per run;
use `--no-dedup` to keep everything as listed.

### Resuming interrupted runs

Downloaded chapters are cached as JSON files in `./.cache/<slug>/`, so if
the run is interrupted (or crashes), just run the same command again — only
the missing chapters are fetched, and the EPUB is rebuilt from everything.
Corrupt or empty cache files are automatically re-downloaded. Use
`--refresh` to force a full re-download, or `--cache-dir` to put the cache
somewhere else.

### Cleaning duplicates from an existing cache

If you downloaded chapters before deduplication existed, clean the cache
with the standalone script (it uses the same text-hashing as the EPUB
build):

```bash
./.venv/bin/python dedup_cache.py .cache/the-unrivaled-tang-sect --dry-run  # preview
./.venv/bin/python dedup_cache.py .cache/the-unrivaled-tang-sect           # quarantine dupes
```

For each set of identical chapters it keeps the lowest-numbered one and
moves the rest to `<cache>/_duplicates/` (recoverable). `--delete` removes
them permanently instead. After cleaning, re-running `novel.py` rebuilds
the EPUB without the repeats.

### Evaluating a chapter cache

Before building an EPUB (or after changing a scraper), check the cache
for gaps, duplicates, and bad chapters:

```bash
./.venv/bin/python eval_cache.py .cache/soul-land-5-the-rebirth-of-tang-san
```

Checks: contiguous numbering, no duplicate numbers, every chapter titled
and non-empty, and no chapters under `--min-words` (default 200 — catches
truncated fetches and teaser-only pages). Exit code is 0 when all checks
pass, 1 otherwise.

### Diagnosing a failed chapter fetch

When a chapter won't download and the error is unclear, probe the URL
directly instead of guessing:

```bash
./.venv/bin/python diagnose.py https://novellunar.com/novel/x/chapter-1102
```

It makes one polite request and reports what the server actually returned,
the diagnosis (Cloudflare block, plain 403, 429 rate limit, soft-404,
teaser-gated content, JS-rendered page, or fetch fine), and the suggested
fix (`--cookies`, `--impersonate chrome`, slower delays, `--auth`, or the
browser path). Supports `--cookies` and `--impersonate` like the scrapers.

## wp_novel.py — WordPress blog novels to EPUB

```bash
./.venv/bin/python wp_novel.py CHAPTER_LIST_URL [-o book.epub] [--start N] [--end N]
    [--min-delay 2] [--max-delay 4] [--title "Title"] [--author "Author"]
    [--cache-dir DIR] [--refresh] [--no-dedup] [--dry-run]
```

| Option | What it does |
|---|---|
| `-o, --output` | Output file (default: `wordpress-novel.epub`) |
| `--title` / `--author` | Book title/author (default: parsed from the blog, e.g. "Douluo Dalu" by "Tang Jia San Shao") |
| `--start` / `--end` | Chapter range, 1-based positions in the list |
| `--min-delay` / `--max-delay` | Random pause between chapters in seconds (default: 2–4) |
| `--gdoc-delay` | Extra fixed pause after each Google Docs fetch, in seconds (default: 5) |
| `--cache-dir` | Where to keep downloaded chapters (default: `./.cache/<blog-domain>/<novel-slug>/`, so novels from one site nest under the site folder; generic list pages like `/chapter-list/` keep `./.cache/<blog-domain>/`) |
| `--refresh` | Ignore the cache and re-download everything |
| `--no-dedup` | Keep chapters with identical text (default: skip duplicates) |
| `--dry-run` | List chapters that would be downloaded, then exit |

How it works: the chapter-list page's volume sections are parsed in order
(if the page repeats the list, the last complete listing wins) — both
`<p>` heading + `<ul>` lists and Shortcodes Ultimate spoiler sections
(`.su-spoiler`, as on infinitenoveltranslations.net, where the novel page
itself is the chapter list). Each chapter post's Google Docs link is
followed and the published doc's paragraphs extracted; posts without a
Google Docs embed fall back to their own inline paragraphs, minus the
prev/next nav paragraphs. Volumes become sections in the book's table of
contents. Same politeness rules as `novel.py` (random delays, backoff on
rate limits), plus the same chapter cache for resumable runs. Cache files
are keyed by chapter slug plus a hash of the full URL, so generic slugs
can't collide; caches from older versions are migrated automatically on
the next run.

## Being polite to servers

All scripts behave like a human reader, not a bot swarm:

- **Randomized delays** — `novel.py` waits a random 2–4 seconds between
  chapters, `scrape.py` 1.5–3 seconds between pages. No metronome timing.
- **One consistent browser identity per run** — a real browser user agent
  with matching browser headers (including `Referer`), picked fresh each run.
- **Backs off when asked** — a `429` rate-limit response honors
  `Retry-After` with exponential backoff; a `403` stops the run instead of
  hammering.
- **Sequential requests** — one at a time, never parallel.
- The site's `robots.txt` allows crawling (`Allow: /`).

A full multi-thousand-chapter novel takes a few hours at the default pace.
That is intentional — use `--start`/`--end` to grab it in volumes.

## Troubleshooting

**`externally-managed-environment` when installing** — that's why we use a
venv (step 2 above); never install these packages into system Python.

**`ImportError: lxml.html.clean module is now a separate project`** —
install the missing piece: `./.venv/bin/pip install lxml_html_clean`.

**`NotOpenSSLWarning` / LibreSSL on macOS** — harmless warning from
urllib3; requests work fine.

**"blocked by server (403)"** — the site is refusing automated access.
Wait a while and try again with gentler pacing, e.g.
`--min-delay 5 --max-delay 10`.

**A chapter/page comes back empty** — some pages are behind logins or heavy
JavaScript and can't be extracted; they're skipped with a warning rather
than failing the whole run.

**`wp_novel.py` seems stuck on a chapter** — it's probably retrying with
backoff (now logged to stderr). Some chapter posts have malformed Google
Docs links (literal quotes pasted into the href); those are detected and
skipped in favor of the working embed URL.

## How it works

- `scrape.py` fetches each page and uses
  [trafilatura](https://trafilatura.readthedocs.io/) to extract the primary
  article content, then builds the EPUB with
  [ebooklib](https://github.com/aerkalov/ebooklib).
- `novel.py` reads the novel page's OpenGraph tags (title, author, synopsis,
  cover) and the site's public chapters API for the chapter list, then parses
  each chapter's server-rendered `<article>` element — no JavaScript or login
  needed. The cover is converted to JPEG since many e-readers can't display
  WebP.
- `wuxia_novel.py` reads the novel page's `<h1>`, JSON-LD author, cover from
  `og:image`, chapter count from its embedded data attribute, and discovers
  the novel-specific chapter slug prefix (e.g. `sl5-chapter-`) from chapter
  links. Each chapter page is server-rendered, so text is parsed straight
  from `div.chapter-content div.chapter-body > p`, with the per-paragraph
  comment badges stripped. The WebP cover is converted to JPEG.
- `webnovel.py` drives a real Chromium via Playwright (plain HTTP gets a
  Cloudflare challenge). The book's `/catalog` page gives the chapter list
  with volume groupings; each chapter's server-rendered `div.cha-words > p`
  is extracted with comment icons stripped.
