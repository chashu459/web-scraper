#!/usr/bin/env python3
"""Download a WordPress translation-blog novel as a single EPUB.

Built for blogs like bluesilvertranslations.wordpress.com whose chapter list
page groups chapter links under volume headings, and whose chapter posts
embed the text via Google Docs ("Direct link" iframes). Also handles
self-hosted blogs like infinitenoveltranslations.net, whose novel page
groups chapter links in Shortcodes Ultimate spoiler sections
(.su-spoiler) and whose chapter posts carry the text inline as plain
paragraphs.

Usage:
    python wp_novel.py https://bluesilvertranslations.wordpress.com/chapter-list/ \\
        [-o book.epub] [--start 1] [--end 50]
        [--min-delay 2] [--max-delay 4] [--gdoc-delay 5] [--no-dedup]
    python wp_novel.py https://infinitenoveltranslations.net/summoned-slaughterer/

Resuming: downloaded chapters are cached in ./.cache/<site>/<novel>/, so
rerunning picks up where it left off. See README.md for details.
"""
import argparse
import hashlib
import html as htmlmod
import json
import os
import re
import shutil
import sys
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from ebooklib import epub

from scrape import chapter_html, fetch_with_retry, polite_sleep


def parse_spoiler_chapter_list(soup, base_url):
    """Extract [(volume, title, post_url)] from a spoiler-section novel page.

    infinitenoveltranslations.net groups volumes in Shortcodes Ultimate
    .su-spoiler sections (.su-spoiler-title is the volume label; chapter
    links sit in .su-spoiler-content, translator credit as trailing text
    outside the anchor) — but a page can mix layouts: Dungeon Battle
    Royal's later episodes are plain <h4> headings followed by a <p> of
    <br>-separated links. Both are walked in document order.

    Only same-site links whose text starts with Chapter / Side Story /
    Extra / Prologue / Interlude count: that skips glossaries and stray
    title fragments, and the same-site rule skips external links (the
    newest Dungeon Battle Royal chapters link to Patreon instead).
    """
    content = (soup.select_one(".entry-content")
               or soup.select_one("main") or soup)
    base_netloc = urlparse(base_url).netloc
    chapters = []
    seen = set()

    def add(volume, a):
        title = htmlmod.unescape(
            " ".join(a.get_text().split()).replace("\xa0", " "))
        if not CHAPTER_LINK_RE.match(title):
            return
        url = urljoin(base_url, a["href"])
        if urlparse(url).netloc != base_netloc or url in seen:
            return
        seen.add(url)
        chapters.append((volume, title, url))

    for el in content.select(".su-spoiler, h4"):
        if "su-spoiler" in (el.get("class") or []):
            title_el = el.select_one(".su-spoiler-title")
            volume = (htmlmod.unescape(title_el.get_text(strip=True))
                      if title_el else "Chapters")
            for a in el.select(".su-spoiler-content a[href]"):
                add(volume, a)
        else:  # <h4> episode heading; links follow until the next section
            volume = htmlmod.unescape(el.get_text(strip=True))
            for nxt in el.next_elements:
                name = getattr(nxt, "name", None)
                if name == "h4" or (
                        name == "div"
                        and "su-spoiler" in (nxt.get("class") or [])):
                    break
                if name == "a" and nxt.get("href"):
                    add(volume, nxt)
    return chapters


CHAPTER_LINK_RE = re.compile(
    r"^(chapter|side story|extra|prologue|interlude)\b", re.I)


def parse_chapter_list(html, base_url):
    """Extract [(volume, title, post_url)] from a chapter-list page.

    Expects volume headings (<p>) each followed by a <ul> of chapter links,
    or Shortcodes Ultimate spoiler sections (see above). If the page
    repeats chapters (stale duplicate listings), later listings win and
    final order follows the last listing.
    """
    soup = BeautifulSoup(html, "lxml")
    if soup.select_one(".su-spoiler"):
        return parse_spoiler_chapter_list(soup, base_url)
    content = soup.select_one(".entry-content") or soup
    ordered = {}  # post_url -> [volume, title, seq]
    seq = 0
    volume = None
    for el in content.children:
        name = getattr(el, "name", None)
        if name == "p":
            t = el.get_text(strip=True)
            if t:
                volume = htmlmod.unescape(t)
        elif name == "ul" and volume:
            for a in el.select("a[href]"):
                url = urljoin(base_url, a["href"])
                title = htmlmod.unescape(a.get_text(strip=True).replace("\xa0", " "))
                if not title or not url.startswith("http"):
                    continue
                ordered[url] = [volume, title, seq]
                seq += 1
    # keep last occurrence of each URL, in last-seen order
    items = sorted(ordered.items(), key=lambda kv: kv[1][2])
    return [(vol, title, url) for url, (vol, title, _) in items]


