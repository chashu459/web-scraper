#!/usr/bin/env python3
"""Download a novel from wuxiaworld.com and save all chapters as a single EPUB.

Usage:
    python wuxia_novel.py https://www.wuxiaworld.com/novel/rebirth-of-tang-san \\
        [-o book.epub] [--start 0] [--end 50]
        [--min-delay 2] [--max-delay 4] [--no-cover] [--no-meta]
        [--cache-dir DIR] [--refresh] [--no-dedup]
        [--browser] [--browser-profile DIR] [--headless]
        [--wait-for-full-text]

Resuming: downloaded chapters are cached in ./.cache/<slug>/ (as JSON), so
interrupting the run and starting it again only fetches what is missing.
Use --refresh to re-download everything.

How it works:
- Novel metadata (title, author, chapter count, cover) is read from the
  novel page's <h1>, JSON-LD/og tags, and its embedded data-djac-params.
- The chapter slug prefix (e.g. "sl5-chapter-") is discovered from chapter
  links on the novel page — it is novel-specific, not hard-coded.
- Chapter pages are server-rendered: text comes from
  div.chapter-content div.chapter-body > p. Paragraph comment badges
  (stray numbers appended to each paragraph) are stripped.

Known limitation: the newest/final chapter of an ongoing novel may be
login-gated on the site. Gated chapters are skipped and reported at the
end of the run. The same goes for teaser chapters — locked chapters whose
page only shows a short preview and whose title ends with "(Teaser)":
their preview text is NOT pulled into the EPUB; they are listed at the
end so they can be unlocked on the site and filled in with a re-run.

Pass --browser to log in first: the script opens wuxiaworld in a real
Chromium window (persistent profile, default ./.wuxia-profile/), pauses
so you can log in by hand, and keeps the browser open for the whole run.
Free chapters still download over fast plain HTTP; locked chapters are
fetched through the live browser page instead, which sees the full text
when logged in. (Copying the browser's cookies into requests alone does
not authenticate chapter bodies — the browser itself has to fetch them.)

During a free-chapter event the page first renders the teaser, then
swaps in the full text a second or two later (client-side replacement —
the server HTML only ever has the teaser). Pass --wait-for-full-text to
wait for that swap on browser-fetched chapters before reading the page
(up to 12s per locked chapter); without it the browser fetch reads the
page as soon as the heading appears and can snapshot the teaser.

Politeness: requests are sequential with a random delay between them
(default 2–4s), one browser user agent is used for the whole run, headers
mimic a real browser, and rate-limit (429) responses trigger exponential
backoff. robots.txt permits crawling of novel pages.
"""
import argparse
import hashlib
import html as htmlmod
import io
import json
import os
import re
import sys
import time
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from ebooklib import epub
from PIL import Image

import scrape as scrape_mod
from scrape import chapter_html, fetch_with_retry, polite_sleep

BASE = "https://www.wuxiaworld.com"
GATED_MARKERS = (
    "log in to continue",
    "sign up to continue",
    "unlock free chapters",
)
TEASER_SUFFIX = re.compile(r"\s*\(Teaser\)\s*$", re.I)
# Champion early-access chapters carry a banner/panel with this wording.
# Their headings may or may not carry "(Teaser)" (farther advance chapters
# show a bare "Chapter N"), so the banner is the reliable marker — and
# unlike regular locked chapters, everything after the first one is
# early-access too.
CHAMPION_MARKERS = (
    "early access chapter for champions",
    "champion early access chapter",
)


def slug_from_url(url):
    m = re.search(r"/novel/([^/?#]+)", urlparse(url).path)
    if not m:
        raise ValueError("Could not find a /novel/<slug> in the URL")
    return m.group(1)


