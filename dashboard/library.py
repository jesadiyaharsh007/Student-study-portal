"""Open data for the Books pages. No API keys.

Books   - Project Gutenberg's OPDS catalog for search, then Open Library's copy of it, then a built-in shelf
          of classics. Plain-text files for reading, from Gutenberg or its pglaf mirror.

A search never makes a page wait longer than a few seconds, whatever the sources do: a source that fails is
left alone for a few minutes, and a search that runs long hands back the built-in shelf.
"""
import html
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from functools import lru_cache

import requests
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

GUTENBERG = "https://www.gutenberg.org"
GUTENBERG_MIRROR = "https://gutenberg.pglaf.org"
OPENLIBRARY = "https://openlibrary.org"
UA = {"User-Agent": "StudentStudyPortal/1.0 (educational project; open data)"}
BROWSER_UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# Never retry, and above all never sleep on a Retry-After header. Gutenberg's maintenance page answers every
# request with "503, Retry-After: 21600" (six hours), and with the default retry urllib3 sleeps that long
# before giving up: request timeouts do not cover the sleep, so the Books page and the dashboard hung until
# Vercel killed the function.
_NO_SLEEP_RETRY = Retry(total=0, connect=0, read=0, status=0, respect_retry_after_header=False)
_session = requests.Session()
for _scheme in ("https://", "http://"):
    _session.mount(_scheme, requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=_NO_SLEEP_RETRY))

SEARCH_WAIT = 8.0                # longest a page waits for a search before showing the built-in shelf
GUTENBERG_PAUSE = 300            # after a failure, leave a source alone for this many seconds
OPENLIBRARY_PAUSE = 120
BOOKS_TTL = 1800


class LibraryError(Exception):
    """A source could not be reached or returned something unusable."""


# ----------------------------------------------------------------------------- cache and outages

_cache = {}
_cache_lock = threading.Lock()
_inflight = {}                   # search key -> Future, so visitors asking the same thing share one fetch
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="library")
_down_until = {"gutenberg": 0.0, "openlibrary": 0.0}


def _is_down(source):
    return time.monotonic() < _down_until[source]


def _mark_down(source, seconds):
    _down_until[source] = time.monotonic() + seconds


def _store(key, value, ttl):
    with _cache_lock:
        if len(_cache) > 200:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:50]:
                _cache.pop(k, None)
        _cache[key] = (time.monotonic() + ttl, value)


def reset_state():
    """Forget cached searches and known outages (used by the tests)."""
    with _cache_lock:
        _cache.clear()
        _inflight.clear()
    for source in _down_until:
        _down_until[source] = 0.0


# ============================================================================= BOOKS

TOPICS = (
    ("popular", "Most read", ""),
    ("science", "Science", "science"),
    ("math", "Mathematics", "mathematics"),
    ("computing", "Computing", "computer"),
    ("history", "History", "history"),
    ("literature", "Literature", "literature"),
    ("philosophy", "Philosophy", "philosophy"),
    ("poetry", "Poetry", "poetry"),
    ("adventure", "Adventure", "adventure"),
)
_NS = {"a": "http://www.w3.org/2005/Atom", "dc": "http://purl.org/dc/terms/"}
_ID = re.compile(r"/ebooks/(\d+)")
PAGE_SIZE = 24

