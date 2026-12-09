#!/usr/bin/env python3
"""Download a novel from storyseedling.com and save all chapters as one EPUB.

Usage:
    python storyseedling.py https://storyseedling.com/series/<id>/ \\
        [-o <slug>.epub] [--start 1] [--end 50]
        [--min-delay 2] [--max-delay 4] [--no-cover] [--no-meta]
        [--cache-dir DIR] [--refresh] [--offline] [--no-dedup]

Resuming: downloaded chapters are cached in ./.cache/storyseedling-<slug>/
(as JSON), so interrupting the run and starting it again only fetches
what is missing. Use --refresh to re-download everything.

How it works (WordPress site — no login, no browser needed):
- The chapter page you see in a browser is deliberately obfuscated:
  every letter is swapped for a CJK character and a custom webfont
  draws it back as Latin, so the page text reads as garbage to a
  scraper. But the site's own WordPress REST API serves the same
  chapters as clean Latin text, so this script uses that instead.
- The API lives behind `?rest_route=` (URL-encoded route). The plain
  /wp-json/ path is Cloudflare-blocked, and a literal (unencoded)
  rest_route value 404s to the homepage HTML, so the route value must
  be URL-encoded: ?rest_route=%2Fwp%2Fv2%2Fchapter%2F<id>
- Series meta:  /wp/v2/series/<id>  (title, synopsis, cover media id,
  author id); author name via /wp/v2/users/<id>, cover URL via
  /wp/v2/media/<id>.
- Chapters: /wp/v2/chapter?parent=<series-id>&per_page=100
  &orderby=id&order=asc — id order is the table-of-contents order
  (date order is not: a couple of chapters carry out-of-order dates).
  The list response already includes each chapter's full
  content.rendered, so a whole novel is ~5 requests, not one per
  chapter. Pagination via X-WP-TotalPages.
- Chapter text: content.rendered is <p> paragraphs. Footnotes are
  tooltip spans — the visible label text (e.g. "50 cm") is kept and
  the hidden tooltip content plus the [n] marker are dropped. The
  anti-scraping watermark sentence that appears on the rendered page
  is not in the API content at all.

Politeness: requests are sequential with a random delay between list
pages (default 2-4s), one browser user agent is used for the whole
run, and rate-limit (429) responses trigger exponential backoff.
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
import urllib.parse

import requests
from bs4 import BeautifulSoup
from ebooklib import epub
from PIL import Image

from scrape import chapter_html, fetch_with_retry, polite_sleep, make_session, load_cookies

BASE = "https://storyseedling.com"


def api_url(route, **params):
    """Build a rest_route URL. The route value must be URL-encoded —
    a literal rest_route=/wp/v2/... 404s to the homepage HTML."""
    url = BASE + "/?rest_route=" + urllib.parse.quote(route, safe="")
    for k, v in params.items():
        url += "&" + urllib.parse.quote(str(k), safe="") + "=" + urllib.parse.quote(str(v), safe="")
    return url


def api_get(session, route, timeout=30, **params):
    """GET a REST route; returns (parsed JSON, response headers dict)."""
    r = fetch_with_retry(session, api_url(route, **params), timeout=timeout)
    try:
        data = r.json()
    except Exception:
        raise RuntimeError(f"API {route} did not return JSON "
                           f"(HTTP {r.status_code}, {len(r.content)} bytes)")
    if isinstance(data, dict) and data.get("code"):
        raise RuntimeError(f"API {route} error {data.get('code')}: "
                           f"{data.get('message')}")
    return data, r.headers


def series_id_from_url(series_url):
    """22874 from .../series/22874/ (a chapter URL .../series/22874/v1/1
    also works); a slug is returned as-is for lookup."""
    m = re.search(r"/series/([^/?#]+)", series_url or "")
    if not m:
        raise ValueError(f"not a storyseedling series URL: {series_url}")
    return m.group(1).rstrip("/")


def resolve_series(session, series_ref):
    """Numeric id passes through; a slug is looked up via the API.
    Returns (series_id, series_slug)."""
    if series_ref.isdigit():
        return int(series_ref), None
    data, _ = api_get(session, "/wp/v2/series", slug=series_ref)
    if not data:
        raise RuntimeError(f"no series found for slug: {series_ref}")
    return data[0]["id"], data[0].get("slug")


def clean_html_text(html_text):
    """Paragraph text from rendered HTML. Tooltip footnotes keep only
    their visible label (e.g. '50 cm'); the hidden tooltip content and
    the [n] markers are dropped, while the footnote list at the end of
    the chapter (e.g. '1. ~1'8"') is kept as its own paragraphs.
    <hr> scene breaks become a '· · ·' separator paragraph."""
    soup = BeautifulSoup(html_text or "", "lxml")
    for hidden in soup.find_all(attrs={"x-ref": "content"}):
        hidden.decompose()
    for sup in soup.find_all("sup"):
        sup.decompose()
    body = soup.body if soup.body is not None else soup
    paras = []
    for el in body.children:
        if not getattr(el, "name", None):
            t = str(el).strip()
            if t:
                paras.append(htmlmod.unescape(t))
            continue
        if el.name == "p":
            t = el.get_text(" ", strip=True)
            if t:
                paras.append(t)
        elif el.name in ("blockquote", "div"):
            inner = el.find_all("p", recursive=False)
            if inner:
                for p in inner:
                    t = p.get_text(" ", strip=True)
                    if t:
                        paras.append(t)
            else:
                t = el.get_text(" ", strip=True)
                if t:
                    paras.append(t)
        elif el.name == "ul":
            for li in el.find_all("li", recursive=False):
                t = li.get_text(" ", strip=True)
                if t:
                    paras.append(t)
        elif el.name == "hr":
            paras.append("\u00b7 \u00b7 \u00b7")
        # Anything else (scripts, style) is skipped.
    if not paras:
        # Fallback: content with no block elements.
        t = body.get_text(" ", strip=True)
        if t:
            paras = [t]
    text = "\n\n".join(paras)
    return htmlmod.unescape(text).strip() or None


def get_novel_meta(session, series_id):
    """Fetch title, author, synopsis and cover URL from the API."""
    data, _ = api_get(session, f"/wp/v2/series/{series_id}")
    title = htmlmod.unescape(data.get("title", {}).get("rendered") or "")
    slug = data.get("slug")
    synopsis = clean_html_text(data.get("content", {}).get("rendered") or "")

    author = None
    author_id = data.get("author")
    if author_id:
        try:
            udata, _ = api_get(session, f"/wp/v2/users/{author_id}")
            author = udata.get("name") or None
        except Exception:
            pass

    cover_url = None
    media_id = data.get("featured_media")
    if media_id:
        try:
            mdata, _ = api_get(session, f"/wp/v2/media/{media_id}")
            cover_url = mdata.get("source_url") or None
        except Exception:
            pass

    status = None
    # The series page shows Completed/Ongoing; the API has no such
    # field, so it is not reported here.
    return {
        "title": title or None,
        "slug": slug,
        "author": author,
        "description": synopsis,
        "genres": [],
        "cover_url": cover_url,
        "status": status,
    }


def parse_chapter_number(title):
    """2.1 from 'Vol. 1 Chapter 2.1 – Streaming'; None if unparseable."""
    m = re.search(r"Chapter\s+(\d+(?:\.\d+)?)", title or "")
    if not m:
        return None
    return float(m.group(1))


def clean_chapter_title(raw_title, series_title):
    """Unescape entities and drop a leading '<series title> – ' prefix
    (later chapters carry it, early ones don't)."""
    title = htmlmod.unescape(raw_title or "").strip()
    if series_title:
        prefix = series_title + " \u2013 "
        if title.startswith(prefix):
            title = title[len(prefix):].strip()
    return title


def get_chapters(session, series_id, series_title, min_delay, max_delay):
    """Return [(number, title, post_id, content_html)] for every
    chapter, in table-of-contents order (id ascending). The list
    response already carries each chapter's full content, so this is
    a handful of paginated requests."""
    chapters = []
    page = 1
    total_pages = 1
    while page <= total_pages:
        data, headers = api_get(
            session, "/wp/v2/chapter",
            parent=series_id, per_page=100,
            orderby="id", order="asc", page=page)
        if page == 1:
            try:
                total_pages = int(headers.get("X-WP-TotalPages", "1"))
            except ValueError:
                total_pages = 1
            total = headers.get("X-WP-Total")
            if total:
                print(f"  chapter list: {total} chapters "
                      f"({total_pages} page(s))")
        for item in data:
            title = clean_chapter_title(
                item.get("title", {}).get("rendered") or "", series_title)
            number = parse_chapter_number(title)
            if number is None:
                print(f"  warning: could not parse a chapter number "
                      f"from {title!r} (post {item.get('id')}), skipped",
                      file=sys.stderr)
                continue
            chapters.append((number, title, item.get("id"),
                             item.get("content", {}).get("rendered") or ""))
        page += 1
        if page <= total_pages:
            polite_sleep(min_delay, max_delay)
    if not chapters:
        raise RuntimeError("chapter list parsed but no chapters found")
    return chapters


def chapter_key(number, post_id):
    """Collision-proof cache key: chapter number + post id."""
    num = "%g" % number
    return f"{num}-{post_id}"


def chapters_from_cache(cache_dir):
    """Return [(number, title)] from cached chapter JSON files, oldest first.

    Used by --offline: rebuilds the book purely from the local cache without
    touching the network.
    """
    chapters = []
    if not cache_dir or not os.path.isdir(cache_dir):
        return chapters
    for fname in os.listdir(cache_dir):
        if not fname.endswith(".json"):
            continue
        try:
            with open(os.path.join(cache_dir, fname), encoding="utf-8") as f:
                d = json.load(f)
            number = d.get("number")
            if number is None or not str(d.get("text", "")).strip():
                continue
            number = float(number)
            if number.is_integer():
                number = int(number)
            chapters.append((number, d.get("title")))
        except Exception:
            continue
    chapters.sort(key=lambda c: c[0])
    return chapters


def cache_path(cache_dir, key):
    return os.path.join(cache_dir, f"{key}.json")


def load_cached(cache_dir, key):
    """Return cached chapter dict, or None if missing/corrupt/empty."""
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


def build_epub(chapters, session, out_path, book_title, slug,
               min_delay, max_delay, start, end, meta=None,
               cover_bytes=None, cache_dir=None, refresh=False,
               no_dedup=False, offline=False):
    book = epub.EpubBook()
    book.set_identifier(f"storyseedling-{slug}-{int(time.time())}")
    book.set_title(book_title or (meta or {}).get("title") or slug)
    book.set_language("en")
    author = (meta or {}).get("author")
    book.add_author(author or "Unknown")
    description = (meta or {}).get("description")
    if description:
        book.add_metadata("DC", "description", description)
    for genre in (meta or {}).get("genres", []):
        book.add_metadata("DC", "subject", genre)
    if cover_bytes:
        book.set_cover("images/cover.jpg", cover_bytes)

    selected = [c for c in chapters if (start is None or c[0] >= start)
                and (end is None or c[0] <= end)]
    toc = []
    n_cached = n_fresh = n_dupes = 0
    seen_hashes = {}  # normalized-text hash -> chapter number
    for i, entry in enumerate(selected, 1):
        number, title = entry[0], entry[1]
        post_id = entry[2] if len(entry) > 2 else None
        content_html = entry[3] if len(entry) > 3 else None
        chapter_title = title or f"Chapter {number}"
        key = chapter_key(number, post_id) if post_id else f"{number:g}"
        cached = None if refresh else load_cached(cache_dir, key)
        if cached:
            text = cached["text"]
            chapter_title = cached.get("title") or chapter_title
            print(f"[{i}/{len(selected)}] chapter {number:g}: from cache")
            n_cached += 1
        elif offline:
            print(f"[{i}/{len(selected)}] chapter {number:g}: not in cache, "
                  f"skipped (offline)")
            continue
        else:
            print(f"[{i}/{len(selected)}] chapter {number:g}: {chapter_title[:60]}")
            text = clean_html_text(content_html)
            if not text:
                print("    no text found, skipped", file=sys.stderr)
                continue
            if cache_dir:
                save_cached(cache_dir, key, number, chapter_title, text)
            n_fresh += 1
        # Some sites list stale duplicate chapters (same text, different
        # number). Skip exact duplicates so the book doesn't repeat itself.
        if not no_dedup:
            h = hashlib.md5("".join(text.split()).encode("utf-8")).hexdigest()
            if h in seen_hashes:
                print(f"    duplicate of chapter {seen_hashes[h]}, skipped")
                n_dupes += 1
                continue
            seen_hashes[h] = number
        ch = epub.EpubHtml(
            title=chapter_title,
            file_name=f"chap{i:04d}.xhtml",
            content=chapter_html(chapter_title, text),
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
    print(f"Saved {len(toc)} chapter(s) to {out_path} "
          f"({n_fresh} downloaded, {n_cached} from cache"
          f"{f', {n_dupes} duplicates skipped' if n_dupes else ''})")
    return True


def main():
    ap = argparse.ArgumentParser(
        description="Download a storyseedling.com novel to EPUB.")
    ap.add_argument("url", nargs="?", default=None,
                    help="Series page URL, e.g. https://storyseedling.com/series/22874/")
    ap.add_argument("-o", "--output", default=None)
    ap.add_argument("--title", default=None, help="Book title (default: from the series page)")
    ap.add_argument("--start", type=float, default=None, help="First chapter number")
    ap.add_argument("--end", type=float, default=None, help="Last chapter number")
    ap.add_argument("--min-delay", type=float, default=2.0,
                    help="Minimum seconds between requests (default: 2.0)")
    ap.add_argument("--max-delay", type=float, default=4.0,
                    help="Maximum seconds between requests (default: 4.0)")
    ap.add_argument("--no-cover", action="store_true",
                    help="Skip downloading the cover image")
    ap.add_argument("--no-meta", action="store_true",
                    help="Skip fetching novel metadata (title/author/synopsis)")
    ap.add_argument("--cache-dir", default=None,
                    help="Directory for cached chapters (default: ./.cache/storyseedling-<slug>/)")
    ap.add_argument("--refresh", action="store_true",
                    help="Ignore the cache and re-download everything")
    ap.add_argument("--offline", action="store_true",
                    help="Don't fetch anything online; rebuild the EPUB from "
                         "cached chapters only (no metadata/cover download, "
                         "no chapter list fetch)")
    ap.add_argument("--no-dedup", action="store_true",
                    help="Keep chapters with identical text (default: skip duplicates)")
    ap.add_argument("--cookies", default=None, metavar="COOKIES_JSON",
                    help="Cookie-Editor JSON export to send with requests")
    ap.add_argument("--impersonate", default=None, metavar="TARGET",
                    help="Mimic a real browser's TLS fingerprint via curl_cffi "
                         "(e.g. --impersonate chrome); needs: pip install curl_cffi")
    args = ap.parse_args()

    if not args.url and not args.offline:
        ap.error("a series URL is required (e.g. https://storyseedling.com/series/22874/)")
    try:
        series_ref = series_id_from_url(args.url) if args.url else None
    except ValueError as e:
        print(f"  {e}", file=sys.stderr)
        sys.exit(1)
    if args.offline and not series_ref:
        # Offline rebuild needs the slug for the cache dir; derive it from
        # --cache-dir instead.
        if not args.cache_dir:
            ap.error("--offline needs a series URL or --cache-dir")
        slug = os.path.basename(os.path.normpath(args.cache_dir)).removeprefix("storyseedling-")
        series_ref = slug

    try:
        session = make_session(args.impersonate)
    except RuntimeError as e:
        print(f"  {e}", file=sys.stderr)
        sys.exit(1)
    if args.impersonate:
        print(f"  TLS fingerprint impersonation: {args.impersonate}")
    if args.cookies:
        try:
            n = load_cookies(session, args.cookies)
            print(f"  loaded {n} cookies from {args.cookies}")
        except Exception as e:
            print(f"  --cookies failed: {e}", file=sys.stderr)
            sys.exit(1)

    meta = {}
    series_id = series_ref
    slug = series_ref if isinstance(series_ref, str) else None
    if not args.offline:
        try:
            series_id, slug = resolve_series(session, str(series_ref))
        except Exception as e:
            print(f"  series lookup failed: {e}", file=sys.stderr)
            sys.exit(1)

    if not args.no_meta and not args.offline:
        print("Fetching novel metadata ...")
        try:
            meta = get_novel_meta(session, series_id)
            print(f"  title: {meta.get('title')}")
            print(f"  author: {meta.get('author')}")
        except Exception as e:
            print(f"  metadata failed: {e}", file=sys.stderr)

    # Prefer the series slug from metadata for the cache dir and the
    # default output name; fall back to the URL's id/slug.
    slug = meta.get("slug") or slug or (str(series_id) if series_id else series_ref)
    cache_dir = args.cache_dir or os.path.join(".cache", f"storyseedling-{slug}")

    cover_bytes = None
    if not args.no_cover and not args.offline and meta.get("cover_url"):
        print("Fetching cover ...")
        try:
            cover_bytes = get_cover_bytes(session, meta["cover_url"])
            print(f"  cover: {len(cover_bytes)//1024} KB jpeg")
        except Exception as e:
            print(f"  cover failed: {e}", file=sys.stderr)

    if args.offline:
        print("Offline mode: reading chapter list from cache ...")
        chapters = chapters_from_cache(cache_dir)
        print(f"Found {len(chapters)} cached chapter(s).")
    else:
        print("Fetching chapter list ...")
        chapters = get_chapters(session, series_id, meta.get("title"),
                                args.min_delay, args.max_delay)
        print(f"Found {len(chapters)} chapters.")
    if not chapters:
        sys.exit(1)

    title = args.title or meta.get("title") or slug
    out = args.output or f"{slug}.epub"
    if not out.endswith(".epub"):
        out += ".epub"

    ok = build_epub(chapters, session, out, title, slug,
                    args.min_delay, args.max_delay,
                    args.start, args.end, meta, cover_bytes,
                    cache_dir, args.refresh, args.no_dedup,
                    offline=args.offline)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