def get_novel_meta(session, slug):
    """Fetch title, author, total chapters, cover URL, chapter slug prefix."""
    url = f"{BASE}/novel/{slug}"
    r = fetch_with_retry(session, url, timeout=30)
    soup = BeautifulSoup(r.text, "lxml")

    h1 = soup.find("h1")
    title = h1.get_text(strip=True) if h1 else slug.replace("-", " ").title()

    author = None
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and "author" in item:
                a = item["author"]
                if isinstance(a, dict):
                    author = a.get("name")
                elif isinstance(a, list) and a:
                    first = a[0]
                    author = first.get("name") if isinstance(first, dict) else first
                else:
                    author = a
                if author:
                    break
        if author:
            break

    total = None
    djac = soup.find(attrs={"data-djac-params": True})
    if djac:
        try:
            data = json.loads(djac["data-djac-params"])
            snap = (data.get("series_snapshot") or {})
            total = int(snap.get("total_chapters_available") or 0) or None
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    cover_url = None
    tag = soup.find("meta", property="og:image")
    if tag and tag.get("content"):
        cover_url = htmlmod.unescape(tag["content"]).strip()

    # Chapter slug prefix is novel-specific (e.g. "sl5-chapter-"); find it
    # from an actual chapter link on the novel page.
    prefix = None
    pat = re.compile(rf"/novel/{re.escape(slug)}/([a-zA-Z0-9_-]+-chapter-)\d+/?$")
    for a in soup.select("a[href]"):
        m = pat.search(a["href"])
        if m:
            prefix = m.group(1)
            break
    if not prefix:
        m = pat.search(r.text)
        prefix = m.group(1) if m else None
    if not prefix:
        raise RuntimeError("could not find a chapter URL prefix on the novel page")

    return {
        "title": title,
        "author": author,
        "total": total,
        "cover_url": cover_url,
        "chapter_prefix": prefix,
    }


def chapter_key(number, url):
    """Collision-proof cache key: chapter number + hash of its URL."""
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
    return f"{number}-{digest}"


def cache_path(cache_dir, key):
    return os.path.join(cache_dir, f"{key}.json")


def load_cached(cache_dir, key):
    if not cache_dir:
        return None
    p = cache_path(cache_dir, key)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("text", "").strip():
            return d
    except Exception:
        pass
    return None


def save_cached(cache_dir, key, number, title, text):
    os.makedirs(cache_dir, exist_ok=True)
    tmp = cache_path(cache_dir, key) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"number": number, "title": title, "text": text}, f)
    os.replace(tmp, cache_path(cache_dir, key))


def get_cover_bytes(session, cover_url):
    """Download cover art and normalize to JPEG (best e-reader support)."""
    r = fetch_with_retry(session, cover_url, timeout=30)
    data = r.content
    ctype = r.headers.get("Content-Type", "")
    if "jpeg" in ctype or data[:2] == b"\xff\xd8":
        return data
    img = Image.open(io.BytesIO(data)).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def parse_chapter_page(html_text):
    """Return (title, text, champion) from a chapter page's HTML.

    text is None when the chapter is login-gated (or the body is missing,
    e.g. the site's 404 page — title is None then too). A teaser chapter
    still returns its preview text — callers check the title for the
    " (Teaser)" suffix. champion is True for Champion early-access
    chapters, identified by their banner/panel wording.
    """
    soup = BeautifulSoup(html_text, "lxml")
    heading = soup.select_one('h4[data-testid="heading"]')
    title = None
    if heading:
        t = heading.select_one('[data-testid="title"]')
        title = (t or heading).get_text(" ", strip=True)

    low = html_text.lower()
    champion = any(m in low for m in CHAMPION_MARKERS)

    body = soup.select_one("div.chapter-content div.chapter-body")
    paras = []
    if body:
        # Direct <p> children normally; some chapters nest the real
        # paragraphs in wrappers and leave a single empty direct <p>
        # (Beastmaster 3908: 1 direct, 51 descendant). Take whichever
        # selection yields more text.
        def extract(found):
            out = []
            for p in found:
                # strip paragraph comment badges (stray numbers at end
                # of each <p>)
                for badge in p.select('span[aria-hidden]'):
                    badge.decompose()
                t = p.get_text(" ", strip=True)
                if t:
                    out.append(t)
            return out

        direct = extract(body.select(":scope > p"))
        nested = extract(body.select("p"))
        paras = max((direct, nested),
                    key=lambda ps: len(" ".join(ps).split()))
    text = "\n\n".join(paras)
    if len(text.split()) >= 400:
        # Substantial body present: gated-marker wording elsewhere on
        # the page (banners, scripts) doesn't make this chapter gated.
        return title, text, champion
    if any(m in low for m in GATED_MARKERS):
        return title, None, champion
    return title, (text or None), champion