# The built-in shelf, shown when no catalog answers in time. Every id was checked against the pglaf mirror:
# it is this exact book and it has a plain-text edition, so "Read now" works even while gutenberg.org is down.
# (Many maths classics, e.g. Calculus Made Easy, are PDF/LaTeX only and cannot be opened in the reader.)
_CURATED_CATALOG = (
    (1342, "Pride and Prejudice", "Jane Austen", ("literature", "popular")),
    (84, "Frankenstein; Or, The Modern Prometheus", "Mary Wollstonecraft Shelley", ("literature", "science", "popular")),
    (11, "Alice's Adventures in Wonderland", "Lewis Carroll", ("literature", "adventure", "popular")),
    (1661, "The Adventures of Sherlock Holmes", "Arthur Conan Doyle", ("literature", "adventure", "popular")),
    (345, "Dracula", "Bram Stoker", ("literature", "adventure", "popular")),
    (174, "The Picture of Dorian Gray", "Oscar Wilde", ("literature", "philosophy", "popular")),
    (2701, "Moby Dick; Or, The Whale", "Herman Melville", ("adventure", "literature", "popular")),
    (5200, "Metamorphosis", "Franz Kafka", ("literature", "philosophy", "popular")),
    (1232, "The Prince", "Niccolò Machiavelli", ("history", "philosophy", "popular")),
    (1080, "A Modest Proposal", "Jonathan Swift", ("literature", "history")),
    (1260, "Jane Eyre: An Autobiography", "Charlotte Brontë", ("literature", "popular")),
    (98, "A Tale of Two Cities", "Charles Dickens", ("literature", "history", "popular")),
    (1400, "Great Expectations", "Charles Dickens", ("literature",)),
    (2600, "War and Peace", "Leo Tolstoy", ("literature", "history")),
    (1952, "The Yellow Wallpaper", "Charlotte Perkins Gilman", ("literature",)),
    (1228, "On the Origin of Species", "Charles Darwin", ("science", "popular")),
    (30155, "Relativity: The Special and General Theory", "Albert Einstein", ("science", "mathematics", "popular")),
    (28233, "Philosophiae Naturalis Principia Mathematica", "Isaac Newton", ("mathematics", "science")),
    (201, "Flatland: A Romance of Many Dimensions", "Edwin A. Abbott", ("mathematics", "science", "literature")),
    (33504, "Opticks", "Isaac Newton", ("science", "mathematics")),
    (14474, "The Chemical History of a Candle", "Michael Faraday", ("science",)),
    (729, "Hackers, Heroes of the Computer Revolution", "Steven Levy", ("computer", "programming", "history", "popular")),
    (101, "The Hacker Crackdown: Law and Disorder on the Electronic Frontier", "Bruce Sterling", ("computer", "programming", "history")),
    (30142, "Little Brother", "Cory Doctorow", ("computer", "programming", "literature")),
    (3207, "Leviathan", "Thomas Hobbes", ("philosophy", "history")),
    (1497, "The Republic", "Plato", ("philosophy", "history", "popular")),
    (4280, "Critique of Pure Reason", "Immanuel Kant", ("philosophy",)),
    (2680, "Meditations", "Marcus Aurelius", ("philosophy", "history", "popular")),
    (1727, "The Odyssey", "Homer", ("poetry", "adventure", "literature", "popular")),
    (6130, "The Iliad", "Homer", ("poetry", "history", "literature")),
    (1322, "Leaves of Grass", "Walt Whitman", ("poetry", "literature")),
    (1065, "The Raven", "Edgar Allan Poe", ("poetry",)),
    (219, "Heart of Darkness", "Joseph Conrad", ("adventure", "literature")),
    (120, "Treasure Island", "Robert Louis Stevenson", ("adventure", "literature", "popular")),
    (35, "The Time Machine", "H. G. Wells", ("adventure", "science", "popular")),
    (36, "The War of the Worlds", "H. G. Wells", ("adventure", "science")),
)


def curated_books(query="", limit=PAGE_SIZE):
    """Books from the built-in shelf whose topic, title or author matches `query` (all of them when it is empty)."""
    q = (query or "").strip().lower()
    return [
        {"id": gid, "title": title, "authors": authors,
         "cover": f"{GUTENBERG_MIRROR}/cache/epub/{gid}/pg{gid}.cover.medium.jpg"}
        for gid, title, authors, tags in _CURATED_CATALOG
        if not q or q in tags or q in title.lower() or q in authors.lower()
    ][:limit]