def parse_site_meta(html):
    """Try to find novel title/author, e.g. 'Translating X by Y' headings."""
    soup = BeautifulSoup(html, "lxml")
    title, author = None, None
    for h in soup.select("h1, h2, h3"):
        m = re.search(r"translating\s+(.+?)\s+by\s+(.+)", h.get_text(strip=True), re.I)
        if m:
            title, author = m.group(1).strip(), m.group(2).strip()
            break
    if not title:
        # Novel pages title themselves "Novel Name » Site Name" (og:title
        # or the h1); the novel name is the part before the separator.
        og = soup.find("meta", property="og:title")
        raw = og["content"].strip() if og and og.get("content") else None
        if not raw:
            h1 = soup.find("h1")
            raw = h1.get_text(strip=True) if h1 else None
        if raw:
            title = re.split(r"\s*[»|]\s*", raw)[0].strip() or None
    return title, author


def clean_gdoc_url(link):
    """Extract a usable Google Docs URL from a possibly-mangled link.

    Some posts have malformed hrefs like http://"https://docs.google.com/...
    (literal quotes pasted into the attribute). Pull out the real URL.
    """
    if not link:
        return None
    m = re.search(
        r"https://docs\.google\.com/document/d/(?:e/)?[A-Za-z0-9_-]+/pub[^\s\"']*",
        link,
    )
    return m.group(0) if m else None


def find_gdoc_url(soup):
    """Return a chapter post's Google Docs URL, if it embeds one.

    Prefers the embed iframe; falls back to direct links. Skips malformed
    URLs rather than returning them.
    """
    for tag in soup.select("iframe[src]"):
        url = clean_gdoc_url(tag.get("src"))
        if url:
            return url
    for tag in soup.select("a[href]"):
        url = clean_gdoc_url(tag.get("href"))
        if url:
            return url
    return None


NAV_LINK_RE = re.compile(r"\b(next|previous|prev)\s+chapter\b", re.I)


def extract_inline_text(soup):
    """Extract chapter paragraphs from a post that carries its text inline.

    infinitenoveltranslations.net chapter pages are plain <p> elements in
    the post content, bracketed by prev/next nav paragraphs. Nav
    paragraphs (containing a next/previous-chapter link) and empty spacer
    paragraphs are dropped; illustration-only paragraphs have no text and
    drop out with them. Some novels (Dungeon Battle Royal) separate lines
    with <br> inside one <p>; each such line becomes its own paragraph.
    """
    content = (soup.select_one(".entry-content")
               or soup.select_one("main") or soup)
    paras = []
    for p in content.find_all("p"):
        if any(NAV_LINK_RE.search(a.get_text())
               for a in p.select("a[href]")):
            continue
        for br in p.find_all("br"):
            br.replace_with("\n")
        for line in p.get_text().split("\n"):
            t = " ".join(line.split())
            if t:
                paras.append(t)
    return "\n\n".join(paras) or None


def get_chapter(session, post_url, referer=None):
    """Fetch a chapter post and return (text, source).

    source is "gdoc" when the text came from an embedded Google Doc (the
    caller adds the extra Google Docs pause), "inline" when the post
    itself carries the text. Returns (None, None) when neither works.
    """
    r = fetch_with_retry(session, post_url, timeout=30, referer=referer)
    soup = BeautifulSoup(r.text, "lxml")
    gdoc_url = find_gdoc_url(soup)
    if gdoc_url:
        text = get_chapter_text(session, gdoc_url)
        if text:
            return text, "gdoc"
    text = extract_inline_text(soup)
    if text:
        return text, "inline"
    return None, None


def get_chapter_text(session, gdoc_url, timeout=30):
    """Fetch a published Google Doc and extract its paragraphs."""
    r = fetch_with_retry(session, gdoc_url, timeout=timeout)
    soup = BeautifulSoup(r.text, "lxml")
    doc = soup.select_one(".doc-content")
    if not doc:
        return None
    # Each non-empty <p> is a paragraph; empty ones are just spacing.
    paras = []
    for p in doc.find_all("p"):
        t = " ".join(p.get_text().split())
        if t:
            paras.append(t)
    return "\n\n".join(paras) or None