def get_chapter(session, chapter_url, novel_url):
    """Return (title, text, champion); see parse_chapter_page."""
    r = fetch_with_retry(session, chapter_url, timeout=30, referer=novel_url)
    if urlparse(r.url).path.rstrip("/").endswith("/404"):
        # Nonexistent chapter (e.g. the plain URL of a split chapter):
        # the site redirects to its 404 page, which still renders a
        # heading, so it doesn't parse as missing on its own.
        return None, None, False
    return parse_chapter_page(r.text)


def _launch_wuxia_browser(pw, profile_dir, headed):
    """Launch a persistent Chromium, preferring real Google Chrome.

    Sync twin of novel.py's _launch_novellunar_context: no User-Agent
    override (Playwright's default matches the real browser),
    AutomationControlled disabled, and the navigator.webdriver flag hidden.
    Honors the standard *proxy env vars, which plain requests picks up
    automatically but Playwright needs passed explicitly.
    """
    args = ["--disable-blink-features=AutomationControlled"]
    launch_kw = {"headless": not headed, "args": args}
    proxy_url = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
                 or os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY"))
    if proxy_url:
        proxy = {"server": proxy_url}
        bypass = os.environ.get("no_proxy") or os.environ.get("NO_PROXY")
        if bypass:
            proxy["bypass"] = bypass
        launch_kw["proxy"] = proxy
    last_err = None
    for channel in ("chrome", None):
        try:
            ctx = pw.chromium.launch_persistent_context(
                profile_dir, **launch_kw,
                **({"channel": channel} if channel else {}),
            )
            ctx.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', "
                "{get: () => undefined});")
            return ctx
        except Exception as e:
            last_err = e
            print(f"  browser channel {channel or 'chromium'} unavailable: "
                  f"{str(e)[:120]}", file=sys.stderr)
    raise RuntimeError(f"no usable browser found: {last_err}")