def _search_gutenberg_opds(query, page):
    if _is_down("gutenberg"):
        raise LibraryError("Gutenberg failed a moment ago; not asking again yet")
    params = {"start_index": (page - 1) * PAGE_SIZE + 1}
    if query:
        params["query"] = query
    else:
        params["sort_order"] = "downloads"
    try:
        r = _session.get(f"{GUTENBERG}/ebooks/search.opds/", params=params, headers=UA, timeout=(2.5, 4))
        r.raise_for_status()
        root = ET.fromstring(r.content)
    except (requests.RequestException, ET.ParseError):
        _mark_down("gutenberg", GUTENBERG_PAUSE)
        raise
    books = []
    for entry in root.findall("a:entry", _NS):
        ident = (entry.findtext("a:id", default="", namespaces=_NS) or "")
        m = _ID.search(ident)
        if not m:
            continue  # "Authors" / "Subjects" shortcut rows
        gid = int(m.group(1))
        names = [n.text for n in entry.findall("a:author/a:name", _NS) if n.text]
        summary = (entry.findtext("a:content", default="", namespaces=_NS) or "").strip()
        books.append({
            "id": gid,
            "title": _tidy_title(entry.findtext("a:title", default="Untitled", namespaces=_NS)),
            # the catalog puts the author line in <content> for most entries
            "authors": ", ".join(_tidy_author(n) for n in (names or [summary]) if n)[:120],
            "cover": f"{GUTENBERG}/cache/epub/{gid}/pg{gid}.cover.medium.jpg",
        })
    has_next = len(books) > PAGE_SIZE or any(link.get("rel") == "next" for link in root.findall("a:link", _NS))
    return {"books": books[:PAGE_SIZE], "has_next": has_next}


def _search_openlibrary_gutenberg(query, page):
    """Fallback catalog via Open Library when Project Gutenberg's OPDS feed is unavailable."""
    if _is_down("openlibrary"):
        raise LibraryError("Open Library failed a moment ago; not asking again yet")
    ol_query = f"{query} id_project_gutenberg:[* TO *]" if query else "id_project_gutenberg:[* TO *]"
    params = {
        "q": ol_query,
        "page": page,
        "limit": PAGE_SIZE + 4,
        "fields": "key,title,author_name,cover_i,id_project_gutenberg",
    }
    try:
        r = _session.get(f"{OPENLIBRARY}/search.json", params=params, headers=UA, timeout=(2.5, 4))
        r.raise_for_status()
        data = r.json()
    except (requests.RequestException, ValueError):
        _mark_down("openlibrary", OPENLIBRARY_PAUSE)
        raise
    books = []
    seen = set()
    for doc in data.get("docs") or []:
        gids = [str(x) for x in (doc.get("id_project_gutenberg") or []) if str(x).isdigit()]
        if not gids:
            continue
        gid = int(gids[0])
        if gid in seen:
            continue
        seen.add(gid)
        cover_i = doc.get("cover_i")
        cover = f"https://covers.openlibrary.org/b/id/{cover_i}-M.jpg" if cover_i else f"{GUTENBERG_MIRROR}/cache/epub/{gid}/pg{gid}.cover.medium.jpg"
        authors = ", ".join(_tidy_author(a) for a in (doc.get("author_name") or [])[:3] if a)[:120]
        books.append({
            "id": gid,
            "title": _tidy_title(doc.get("title") or "Untitled"),
            "authors": authors,
            "cover": cover,
        })
        if len(books) >= PAGE_SIZE:
            break
    num_found = int(data.get("numFound") or 0)
    has_next = page * PAGE_SIZE < num_found and len(books) >= PAGE_SIZE // 2
    return {"books": books, "has_next": has_next}


def _lookup(query, page):
    """Gutenberg's own catalog, else Open Library's copy of it. Raises LibraryError when neither answers."""
    try:
        return _search_gutenberg_opds(query, page)
    except (requests.RequestException, ET.ParseError, LibraryError) as exc:
        log.warning("Gutenberg catalog unavailable (%s); asking Open Library", exc)
    try:
        return _search_openlibrary_gutenberg(query, page)
    except (requests.RequestException, ValueError, KeyError, LibraryError) as exc:
        log.warning("Open Library unavailable too (%s)", exc)
        raise LibraryError("No book catalog is answering right now") from exc


def _fetch(key, query, page):
    try:
        value = _lookup(query, page)
        _store(key, value, BOOKS_TTL)
        return value
    finally:
        with _cache_lock:
            _inflight.pop(key, None)