def cache_path(cache_dir, key):
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", key)
    return os.path.join(cache_dir, f"{safe}.json")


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


def save_cached(cache_dir, key, title, text):
    os.makedirs(cache_dir, exist_ok=True)
    tmp = cache_path(cache_dir, key) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"title": title, "text": text}, f)
    os.replace(tmp, cache_path(cache_dir, key))


def chapter_key(post_url):
    """Collision-proof cache key: slug + hash of the full URL.

    The slug alone isn't unique (e.g. several posts can end in /douluo-dalu/),
    so the URL hash disambiguates while keeping filenames human-readable.
    """
    slug = urlparse(post_url).path.strip("/").split("/")[-1][:50] or "chapter"
    digest = hashlib.md5(post_url.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}"


def old_chapter_key(post_url):
    """Pre-fix key format (bare slug), for migrating existing caches."""
    return urlparse(post_url).path.strip("/").split("/")[-1][:80] or "chapter"


GENERIC_LIST_SLUGS = {"chapter-list", "chapters", "toc", "contents",
                      "index", "list", "chapterlist"}


def default_cache_dir(url):
    """Per-novel cache dir: .cache/<site>/<novel-slug>/.

    The novel slug comes from the chapter-list URL's last path segment
    (e.g. /summoned-slaughterer/), so several novels from one site nest
    under the site folder instead of sharing one. Generic list pages
    (bluesilver's /chapter-list/) keep the plain .cache/<site>/ folder
    they already use.
    """
    parsed = urlparse(url)
    slug = parsed.path.strip("/").split("/")[-1] if parsed.path.strip("/") else ""
    if slug and slug.lower() not in GENERIC_LIST_SLUGS:
        return os.path.join(".cache", parsed.netloc, slug)
    return os.path.join(".cache", parsed.netloc)


def migrate_legacy_cache(cache_dir, legacy_dirs, chapters):
    """Copy this novel's files from older cache locations, if any.

    Older layouts: the shared per-site folder (.cache/<site>/) and the
    flat per-novel folder (.cache/<site>-<novel>/). Matching is by exact
    cache key (slug + URL hash), so chapters from other novels sharing
    the old folder are never copied. Originals are left in place.
    """
    if not cache_dir:
        return
    n = 0
    for legacy_dir in legacy_dirs:
        if legacy_dir == cache_dir or not os.path.isdir(legacy_dir):
            continue
        for _, _, url in chapters:
            key = chapter_key(url)
            old_p = cache_path(legacy_dir, key)
            new_p = cache_path(cache_dir, key)
            if os.path.exists(old_p) and not os.path.exists(new_p):
                os.makedirs(cache_dir, exist_ok=True)
                shutil.copyfile(old_p, new_p)
                n += 1
    if n:
        print(f"copied {n} cached chapter(s) to the per-novel "
              f"cache {cache_dir}")


def migrate_cache_keys(cache_dir, chapters):
    """Rename old-format cache files to the collision-proof format.

    Only migrates when an old key maps to exactly one chapter URL; ambiguous
    files are left alone (those chapters will simply re-download).
    """
    if not cache_dir or not os.path.isdir(cache_dir):
        return
    by_old = {}
    for _, _, url in chapters:
        by_old.setdefault(old_chapter_key(url), []).append((url, chapter_key(url)))
    n = 0
    for old_key, pairs in by_old.items():
        if len(pairs) != 1:
            continue
        _, new_key = pairs[0]
        old_p = cache_path(cache_dir, old_key)
        new_p = cache_path(cache_dir, new_key)
        if not os.path.exists(old_p) or old_p == new_p:
            continue
        if os.path.exists(new_p):
            os.remove(old_p)  # stale duplicate of an already-migrated file
        else:
            os.replace(old_p, new_p)
        n += 1
    if n:
        print(f"migrated {n} cached chapter(s) to the new key format")