class WuxiaBrowser:
    """A live Chromium for wuxiaworld, kept open for the whole run.

    Sync Playwright (not async): the download loop is sync code, so the
    browser is driven inline — no event-loop juggling. The login lives in
    the persistent profile. Locked chapters are fetched through the live
    page, which sees whatever the site stores (cookies, localStorage,
    ...) — copying cookies into requests alone does NOT authenticate
    chapter bodies: a logged-in browser shows full text where the same
    session over plain HTTP only gets the teaser.

    One more wrinkle: free-chapter pages first render the teaser, then
    swap in the full text a second or two later (client-side replacement
    — the server HTML only ever has the teaser). fetch_chapter waits for
    the swap only when wait_for_full_text is set (--wait-for-full-text):
    it polls the heading until its "(Teaser)" suffix disappears. A
    chapter whose heading keeps the suffix after the wait is genuinely
    still locked.
    """

    def __init__(self, profile_dir, headed=True, wait_for_full_text=False):
        from playwright.sync_api import sync_playwright
        self.headed = headed
        self.wait_for_full_text = wait_for_full_text
        self._pw = sync_playwright().start()
        try:
            self.ctx = _launch_wuxia_browser(self._pw, profile_dir, headed)
        except Exception:
            self._pw.stop()
            raise
        self.page = self.ctx.new_page()

    def logged_in(self):
        """True if the rewards page loads without a login redirect or a
        password field. Any failure to load or inspect the page means
        "cannot confirm logged in" — never report True on an unknown
        state, or the run would silently proceed anonymously and pull
        teasers again."""
        try:
            self.page.goto(f"{BASE}/manage/subscriptions/daily-rewards",
                           timeout=60000, wait_until="domcontentloaded")
        except Exception as e:
            print(f"  rewards page failed to load: {e}", file=sys.stderr)
            return False
        try:
            self.page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        if "login" in self.page.url.lower():
            return False
        try:
            return (self.page.query_selector('input[type="password"]')
                    is None)
        except Exception:
            return False

    def login(self):
        """Pause for a manual login (headed) and report the result."""
        logged_in = self.logged_in()
        if self.headed:
            if logged_in:
                print("  You look logged in already.")
            else:
                print("  You don't look logged in to wuxiaworld yet.")
            print("  Use the browser window to log in to wuxiaworld if "
                  "needed (first run only — the profile remembers it).")
            input("Press Enter here when ready to continue... ")
            logged_in = self.logged_in()
        elif not logged_in:
            print("  Warning: you don't look logged in, but the browser "
                  "is headless — re-run without --headless to log in "
                  "first.", file=sys.stderr)
        return logged_in

    def copy_session(self, session):
        """Copy the browser's cookies and user agent into the requests
        session, so free chapters still download over fast plain HTTP."""
        try:
            ua = self.page.evaluate("navigator.userAgent")
        except Exception:
            ua = None
        try:
            cookies = self.ctx.cookies()
        except Exception:
            cookies = []
        n = 0
        for c in cookies:
            try:
                kw = {"path": c.get("path") or "/"}
                if c.get("domain"):
                    kw["domain"] = c["domain"]
                session.cookies.set(c["name"], c.get("value", ""), **kw)
                n += 1
            except Exception:
                continue
        print(f"  copied {n} cookie(s) from the browser")
        if ua:
            scrape_mod._SESSION_UA = ua
            print("  using the browser's user agent for requests")

    def _wait_for_full_text(self, timeout_ms=12000):
        """Wait for the teaser-to-full-text swap, if one is coming.

        Free-chapter pages render the teaser first, then replace it with
        the full text a second or two later (sometimes up to ~10s).
        Polls the heading until its "(Teaser)" suffix disappears, or the
        timeout expires. Returns True if the swap happened (or the heading
        never had the suffix); False if it is still a teaser — genuinely
        still locked.
        """
        import time
        deadline = time.monotonic() + timeout_ms / 1000
        announced = False
        while time.monotonic() < deadline:
            try:
                # Judge the swap by title + body size, not heading text
                # alone: the heading can look clean (or empty) before
                # the body actually swaps. Swapped means a clean title
                # and a substantial body (teaser previews are short).
                # Read both via JS — serializing and re-parsing the
                # whole page every poll is slow enough to lag the swap.
                state = self.page.evaluate("""() => {
                    const h = document.querySelector(
                        'h4[data-testid="heading"]');
                    const t = h ? h.querySelector(
                        '[data-testid="title"]') : null;
                    const title = (t || h) ? (t || h).innerText.trim()
                                           : '';
                    const body = document.querySelector(
                        'div.chapter-content div.chapter-body');
                    const words = body
                        ? body.innerText.trim().split(/\\s+/)
                              .filter(Boolean).length
                        : 0;
                    return {title, words};
                }""")
            except Exception:
                return False
            if state["title"].startswith("404"):
                return None  # not a chapter page; don't wait or reload
            if (state["title"]
                    and not TEASER_SUFFIX.search(state["title"])
                    and state["words"] >= 400):
                return True
            if not announced:
                print("    waiting for the full text to load ...")
                announced = True
            self.page.wait_for_timeout(250)
        return False

    def fetch_chapter(self, chapter_url):
        """Fetch one chapter page through the live browser; return
        (title, text, champion) exactly as get_chapter does. text is
        None when the chapter is still locked even in the browser."""
        self.page.goto(chapter_url, timeout=60000)
        if urlparse(self.page.url).path.rstrip("/").endswith("/404"):
            return None, None, False
        try:
            heading = self.page.query_selector(
                'h4[data-testid="heading"]')
            heading_text = heading.inner_text().strip() if heading else ""
        except Exception:
            heading_text = ""
        if heading_text.startswith("404"):
            return None, None, False
        try:
            self.page.wait_for_selector('h4[data-testid="heading"]',
                                        timeout=20000)
        except Exception:
            pass
        waited = self._wait_for_full_text(15000) \
            if self.wait_for_full_text else True
        if waited is None:
            return None, None, False
        if not waited:
            # Still a teaser after waiting: the swap occasionally stalls
            # (observed on Beastmaster 3908 while neighbours swapped
            # fine). Reload once and wait again before giving up.
            print(f"    still a teaser after waiting in the browser; "
                  f"reloading {chapter_url.rsplit('/', 1)[-1]} once ...")
            try:
                self.page.reload(timeout=60000)
                self.page.wait_for_selector(
                    'h4[data-testid="heading"]', timeout=20000)
            except Exception:
                pass
            self._wait_for_full_text(15000)
        return parse_chapter_page(self.page.content())

    def close(self):
        try:
            self.ctx.close()
        except Exception:
            pass
        try:
            self._pw.stop()
        except Exception:
            pass