def search_books(query="", page=1, wait=SEARCH_WAIT):
    """Search Project Gutenberg's catalog. Empty query = most downloaded. Returns {'books': [...], 'has_next': bool}.

    Waits at most `wait` seconds. When the catalogs fail or run long, page 1 comes from the built-in shelf
    instead (marked "fallback": True) while the real search carries on in the background and fills the cache
    for the next visitor. Raises LibraryError only when there is nothing at all to show.
    """
    page = max(1, min(int(page or 1), 40))
    query = (query or "").strip()[:100]
    key = ("books", query.lower(), page)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        job = _inflight.get(key)
        if job is None:
            job = _inflight[key] = _pool.submit(_fetch, key, query, page)
    try:
        return job.result(timeout=wait)
    except FutureTimeout:
        reason = f"No book catalog answered within {wait:g} seconds"
    except LibraryError as exc:
        reason = str(exc)
    except Exception as exc:                 # a surprise from a source must not take the page down with it
        log.exception("book search failed")
        reason = str(exc)
    shelf = curated_books(query) if page == 1 else []
    if shelf:
        return {"books": shelf, "has_next": False, "fallback": True}
    raise LibraryError(reason)


def _tidy_title(title):
    return re.sub(r"\s+", " ", title or "").strip()


def _tidy_author(name):
    # "Austen, Jane, 1775-1817" -> "Jane Austen"
    name = (name or "").strip()
    m = re.match(r"^([^,]+),\s*([^,\d][^,]*?)(?:,\s*[\d\-\? ]+.*)?$", name)
    if m:
        return f"{m.group(2).strip()} {m.group(1).strip()}"
    return re.sub(r",?\s*\d{3,4}\??-.*$", "", name).strip()


# ----------------------------------------------------------------------------- reading text

class BookUnavailable(Exception):
    pass


_TEXT_URLS = (
    GUTENBERG + "/cache/epub/{id}/pg{id}.txt",
    GUTENBERG + "/files/{id}/{id}-0.txt",
    GUTENBERG + "/ebooks/{id}.txt.utf-8",
    GUTENBERG_MIRROR + "/cache/epub/{id}/pg{id}.txt",
    GUTENBERG_MIRROR + "/files/{id}/{id}-0.txt",
)
_MAX_BYTES = 8 * 1024 * 1024