def build_epub(chapters, session, out_path, book_title, author, min_delay,
               max_delay, start, end, cache_dir, refresh, no_dedup,
               list_url, gdoc_delay=5.0):
    book = epub.EpubBook()
    book.set_identifier(f"wp-novel-{int(time.time())}")
    book.set_title(book_title)
    book.set_language("en")
    book.add_author(author or urlparse(list_url).netloc)

    selected = chapters[(start - 1) if start else 0:end]
    toc = []
    volume_groups = []  # (volume, [chapters])
    seen_hashes = {}
    n_cached = n_fresh = n_dupes = 0

    for i, (volume, title, post_url) in enumerate(selected, 1):
        key = chapter_key(post_url)
        cached = None if refresh else load_cached(cache_dir, key)
        if cached:
            text = cached["text"]
            title = cached.get("title") or title
            print(f"[{i}/{len(selected)}] {title[:60]}: from cache")
            n_cached += 1
        else:
            print(f"[{i}/{len(selected)}] {title[:60]}")
            try:
                text, source = get_chapter(session, post_url,
                                           referer=list_url)
            except Exception as e:
                print(f"    failed: {e}", file=sys.stderr)
                continue
            if not text:
                print("    no text found, skipped", file=sys.stderr)
                continue
            if cache_dir:
                save_cached(cache_dir, key, title, text)
            n_fresh += 1
            if source == "gdoc" and gdoc_delay > 0:
                time.sleep(gdoc_delay)  # extra breather for Google Docs
            polite_sleep(min_delay, max_delay)

        if not no_dedup:
            h = hashlib.md5("".join(text.split()).encode("utf-8")).hexdigest()
            if h in seen_hashes:
                print(f"    duplicate of '{seen_hashes[h][:50]}', skipped")
                n_dupes += 1
                continue
            seen_hashes[h] = title

        ch = epub.EpubHtml(
            title=title,
            file_name=f"chap{i:04d}.xhtml",
            content=chapter_html(title, text),
        )
        book.add_item(ch)
        toc.append(ch)
        if volume_groups and volume_groups[-1][0] == volume:
            volume_groups[-1][1].append(ch)
        else:
            volume_groups.append((volume, [ch]))

    if not toc:
        print("Nothing to save — no chapters extracted.", file=sys.stderr)
        return False

    book.toc = [(epub.Section(vol), chs) for vol, chs in volume_groups]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav"] + toc
    epub.write_epub(out_path, book)
    print(f"Saved {len(toc)} chapter(s) to {out_path} "
          f"({n_fresh} downloaded, {n_cached} from cache"
          f"{f', {n_dupes} duplicates skipped' if n_dupes else ''})")
    return True


def main():
    ap = argparse.ArgumentParser(description="Download a WordPress novel to EPUB.")
    ap.add_argument("url", help="Chapter-list page URL")
    ap.add_argument("-o", "--output", default=None)
    ap.add_argument("--title", default=None, help="Book title")
    ap.add_argument("--author", default=None, help="Book author")
    ap.add_argument("--start", type=int, default=None, help="First chapter (1-based)")
    ap.add_argument("--end", type=int, default=None, help="Last chapter (1-based, inclusive)")
    ap.add_argument("--min-delay", type=float, default=2.0)
    ap.add_argument("--max-delay", type=float, default=4.0)
    ap.add_argument("--gdoc-delay", type=float, default=5.0,
                    help="Extra fixed pause (seconds) after each Google Docs "
                         "fetch (default: 5.0)")
    ap.add_argument("--cache-dir", default=None)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--no-dedup", action="store_true")
    ap.add_argument("--dry-run", action="store_true",
                    help="List chapters that would be downloaded, then exit")
    args = ap.parse_args()

    session = requests.Session()
    netloc = urlparse(args.url).netloc
    cache_dir = args.cache_dir or default_cache_dir(args.url)

    print("Fetching chapter list ...")
    r = fetch_with_retry(session, args.url, timeout=30)
    chapters = parse_chapter_list(r.text, args.url)
    print(f"Found {len(chapters)} chapters.")
    if not chapters:
        sys.exit(1)

    if not args.cache_dir:
        slug = os.path.basename(cache_dir)
        migrate_legacy_cache(cache_dir, [
            os.path.join(".cache", f"{netloc}-{slug}"),  # flat per-novel
            os.path.join(".cache", netloc),              # shared per-site
        ], chapters)
    migrate_cache_keys(cache_dir, chapters)

    if args.dry_run:
        for i, (vol, title, url) in enumerate(chapters, 1):
            print(f"{i:4d}. [{vol[:40]}] {title[:60]}")
        return

    meta_title, meta_author = parse_site_meta(r.text)
    title = args.title or meta_title or "WordPress Novel"
    author = args.author or meta_author
    out = args.output or "wordpress-novel.epub"
    if not out.endswith(".epub"):
        out += ".epub"

    ok = build_epub(chapters, session, out, title, author,
                     args.min_delay, args.max_delay,
                     args.start, args.end, cache_dir, args.refresh,
                     args.no_dedup, args.url, args.gdoc_delay)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