def build_epub(slug, total, prefix, session, out_path, book_title,
               min_delay, max_delay, start, end, meta=None,
               cover_bytes=None, cache_dir=None, refresh=False,
               no_dedup=False, browser=None, stop_at_champion=True):
    book = epub.EpubBook()
    book.set_identifier(f"wuxia-{slug}-{int(time.time())}")
    book.set_title(book_title or (meta or {}).get("title") or slug.replace("-", " ").title())
    book.set_language("en")
    author = (meta or {}).get("author")
    book.add_author(author or "wuxiaworld.com")
    if cover_bytes:
        book.set_cover("images/cover.jpg", cover_bytes)

    first = 0 if start is None else start
    last = (total - 1) if end is None else end
    numbers = list(range(first, last + 1))
    novel_url = f"{BASE}/novel/{slug}"
    toc = []
    n_cached = n_fresh = n_dupes = n_gated = 0
    teaser_chapters = []  # (number, clean title) — preview only, not pulled
    gated_chapters = []  # (number, title) — login-gated, no text at all
    seen_hashes = {}

    def fetch_url(url, label):
        """Fetch one chapter page: plain HTTP, browser retry if locked.

        Returns (title, text, champion); title and text are both None
        when the page doesn't exist (the site redirects to its 404 page,
        which still answers with a 404 status).
        """
        try:
            title, text, champion = get_chapter(session, url, novel_url)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None, None, False
            raise
        if title is not None and not champion and not re.search(
                r"chapter\s+\d+", title, re.I):
            # Not a chapter page at all (the site's 404 page, served
            # without a redirect in some sessions). Fail fast instead of
            # browser-retrying and waiting out the full-text timeout.
            return None, None, False
        if browser is not None and not champion and title is not None and (
                text is None or TEASER_SUFFIX.search(title)):
            # Plain HTTP only gets the teaser (or nothing) for locked
            # chapters even with the browser's cookies — fetch through
            # the live browser instead, which sees the full text when
            # logged in. Champion early-access stays locked either way.
            print(f"    {label}: locked over plain HTTP, "
                  f"retrying in the browser ...")
            try:
                b_title, b_text, b_champion = browser.fetch_chapter(url)
            except Exception as e:
                print(f"    {label}: browser fetch failed: {e}",
                      file=sys.stderr)
                b_title, b_text, b_champion = None, None, False
            champion = champion or b_champion
            if b_text and not (
                    b_title and TEASER_SUFFIX.search(b_title)):
                print(f"    {label}: got full text via browser "
                      f"({len(b_text.split())} words)")
                title, text = b_title or title, b_text
            else:
                # Say exactly what the browser ended up seeing, so a
                # stuck teaser is diagnosable from the output alone.
                print(f"    {label}: browser still shows "
                      f"{b_title!r} "
                      f"({len(b_text.split()) if b_text else 0} words)")
                if b_title and not title:
                    title = b_title
        return title, text, champion

    def fetch_number(suffix, label=None):
        """Fetch one chapter page by slug suffix: 3908, or "2007-1" for
        part 1 of a split chapter. Plain fetch only — split detection
        lives in the caller, so a normal chapter takes exactly the path
        it always did."""
        return fetch_url(f"{novel_url}/{prefix}{suffix}",
                         label or f"chapter {suffix}")

    def fetch_split_parts(number):
        """Probe part URLs for a chapter whose plain page doesn't exist
        (Beastmaster of the Ages 2007: parts at -1 .. -6) and merge them
        into one chapter. Returns (title, text, champion), or None when
        there are no parts.

        Probing stops at the first suffix that isn't a real part.
        Nonexistent suffixes don't reliably 404 — the site can answer
        with a locked-looking page — so a part only counts when it
        yields full text and its title names this chapter/part. A part
        that exists but is locked means the merged chapter would be
        incomplete, so it is skipped rather than cached partial.
        """
        parts = []
        locked_part = False
        for part in range(1, 21):
            label = f"chapter {number} part {part}"
            p_title, p_text, p_champion = fetch_number(
                f"{number}-{part}", label)
            if p_champion:
                parts.append((p_title, p_text, p_champion))
                break
            full = (p_text is not None and p_title is not None
                    and not TEASER_SUFFIX.search(p_title))
            names_part = bool(p_title) and (
                f"({part})" in p_title
                or re.search(rf"chapter\s+{number}\b", p_title, re.I))
            if not full:
                if names_part and f"({part})" in (p_title or ""):
                    locked_part = True
                    print(f"    {label}: exists but locked; "
                          f"chapter {number} would be incomplete, "
                          f"skipping it for now")
                elif parts:
                    print(f"    {label}: no such part; "
                          f"chapter {number} has {len(parts)} part(s)")
                break
            if part > 1 and not names_part:
                print(f"    {label}: title {p_title!r} doesn't name "
                      f"this chapter/part; stopping part probe")
                break
            print(f"    {label}: downloaded "
                  f"({len(p_text.split())} words)")
            parts.append((p_title, p_text, p_champion))
            polite_sleep(min_delay, max_delay)
        if not parts:
            return None
        title = re.sub(r"\s*\(\d+\)\s*$", "", parts[0][0] or "")
        champion = any(p[2] for p in parts)
        if champion or locked_part:
            return title, None, champion
        print(f"    chapter {number}: merging {len(parts)} parts")
        return title, "\n\n".join(p[1] for p in parts), champion

    for i, number in enumerate(numbers, 1):
        chapter_url = f"{novel_url}/{prefix}{number}"
        key = chapter_key(number, chapter_url)
        cached = None if refresh else load_cached(cache_dir, key)
        title = f"Chapter {number}"
        if cached:
            text = cached["text"]
            title = cached.get("title") or title
            if TEASER_SUFFIX.search(title):
                # Stale preview cached by an older run: drop it so it can
                # be re-fetched in full once unlocked, and report it.
                print(f"[{i}/{len(numbers)}] chapter {number}: teaser "
                      f"chapter in cache, skipped", file=sys.stderr)
                teaser_chapters.append(
                    (number, TEASER_SUFFIX.sub("", title).strip()))
                try:
                    os.remove(cache_path(cache_dir, key))
                except OSError:
                    pass
                continue
            print(f"[{i}/{len(numbers)}] chapter {number}: from cache")
            n_cached += 1
        else:
            print(f"[{i}/{len(numbers)}] chapter {number}: downloading")
            try:
                title, text, champion = fetch_number(number)
                if not champion and not (title and re.search(
                        rf"chapter\s+{number}\b", title, re.I)):
                    # Plain page doesn't name this chapter (404 page or
                    # missing): it may be split across part pages.
                    split = fetch_split_parts(number)
                    if split is not None:
                        title, text, champion = split
            except Exception as e:
                # A split chapter's plain URL can also fail outright;
                # check for parts before giving up on the chapter.
                try:
                    split = fetch_split_parts(number)
                except Exception:
                    split = None
                if split is None:
                    print(f"    failed: {e}", file=sys.stderr)
                    continue
                title, text, champion = split
            title = title or f"Chapter {number}"
            if champion:
                # First Champion early-access chapter: the rest are
                # early-access too, so end here instead of probing every
                # remaining chapter. Regular locked chapters below keep
                # the skip-and-continue behavior.
                teaser_chapters.append(
                    (number, TEASER_SUFFIX.sub("", title).strip()))
                if stop_at_champion and toc:
                    print(f"    chapter {number} is Champion early "
                          f"access; ending early — remaining chapters "
                          f"will be the same")
                    break
                print(f"    chapter {number} is Champion early access, "
                      f"skipped", file=sys.stderr)
                polite_sleep(min_delay, max_delay)
                continue
            if TEASER_SUFFIX.search(title):
                print("    teaser chapter (preview only), skipped",
                      file=sys.stderr)
                teaser_chapters.append(
                    (number, TEASER_SUFFIX.sub("", title).strip()))
                polite_sleep(min_delay, max_delay)
                continue
            if text is None:
                print("    login-gated or no text, skipped", file=sys.stderr)
                gated_chapters.append((number, title))
                n_gated += 1
                polite_sleep(min_delay, max_delay)
                continue
            if cache_dir:
                save_cached(cache_dir, key, number, title, text)
            n_fresh += 1
            polite_sleep(min_delay, max_delay)
        if not no_dedup:
            h = hashlib.md5("".join(text.split()).encode("utf-8")).hexdigest()
            if h in seen_hashes:
                print(f"    duplicate of chapter {seen_hashes[h]}, skipped")
                n_dupes += 1
                continue
            seen_hashes[h] = number
        ch = epub.EpubHtml(
            title=title,
            file_name=f"chap{i:04d}.xhtml",
            content=chapter_html(title, text),
        )
        book.add_item(ch)
        toc.append(ch)

    if not toc:
        print("Nothing to save — no chapters extracted.", file=sys.stderr)
        return False

    book.toc = toc
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav"] + toc
    epub.write_epub(out_path, book)
    stats = f"{n_fresh} downloaded, {n_cached} from cache"
    if n_dupes:
        stats += f", {n_dupes} duplicates skipped"
    if teaser_chapters:
        stats += f", {len(teaser_chapters)} teaser (skipped)"
    if n_gated:
        stats += f", {n_gated} login-gated (skipped)"
    print(f"Saved {len(toc)} chapter(s) to {out_path} ({stats})")
    if teaser_chapters:
        print("Teaser chapters (preview only — unlock on the site and "
              "re-run to fill them in):")
        for n, t in teaser_chapters:
            print(f"  chapter {n}: {t}")
    if gated_chapters:
        print("Login-gated chapters (no text — unlock on the site and "
              "re-run to fill them in):")
        for n, t in gated_chapters:
            print(f"  chapter {n}: {t}")
    return True