def _fetch_text(gid):
    last = None
    for pattern in _TEXT_URLS:
        on_main_site = pattern.startswith(GUTENBERG + "/")
        if on_main_site and _is_down("gutenberg"):
            continue                                # straight to the mirror while gutenberg.org is down
        try:
            r = _session.get(pattern.format(id=gid), headers=UA, timeout=(4, 15), stream=True)
            if r.status_code != 200:
                last = f"HTTP {r.status_code}"
                if on_main_site and r.status_code >= 500:
                    _mark_down("gutenberg", GUTENBERG_PAUSE)
                r.close()
                continue
            raw = r.raw.read(_MAX_BYTES + 1, decode_content=True)
            if len(raw) > _MAX_BYTES:
                raise BookUnavailable("This book is too large to open here.")
            for enc in ("utf-8-sig", "latin-1"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
        except requests.RequestException as exc:
            last = str(exc)
            if on_main_site:
                _mark_down("gutenberg", GUTENBERG_PAUSE)
    raise BookUnavailable(last or "The text is not available.")


@lru_cache(maxsize=6)
def load_book(gid):
    """Download and shape one book into chapters. Cached in memory for the life of the server instance."""
    return parse_gutenberg(_fetch_text(int(gid)), int(gid))


_HEAD_WORD = re.compile(
    r"^(chapter|book|part|section|volume|act|scene|canto|letter|stave|preface|introduction|prologue|epilogue|appendix|"
    r"conclusion|foreword|dedication|prelude|contents|argument|prefatory|proem)\b", re.I)
_NUMBERISH = re.compile(r"^(?:[IVXLCDM]{1,8}|\d{1,3})[\.\):]?$")


def _clean_heading(title):
    title = re.sub(r"[\[\]]", "", title)
    return re.sub(r"\s+", " ", title).strip(" .:·")


def _is_heading(raw):
    lines = [ln.strip() for ln in raw.strip().split("\n") if ln.strip()]
    if not lines or len(lines) > 3 or sum(len(x) for x in lines) > 100:
        return None
    first = lines[0]
    if _HEAD_WORD.match(first) or _NUMBERISH.match(first):
        title = " · ".join(x.strip(" .") if i == 0 else x for i, x in enumerate(lines))
        return _clean_heading(title) or None
    return None


def _inline(text):
    text = html.escape(text, quote=False)
    text = re.sub(r"(?<![\w])_([^_\n]+?)_(?![\w])", r"<em>\1</em>", text)
    return text


def _para_html(raw):
    s = raw.strip("\n")
    flat = re.sub(r"\s+", " ", s).strip()
    if re.match(r"^\[(Illustration|Footnote|Transcriber)", flat, re.I) and len(flat) < 400:
        return '<p class="fig">' + _inline(flat) + "</p>"
    lines = [ln.rstrip() for ln in s.split("\n")]
    if len(lines) >= 3 and sum(len(x) for x in lines) / len(lines) < 46 and max(len(x) for x in lines) < 70:
        return '<p class="verse">' + "<br>".join(_inline(x.strip()) for x in lines if x.strip()) + "</p>"
    return "<p>" + _inline(flat) + "</p>"


def _meta(text, key):
    m = re.search(rf"^{key}:\s*(.+(?:\n[ \t]+\S.*)*)", text[:6000], re.I | re.M)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def parse_gutenberg(text, gid):
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("﻿", "")
    title = _meta(text, "Title")
    author = _meta(text, "Author")
    start = re.search(r"\*\*\*\s*START OF (?:THE |THIS )?PROJECT GUTENBERG EBOOK[^\n]*\n", text, re.I)
    end = re.search(r"\*\*\*\s*END OF (?:THE |THIS )?PROJECT GUTENBERG EBOOK", text, re.I)
    body = text[start.end() if start else 0: end.start() if end else len(text)].strip("\n")

    paragraphs = [p for p in re.split(r"\n[ \t]*\n+", body) if p.strip()]
    chapters, cur = [], {"title": "Beginning", "paras": [], "chars": 0}

    def close():
        if cur["paras"]:
            chapters.append({"title": cur["title"], "paras": cur["paras"], "chars": cur["chars"]})

    for raw in paragraphs:
        head = _is_heading(raw)
        if head and cur["chars"] >= 250:
            close()
            cur = {"title": head, "paras": [], "chars": 0}
            continue
        if head and not cur["paras"]:
            # consecutive headings ("BOOK I" then "CHAPTER II") share one title; a bare "Contents" label is replaced
            replace = cur["title"] == "Beginning" or cur["title"].lower().startswith("contents")
            cur["title"] = head if replace else cur["title"] + " · " + head
            continue
        cur["paras"].append(_para_html(raw))
        cur["chars"] += len(raw)
    close()

    # merge tiny leftovers (contents lists, half-title pages) into the next section
    merged = []
    for ch in chapters:
        if merged and merged[-1]["chars"] < 250:
            prev = merged.pop()
            ch = {"title": ch["title"] if ch["title"] != "Beginning" else prev["title"], "paras": prev["paras"] + ch["paras"], "chars": prev["chars"] + ch["chars"]}
        merged.append(ch)
    chapters = merged

    total_chars = sum(c["chars"] for c in chapters)
    if len(chapters) < 3 and total_chars > 24000:  # no usable headings: cut into even parts at paragraph borders
        flat = [p for c in chapters for p in c["paras"]]
        chapters, buf, size = [], [], 0
        for p in flat:
            buf.append(p)
            size += len(p)
            if size >= 14000:
                chapters.append({"title": f"Part {len(chapters) + 1}", "paras": buf, "chars": size})
                buf, size = [], 0
        if buf:
            chapters.append({"title": f"Part {len(chapters) + 1}", "paras": buf, "chars": size})

    out = []
    for i, c in enumerate(chapters):
        words = max(1, c["chars"] // 6)
        out.append({"i": i, "t": c["title"][:120], "html": "".join(c["paras"]), "words": words})
    if not out:
        raise BookUnavailable("This book has no readable text.")
    return {
        "id": gid,
        "title": title or f"Book {gid}",
        "author": _tidy_author(author),
        "cover": f"{GUTENBERG}/cache/epub/{gid}/pg{gid}.cover.medium.jpg",
        "words": sum(c["words"] for c in out),
        "chapters": out,
        "source": f"{GUTENBERG}/ebooks/{gid}",
    }