def main():
    ap = argparse.ArgumentParser(
        description="Download a wuxiaworld.com novel to EPUB.")
    ap.add_argument("url", help="Novel page URL, e.g. https://www.wuxiaworld.com/novel/<slug>")
    ap.add_argument("-o", "--output", default=None)
    ap.add_argument("--title", default=None, help="Book title (default: novel title)")
    ap.add_argument("--start", type=int, default=None, help="First chapter number")
    ap.add_argument("--end", type=int, default=None, help="Last chapter number")
    ap.add_argument("--min-delay", type=float, default=2.0,
                    help="Minimum seconds between requests (default: 2.0)")
    ap.add_argument("--max-delay", type=float, default=4.0,
                    help="Maximum seconds between requests (default: 4.0)")
    ap.add_argument("--no-cover", action="store_true",
                    help="Skip downloading the cover image")
    ap.add_argument("--no-meta", action="store_true",
                    help="Skip fetching novel metadata (title/author/count)")
    ap.add_argument("--cache-dir", default=None,
                    help="Directory for cached chapters (default: ./.cache/<slug>/)")
    ap.add_argument("--refresh", action="store_true",
                    help="Ignore the cache and re-download everything")
    ap.add_argument("--no-dedup", action="store_true",
                    help="Keep chapters with identical text (default: skip duplicates)")
    ap.add_argument("--browser", action="store_true",
                    help="Log in to wuxiaworld in a real Chromium window "
                         "(persistent profile) and keep it open: free "
                         "chapters download over plain HTTP, locked chapters "
                         "are fetched through the live browser page, which "
                         "sees the full text when logged in")
    ap.add_argument("--browser-profile", default="./.wuxia-profile/",
                    metavar="DIR",
                    help="Browser profile directory for --browser "
                         "(default: ./.wuxia-profile/)")
    ap.add_argument("--headless", action="store_true",
                    help="Run the --browser window headless (no manual "
                         "login possible — only useful once the profile is "
                         "already logged in)")
    ap.add_argument("--no-stop-at-champion", action="store_true",
                    help="Keep scanning past Champion early-access "
                         "chapters (default: end the run at the first "
                         "one, since the remaining chapters will be "
                         "early-access too). Regular locked chapters "
                         "are always skipped and scanning continues.")
    ap.add_argument("--wait-for-full-text", action="store_true",
                    help="With --browser: on browser-fetched chapters, "
                         "wait for the page to swap the teaser for the "
                         "full text before reading it (up to 12s per "
                         "locked chapter). Use during a free-chapter "
                         "event, when the full text loads a second or "
                         "two after the teaser renders")
    args = ap.parse_args()
    if args.wait_for_full_text and not args.browser:
        ap.error("--wait-for-full-text needs --browser")

    slug = slug_from_url(args.url)
    session = requests.Session()
    cache_dir = args.cache_dir or os.path.join(".cache", "wuxia-" + slug)

    meta = {}
    if not args.no_meta:
        print("Fetching novel metadata ...")
        try:
            meta = get_novel_meta(session, slug)
            print(f"  title: {meta.get('title')}")
            print(f"  author: {meta.get('author')}")
            print(f"  chapters: {meta.get('total')}")
            print(f"  chapter prefix: {meta.get('chapter_prefix')}")
        except Exception as e:
            print(f"  metadata failed: {e}", file=sys.stderr)

    cover_bytes = None
    if not args.no_cover and meta.get("cover_url"):
        print("Fetching cover ...")
        try:
            cover_bytes = get_cover_bytes(session, meta["cover_url"])
            print(f"  cover: {len(cover_bytes)//1024} KB jpeg")
        except Exception as e:
            print(f"  cover failed: {e}", file=sys.stderr)

    total = meta.get("total")
    prefix = meta.get("chapter_prefix")
    if not total or not prefix:
        print("Could not determine chapter list; --no-meta is not supported "
              "for wuxiaworld novels.", file=sys.stderr)
        sys.exit(1)

    title = args.title or meta.get("title") or slug.replace("-", " ").title()
    out = args.output or f"{slug}.epub"
    if not out.endswith(".epub"):
        out += ".epub"

    browser = None
    if args.browser:
        print("Logging in to wuxiaworld in a real browser ...")
        try:
            browser = WuxiaBrowser(args.browser_profile,
                                   headed=not args.headless,
                                   wait_for_full_text=args.wait_for_full_text)
            logged_in = browser.login()
        except RuntimeError as e:
            print(f"  browser step failed: {e}", file=sys.stderr)
            sys.exit(1)
        if not logged_in:
            browser.close()
            print("  the browser still doesn't look logged in — re-run "
                  "without --headless and log in by hand, or run without "
                  "--browser (locked chapters will be skipped).",
                  file=sys.stderr)
            sys.exit(1)
        browser.copy_session(session)
        print("  logged in — the browser stays open; locked chapters will "
              "be fetched through it")
        if args.wait_for_full_text:
            print("  waiting for the full text to load on browser-fetched "
                  "chapters (free-chapter event mode)")

    try:
        ok = build_epub(slug, total, prefix, session, out, title,
                        args.min_delay, args.max_delay,
                        args.start, args.end, meta, cover_bytes,
                        cache_dir, args.refresh, args.no_dedup,
                        browser=browser,
                        stop_at_champion=not args.no_stop_at_champion)
    finally:
        if browser is not None:
            browser.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
