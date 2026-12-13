"""Feed fetching and parsing.

Everything here resolves to a :class:`ParsedFeed`: RSS/Atom via feedparser
and, for sites that publish no feed at all, the ``jekyll_listing`` parser
that rebuilds entries from a blog-index HTML page. The raw feedparser dicts
never escape this module.
"""

from __future__ import annotations

import calendar
import errno
import functools
import gzip
import http.client
import ipaddress
import json
import re
import selectors
import socket
import ssl
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape as html_escape, unescape as html_unescape
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Sequence
from urllib.parse import urljoin, urlparse, urlunparse

import feedparser
from bs4 import BeautifulSoup
from feedparser.sanitizer import _sanitize_html
from feedparser.urls import resolve_relative_uris
from loguru import logger


@dataclass
class FeedConfig:
    """One catalog entry from the JSON feed list."""

    url: str
    name: Optional[str] = None
    site: Optional[str] = None
    owner: Optional[str] = None
    category: Optional[str] = None
    description: Optional[str] = None
    accent_color: Optional[str] = None
    tags: Optional[list[str]] = None
    pinned: bool = False
    parser: Optional[str] = None
    batch_size: Optional[int] = None


def load_feed_configs_from_file(path: str) -> list[FeedConfig]:
    """Load the JSON feed catalog: a list of URLs/objects, or {"feeds": [...]}."""
    feed_path = Path(path).expanduser()
    if not feed_path.is_absolute():
        feed_path = Path(__file__).resolve().parent / feed_path
    if not feed_path.exists():
        raise FileNotFoundError(f"Feed list {feed_path} does not exist")

    try:
        data = json.loads(feed_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Unable to parse feed list {feed_path}: {exc}") from exc

    if isinstance(data, dict):
        entries = data.get("feeds", [])
    elif isinstance(data, list):
        entries = data
    else:
        raise ValueError(f"Unsupported feed list structure in {feed_path}")

    configs: list[FeedConfig] = []
    for entry in entries:
        if isinstance(entry, str):
            url = entry.strip()
            if url:
                configs.append(FeedConfig(url=url))
            continue
        if not isinstance(entry, dict):
            continue
        url = (entry.get("feed") or entry.get("url") or "").strip()
        if not url:
            continue
        tags = entry.get("tags") or []
        if isinstance(tags, str):
            tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
        elif isinstance(tags, list):
            tags = [str(tag).strip() for tag in tags if str(tag).strip()]
        else:
            tags = []
        raw_batch_size = entry.get("batch_size")
        batch_size: Optional[int] = None
        if raw_batch_size is not None and str(raw_batch_size).strip() != "":
            try:
                parsed_batch = int(raw_batch_size)
                if parsed_batch > 1:
                    batch_size = parsed_batch
            except (TypeError, ValueError):
                batch_size = None
        configs.append(
            FeedConfig(
                url=url,
                name=(entry.get("name") or "").strip() or None,
                site=(entry.get("site") or "").strip() or None,
                owner=(entry.get("owner") or "").strip() or None,
                category=(entry.get("category") or "").strip() or None,
                description=(entry.get("description") or "").strip() or None,
                accent_color=(entry.get("accent_color") or "").strip() or None,
                tags=tags or None,
                pinned=bool(entry.get("pinned")),
                parser=(entry.get("parser") or "").strip() or None,
                batch_size=batch_size,
            )
        )
    return configs


@dataclass
class FeedPost:
    id: str
    url: str
    title: str
    published: datetime
    content_html: str
    content_text: str
    source: str
    feed_url: str
    source_name: Optional[str] = None
    source_owner: Optional[str] = None
    source_category: Optional[str] = None
    source_site: Optional[str] = None
    source_description: Optional[str] = None
    source_tags: Optional[List[str]] = None
    source_accent: Optional[str] = None
    summary: Optional[str] = None
    translation: Optional[str] = None
    pinned: bool = False
    timestamp_known: bool = True
    digest_mode: str = "full"
    batch_size: Optional[int] = None


@dataclass
class Entry:
    """A normalized feed entry, independent of the source format."""

    id: str
    link: str
    title: str
    published: Optional[datetime]
    # Final HTML, from parsers that produce it themselves (jekyll_listing).
    content_html: str
    # A feedparser entry instead carries the payloads its feed offered, best
    # first, each as (markup as the feed gave it, feedparser's detail dict).
    # _entry_html() finishes one, for the entries fetch_recent_posts() keeps.
    raw_content: Sequence[tuple[str, Mapping[str, Any]]] = ()


@dataclass
class ParsedFeed:
    title: str
    entries: List[Entry] = field(default_factory=list)


_FEED_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "application/rss+xml, application/atom+xml, application/xml, text/xml, "
        "text/html;q=0.9, */*;q=0.8"
    ),
}

# Budget for the TCP handshake across all of a host's addresses, raced. A
# host that has not answered by then is down for this run.
_CONNECT_TIMEOUT = 8.0
# RFC 8305 "Connection Attempt Delay": the head start each address gets
# before the next one is tried alongside it.
_CONNECT_STAGGER = 0.25
# Per socket operation once connected (TLS handshake, each read).
_READ_TIMEOUT = 20.0

_INVALID_XML_BYTES = re.compile(rb"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")
_INVALID_XML_CHARS = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\uD800-\uDFFF\uFFFE\uFFFF]")
_BARE_AMPERSAND = re.compile(r"&(?!(#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);)")
_FEED_SUFFIXES = (
    "feed",
    "feed/",
    "rss",
    "rss.xml",
    "atom.xml",
    "index.xml",
    "posts.atom",
    "rss20.xml",
)

# Feeds like Mastodon RSS have no separate title field, so the whole post
# text becomes the title; cap it so digest headings stay readable.
_TITLE_MAX_LEN = 140

# Excerpt-only feeds (e.g. Google Research) ship just a category label in
# their entries. Below this many characters of body text we fetch the
# article page itself and extract the main content.
_MIN_CONTENT_CHARS = 200
_MAX_ARTICLE_FETCHES_PER_FEED = 6

# Class/id tokens that mark boilerplate inside a fetched article page.
# Matched per whitespace-separated token only: substring matching deleted
# whole articles whose content wrapper happened to say "comment-enabled".
_PAGE_JUNK_TOKENS = frozenset(
    (
        "comment", "comments", "comment-form", "comment-list", "comment-reply",
        "comment-respond", "respond", "sidebar", "widget", "widgets",
        "widget-area", "nav", "navigation", "navbar", "topnav", "footer",
        "related", "related-posts", "share", "sharing", "social",
        "subscribe", "subscription", "newsletter", "breadcrumb",
        "breadcrumbs", "pagination", "pager", "promo", "advert",
        "advertisement", "ads", "byline", "entry-tags", "post-tags",
        "taglist", "tags", "entry-meta", "post-meta", "asset-meta",
        "postmetadata", "entry-footer", "post-footer", "meta",
    )
)

# Plain-text boilerplate prefixes (WordPress/Movable-Type footers that ship
# inside the content area with no distinguishing class).
_BOILER_PREFIXES = (
    "tags:", "tagged with:", "posted on", "posted in", "subscribe to",
    "leave a comment", "cancel reply", "blog moderation policy",
    "related posts", "related articles", "powered by", "share this",
    "skip to content", "sidebar photo", "comment on this entry",
    "this entry was posted", "categories:", "filed under",
)
_BOILER_EXACT = {"related posts", "related articles", "see also"}
_LEADING_NAV_WORDS = {"home", "blog", "menu", "search", "skip to content"}
# A single short tag-like token, optionally comma-prefixed (tag clouds).
_BARE_TAG_LINE = re.compile(r"[,;]?\s*[A-Za-z0-9_.#/\-]{1,30}")

# Pathological article pages can reach tens of MB; never read more than this.
_MAX_ARTICLE_BYTES = 3_000_000


def _strip_page_junk(container) -> None:
    def _remove(tags) -> None:
        for tag in tags:
            # An ancestor may already have been decomposed, nulling attrs.
            if getattr(tag, "attrs", None) is None:
                continue
            # Themes abuse <aside>/<header>/<footer> as article wrappers
            # (e.g. ML@CMU wraps posts in <aside class="post-N">); only
            # remove them when they don't hold the page heading.
            if tag.name in ("aside", "header", "footer") and tag.find("h1") is not None:
                continue
            tag.decompose()

    _remove(
        container(["script", "style", "nav", "aside", "header", "footer", "form", "noscript"])
    )
    doomed = []
    for tag in container.find_all(True):
        if getattr(tag, "attrs", None) is None:
            continue
        if tag.find("h1") is not None:
            # A container holding the page heading is the article itself,
            # however its classes look.
            continue
        identifiers = " ".join(tag.get("class") or []) + " " + (tag.get("id") or "")
        if identifiers and any(
            token.lower() in _PAGE_JUNK_TOKENS for token in identifiers.split()
        ):
            doomed.append(tag)
    _remove(doomed)


def _normalize_text_blocks(raw: str) -> str:
    """Rejoin lines that inline tags split mid-sentence.

    ``get_text("\\n")`` breaks at every inline element (``Comcast has
    <em>added</em> motion`` becomes three lines); join a line back to the
    previous one when the previous does not end a sentence and the line
    starts lowercase. Blank lines (real paragraph breaks) are preserved.
    """
    out: list[str] = []
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            out.append("")
            continue
        if out and out[-1]:
            prev = out[-1]
            if prev[-1] not in ".!?:;…\"'」』）)" and line[:1].islower():
                out[-1] = prev + " " + line
                continue
        out.append(line)
    return "\n".join(out).strip()


def _trim_boilerplate_lines(text: str) -> str:
    """Drop nav-ish leading lines and WordPress/Metafilter-style footers.

    Only lines that *start with* a boilerplate prefix count, so real
    sentences merely containing "posted on the forum" survive. A standalone
    "Related posts" heading truncates everything after it.
    """
    lines = [line.rstrip() for line in text.split("\n")]

    cut = None
    for idx, line in enumerate(lines):
        low = line.strip().lower().lstrip("←→·|—- ")
        if low in _BOILER_EXACT:
            cut = idx
            break
    if cut is not None:
        lines = lines[:cut]

    def is_boiler(line: str) -> bool:
        low = line.strip().lower().lstrip("←→·|—- ")
        if not low:
            return True
        if low.startswith("http://") or low.startswith("https://"):
            return len(low) < 120
        if len(line) < 200 and any(
            low.startswith(prefix) for prefix in _BOILER_PREFIXES
        ):
            return True
        # Trailing bare tag tokens ("reddit", ", seo", ", openai") that tag
        # clouds emit as separate lines.
        return bool(_BARE_TAG_LINE.fullmatch(line.strip()))

    start = 0
    while start < len(lines) and (
        not lines[start].strip()
        or (
            lines[start].strip().lower() in _LEADING_NAV_WORDS
            and len(lines[start].strip()) < 30
        )
    ):
        start += 1
    end = len(lines)
    while end > start and is_boiler(lines[end - 1]):
        end -= 1
    trimmed = "\n".join(lines[start:end]).strip()
    if not trimmed:
        # Everything looked like boilerplate (a lone tag-like word, say) —
        # keep the original rather than shipping an empty body.
        return text.strip()
    return trimmed


def _fetch_article_page(url: str) -> bytes | None:
    try:
        return _fetch_feed_bytes(url, attempts=2, max_bytes=_MAX_ARTICLE_BYTES)
    except Exception:
        return None


def _fetch_article_content(
    url: str, current_text: str = "", feed_url: str | None = None
) -> tuple[str, str] | None:
    """Fetch an article page and extract (html, text) of its main content.

    Precise containers (article / .entry-content) win even when short — a
    link-post's body legitimately is one sentence — while broad containers
    (main / body / whole page) must clear a higher bar. Everything gets
    boilerplate stripped, and the result only replaces the feed text when it
    adds real substance; otherwise callers keep what the feed itself
    provided. When the entry links to a dead/moved domain, the same path is
    retried on the feed's own host (e.g. vitalik.ca -> vitalik.eth.limo).
    """
    payload = _fetch_article_page(url)
    if payload is None and feed_url:
        feed_host = urlparse(feed_url).netloc
        link_host = urlparse(url).netloc
        if feed_host and link_host and feed_host != link_host:
            swapped = urlunparse(
                urlparse(url)._replace(scheme="https", netloc=feed_host)
            )
            payload = _fetch_article_page(swapped)
    if payload is None:
        return None
    soup = BeautifulSoup(payload.decode("utf-8", errors="replace"), "html.parser")
    _strip_page_junk(soup)

    candidates = (
        ("[itemprop=articleBody]", 60),
        (".entry-content", 60),
        (".post-content", 60),
        ("article", 60),
        ("main", 200),
        ("body", 300),
        (None, 400),  # whole page: last resort for container-less markup
    )
    for selector, floor in candidates:
        node = soup.select_one(selector) if selector else soup
        if node is None:
            continue
        text = _trim_boilerplate_lines(
            _normalize_text_blocks(node.get_text("\n"))
        )
        if len(text) < floor:
            continue
        if current_text and len(text) < len(current_text) + 120:
            # The page holds little beyond what the feed already gave.
            return None
        return node.decode(), text
    return None


# Feeds occasionally omit entry timestamps. Entries near the top of such
# feeds are usually recent, so include the first few as "now" and let the
# run-state seen-list suppress repeats; undated entries never evict dated
# ones from the per-feed limit.
_UNDATED_HEAD_LIMIT = 5


def _parse_datetime(struct_time: time.struct_time | None) -> datetime | None:
    if struct_time is None:
        return None
    try:
        timestamp = calendar.timegm(struct_time)
        return datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (OverflowError, ValueError, OSError):
        # Pre-1970 or out-of-range dates raise on Windows (fromtimestamp
        # rejects negative values); treat them as missing timestamps.
        return None


def _extract_entry_datetime(entry: Mapping[str, Any]) -> datetime | None:
    for field_name in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = _parse_datetime(entry.get(field_name))
        if parsed is not None:
            return parsed
    return None


def _assert_public_host(url: str) -> None:
    """Only public http(s) hosts may be fetched.

    Feed catalogs are operator-authored, but every request still goes
    through this gate: non-http(s) schemes and hostnames that resolve to
    loopback/private/link-local addresses (localhost, cloud metadata,
    internal services) are refused before any connection is made.
    """
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Refusing non-http(s) fetch URL: {url!r}")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"Refusing fetch URL without a hostname: {url!r}")
    try:
        addrinfos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise ValueError(f"Cannot resolve feed host {hostname!r}: {exc}") from exc
    for info in addrinfos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise ValueError(
                f"Refusing fetch to non-public address {address} for {url!r}"
            )


class _ConnectTimeout(TimeoutError):
    """No address of the host completed a handshake within the connect budget."""


def _race_connect(
    addrinfos,
    *,
    timeout: float = _CONNECT_TIMEOUT,
    stagger: float = _CONNECT_STAGGER,
) -> socket.socket:
    """Connect to whichever address completes its handshake first.

    ``socket.create_connection`` walks a host's addresses one at a time and
    gives each the full timeout, so a host whose first A record is
    unreachable costs a whole timeout on every request although its second
    answers in milliseconds. Here each address gets a ``stagger`` head start
    over the next and all of them share one ``timeout`` (Happy Eyeballs,
    RFC 8305). The returned socket is still non-blocking.
    """
    deadline = time.monotonic() + timeout
    waiting = list(addrinfos)
    pending: list[socket.socket] = []
    failure: OSError | None = None
    with selectors.DefaultSelector() as selector:
        try:
            while waiting or pending:
                if waiting:
                    family, kind, proto, _, address = waiting.pop(0)
                    sock = socket.socket(family, kind, proto)
                    sock.setblocking(False)
                    try:
                        sock.connect(address)
                    except BlockingIOError:
                        pass  # handshake under way
                    except OSError as exc:
                        sock.close()
                        failure = exc
                        continue
                    selector.register(sock, selectors.EVENT_WRITE, address[0])
                    pending.append(sock)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _ConnectTimeout("timed out")
                wait = min(stagger, remaining) if waiting else remaining
                for key, _ in selector.select(wait):
                    sock = key.fileobj
                    selector.unregister(sock)
                    pending.remove(sock)
                    code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if code == 0:
                        return sock
                    sock.close()
                    failure = OSError(
                        code,
                        f"connect to {key.data} failed "
                        f"({errno.errorcode.get(code, code)})",
                    )
        finally:
            for sock in pending:
                sock.close()
    raise failure or OSError("host has no addresses")


def _connect_racing(address, timeout=_READ_TIMEOUT, source_address=None) -> socket.socket:
    """``socket.create_connection`` stand-in for every feed request."""
    host, port = address
    sock = _race_connect(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
    sock.settimeout(timeout)
    return sock


class _RacingHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_racing


class _RacingHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_racing


class _RacingHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_RacingHTTPConnection, req)


def _truststore_ssl_context() -> ssl.SSLContext | None:
    """Build an OS-native SSLContext via truststore when available.

    Used only as a fallback after OpenSSL raises SSLCertVerificationError
    (e.g. Columbia Math on Windows hosts whose local ROOT store has not yet
    cached SSL.com's root CA). Keeping the default OpenSSL context on the
    primary opener preserves the normal TLS fingerprint so CDNs like
    WordPress.com (a8c-cdn) do not issue 403 browser challenges.
    """
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        return None


class _RacingHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(
            _RacingHTTPSConnection,
            req,
            context=self._context,
            check_hostname=self._check_hostname,
        )


@functools.lru_cache(maxsize=None)
def _opener() -> urllib.request.OpenerDirector:
    # Built on first use, not at import: the proxy settings are read from the
    # environment here, and main.py loads .env after importing this module.
    return urllib.request.build_opener(_RacingHTTPHandler, _RacingHTTPSHandler)


@functools.lru_cache(maxsize=None)
def _truststore_opener() -> urllib.request.OpenerDirector | None:
    ctx = _truststore_ssl_context()
    if ctx is None:
        return None
    return urllib.request.build_opener(
        _RacingHTTPHandler(), _RacingHTTPSHandler(context=ctx)
    )


def _is_cert_verify_error(exc: BaseException) -> bool:
    return isinstance(exc, ssl.SSLCertVerificationError) or isinstance(
        getattr(exc, "reason", None), ssl.SSLCertVerificationError
    )


def _fetch_feed_bytes_once(url: str, max_bytes: int | None = None) -> bytes:
    _assert_public_host(url)
    request = urllib.request.Request(url, headers=_FEED_HEADERS)
    try:
        response_ctx = _opener().open(request, timeout=_READ_TIMEOUT)
    except Exception as exc:
        if not _is_cert_verify_error(exc):
            raise
        fallback_opener = _truststore_opener()
        if fallback_opener is None:
            raise
        response_ctx = fallback_opener.open(request, timeout=_READ_TIMEOUT)
    with response_ctx as response:
        data = response.read(max_bytes) if max_bytes else response.read()
        encoding = (response.headers.get("Content-Encoding") or "").lower()
    if encoding in ("gzip", "x-gzip"):
        data = gzip.decompress(data)
    elif encoding == "deflate":
        try:
            data = zlib.decompress(data)
        except zlib.error:
            data = zlib.decompress(data, -zlib.MAX_WBITS)
    return data


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or isinstance(
        getattr(exc, "reason", None), TimeoutError
    )


def _requests_worth_making(exc: Exception, attempts: int) -> int:
    """How many requests in total a failure like ``exc`` justifies."""
    if isinstance(exc, urllib.error.HTTPError):
        # 5xx and 429 mean "not now": wordpress.com answers 503 to part of a
        # burst of feed requests and 200 a second later. Any other status is
        # the server's answer and asking again gets the same one.
        return attempts if exc.code >= 500 or exc.code == 429 else 1
    if isinstance(getattr(exc, "reason", None), _ConnectTimeout):
        # No address answered for the whole connect budget: the host is down.
        return 1
    if _is_timeout(exc):
        # The server accepted the request and stalled: worth one more, but
        # every further one costs the full read timeout again.
        return min(attempts, 2)
    # DNS races under concurrency, connection resets: fail fast, often pass.
    return attempts


def _fetch_feed_bytes(
    url: str, attempts: int = 3, max_bytes: int | None = None
) -> bytes:
    failures = 0
    while True:
        try:
            return _fetch_feed_bytes_once(url, max_bytes)
        except Exception as exc:
            failures += 1
            if failures >= _requests_worth_making(exc, attempts):
                raise
        time.sleep(1.0 * failures)


def _sanitize_feed_payload(payload: bytes) -> bytes:
    if not payload:
        return payload
    cleaned = _INVALID_XML_BYTES.sub(b"", payload)
    text = cleaned.decode("utf-8", errors="replace")
    text = _INVALID_XML_CHARS.sub("", text)
    text = _BARE_AMPERSAND.sub("&amp;", text)
    return text.encode("utf-8")


def _looks_like_html(text: str) -> bool:
    snippet = text.lower()
    return "<html" in snippet or "<!doctype html" in snippet


def _extract_feed_links(html_text: str, base_url: str) -> list[str]:
    links: list[str] = []
    soup = BeautifulSoup(html_text, "html.parser")
    for link in soup.find_all("link"):
        rel = " ".join(link.get("rel") or []).lower()
        if "alternate" not in rel:
            continue
        link_type = (link.get("type") or "").lower()
        if "rss" not in link_type and "atom" not in link_type and "xml" not in link_type:
            continue
        href = link.get("href")
        if not href:
            continue
        links.append(urljoin(base_url, href))
    seen: set[str] = set()
    ordered: list[str] = []
    for item in links:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def _candidate_feed_urls(feed_url: str, site_url: str | None) -> list[str]:
    candidates: list[str] = []
    parsed = urlparse(feed_url)
    base = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    path = parsed.path.rstrip("/")
    if feed_url.endswith("/rss"):
        candidates.append(f"{feed_url}.xml")
    if feed_url.endswith("/feed"):
        candidates.append(f"{feed_url}/")
        candidates.append(f"{feed_url}.xml")
    if path and base:
        for suffix in _FEED_SUFFIXES:
            candidates.append(f"{base}{path}/{suffix}")
    if base:
        for suffix in _FEED_SUFFIXES:
            candidates.append(f"{base}/{suffix}")
    if site_url:
        site_parsed = urlparse(site_url)
        site_base = (
            f"{site_parsed.scheme}://{site_parsed.netloc}"
            if site_parsed.scheme and site_parsed.netloc
            else ""
        )
        site_path = site_parsed.path.rstrip("/")
        if site_base:
            for suffix in _FEED_SUFFIXES:
                candidates.append(f"{site_base}/{suffix}")
        if site_base and site_path:
            for suffix in _FEED_SUFFIXES:
                candidates.append(f"{site_base}{site_path}/{suffix}")
    seen: set[str] = set()
    ordered: list[str] = []
    for item in candidates:
        if not item or item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def _with_www(url: str) -> str | None:
    parsed = urlparse(url)
    if not parsed.netloc or parsed.netloc.startswith("www."):
        return None
    return parsed._replace(netloc=f"www.{parsed.netloc}").geturl()


class _FeedBudgetExceeded(RuntimeError):
    """Raised when a feed exhausts its candidate-URL or time budget.

    Recovery loops must not swallow this: once the budget is gone, every
    remaining candidate would fail identically.
    """


def _fetch_payload_with_www_fallback(url: str, seen: set[str]) -> tuple[bytes, str]:
    try:
        return _fetch_feed_bytes(url), url
    except Exception as original:
        fallback_url = _with_www(url)
        if not fallback_url or fallback_url in seen:
            raise
        seen.add(fallback_url)
        try:
            return _fetch_feed_bytes(fallback_url), fallback_url
        except Exception:
            # The www host was a guess; report what the real URL answered.
            raise original from None


_HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")


def _parse_payload(payload: bytes) -> feedparser.FeedParserDict:
    """Parse feed bytes, leaving embedded markup for :func:`_finish_markup`."""
    return feedparser.parse(payload, sanitize_html=False, resolve_relative_uris=False)


def _finish_markup(value: str, detail: Mapping[str, Any]) -> str:
    """Resolve relative URIs in, and sanitize, one piece of feed markup.

    feedparser does both while parsing, to every element of every entry,
    which was ~70% of the fetch phase's CPU although a feed's archive is
    mostly entries older than the window. Feeds are parsed with both steps
    off (:func:`_parse_payload`) and the markup that is actually used goes
    through the same two feedparser functions here, with the arguments
    feedparser itself passes: ``detail`` is the element's feedparser detail
    dict, markup without a declared type counts as HTML, and the encoding is
    always UTF-8 because feedparser transcodes the payload before parsing.

    One difference from letting feedparser do it: feedparser repairs
    double-encoded text (UTF-8 read as Latin-1) after sanitizing, and here
    that repair has already been attempted, on the unsanitized markup. It
    gives up on any character outside Latin-1, so such text stays unrepaired
    when the only such characters sat in markup the sanitizer deletes
    (a script, a style sheet, a dropped attribute).
    """
    content_type = detail.get("type", "text/html")
    if detail.get("value", value) != value:
        # feedparser keeps the first of two same-named elements but the
        # detail of the last, so this detail's type says nothing about
        # ``value``: treat it as HTML rather than risk leaving it as it came.
        content_type = "text/html"
    if not value or content_type not in _HTML_CONTENT_TYPES:
        return value
    value = resolve_relative_uris(value, detail.get("base") or "", "utf-8", content_type)
    return _sanitize_html(value, "utf-8", content_type)


def _entry_content(entry: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """The HTML payloads of a feedparser entry, best first, with their detail dicts."""
    summary_detail = entry.get("summary_detail") or {}
    candidates = [(detail.get("value"), detail) for detail in entry.get("content") or []]
    candidates.append((entry.get("summary"), summary_detail))
    candidates.append((summary_detail.get("value"), summary_detail))
    if "summary" not in entry:
        # feedparser answers "description" with the subtitle in that case.
        candidates.append((entry.get("subtitle"), entry.get("subtitle_detail") or {}))
    return [(value, detail) for value, detail in candidates if value]


def _entry_html(entry: Entry) -> str:
    """The entry's HTML: its own, or the first feed payload with anything in it.

    A payload can be empty once sanitized (a lone ``<script>``); the next
    one is used then, as when feedparser sanitized them all up front.
    """
    for value, detail in entry.raw_content:
        html = _finish_markup(value, detail)
        if html:
            return html
    return entry.content_html


def _entries_from_feedparser(feed: feedparser.FeedParserDict) -> List[Entry]:
    entries: List[Entry] = []
    for raw in getattr(feed, "entries", None) or []:
        link = str(getattr(raw, "link", "") or "")
        # Titles are short, so they are finished here; bodies wait until
        # fetch_recent_posts() knows which entries are inside the window.
        title = _finish_markup(
            str(getattr(raw, "title", "") or ""), raw.get("title_detail") or {}
        )
        entries.append(
            Entry(
                id=str(getattr(raw, "id", "") or link),
                link=link,
                title=html_unescape(title).strip(),
                published=_extract_entry_datetime(raw),
                content_html="",
                raw_content=_entry_content(raw),
            )
        )
    return entries


# Jekyll's default permalink encodes the publish date in the URL:
# /2026/09/15/two-decades-of-online-convex-optimization.html
_DATED_POST_PATH = re.compile(r"/(\d{4})/(\d{2})/(\d{2})/([^/?#]+)\.html?")


def _parse_jekyll_listing(listing_url: str) -> ParsedFeed:
    """Build a feed from a Jekyll blog-index HTML page.

    For sites that publish no feed at all (e.g. minregret.com), the blog
    listing page still exposes every post as <a href="/YYYY/MM/DD/slug.html">;
    the date travels in the URL and the anchor text is the post title.
    """
    payload = _fetch_feed_bytes(listing_url)
    html_text = payload.decode("utf-8", errors="replace")
    if not _looks_like_html(html_text):
        raise RuntimeError(f"Failed to parse listing {listing_url}: not an HTML page")

    soup = BeautifulSoup(html_text, "html.parser")
    page_title = soup.title.get_text(strip=True) if soup.title else listing_url
    entries: list[Entry] = []
    seen_links: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        link = urljoin(listing_url, anchor["href"])
        match = _DATED_POST_PATH.fullmatch(urlparse(link).path)
        if match is None:
            continue
        title = html_unescape(anchor.get_text(" ", strip=True))
        if not title or link in seen_links:
            continue
        seen_links.add(link)
        year, month, day = (int(part) for part in match.group(1, 2, 3))
        entries.append(
            Entry(
                id=link,
                link=link,
                title=title,
                published=datetime(year, month, day, tzinfo=timezone.utc),
                content_html="",
            )
        )
    if not entries:
        raise RuntimeError(
            f"Failed to parse listing {listing_url}: no dated post links found"
        )
    return ParsedFeed(title=page_title, entries=entries)


def _parse_iso_time_attr(raw: str | None) -> datetime | None:
    value = (raw or "").strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return parsed


def _parse_html_time_listing(listing_url: str) -> ParsedFeed:
    """Build a feed from an HTML blog-index page whose post links carry ``<time datetime=...>``.

    For modern static sites (e.g. Astro blogs such as thinkingmachines.ai/blog/)
    that publish no RSS/Atom XML feed but expose each post card as an anchor
    containing a heading and a ``<time datetime="YYYY-MM-DD">`` element.
    """
    payload = _fetch_feed_bytes(listing_url)
    html_text = payload.decode("utf-8", errors="replace")
    if not _looks_like_html(html_text):
        raise RuntimeError(f"Failed to parse listing {listing_url}: not an HTML page")

    soup = BeautifulSoup(html_text, "html.parser")
    page_title = soup.title.get_text(strip=True) if soup.title else listing_url
    entries: list[Entry] = []
    seen_links: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        time_tag = anchor.find("time", attrs={"datetime": True})
        if time_tag is None:
            continue
        published = _parse_iso_time_attr(time_tag.get("datetime"))
        if published is None:
            continue
        link = urljoin(listing_url, anchor["href"])
        if link in seen_links:
            continue
        heading = anchor.find(["h1", "h2", "h3", "h4", "h5", "h6"])
        if heading is not None:
            raw_title = heading.get_text(" ", strip=True)
        else:
            time_text = time_tag.get_text(" ", strip=True)
            full_text = anchor.get_text(" ", strip=True)
            raw_title = full_text.replace(time_text, "").strip() if time_text else full_text
        title = html_unescape(raw_title).strip()
        if not title:
            continue
        seen_links.add(link)
        entries.append(
            Entry(
                id=link,
                link=link,
                title=title,
                published=published,
                content_html="",
            )
        )
    if not entries:
        raise RuntimeError(
            f"Failed to parse listing {listing_url}: no dated post links found"
        )
    return ParsedFeed(title=page_title, entries=entries)


def parse_feed(
    feed_url: str,
    *,
    site_url: str | None = None,
    parser: str | None = None,
    max_candidates: int = 8,
    deadline: float | None = None,
) -> ParsedFeed:
    """Fetch and parse a feed into a normalized :class:`ParsedFeed`."""
    if parser == "jekyll_listing":
        return _parse_jekyll_listing(feed_url)
    if parser == "html_time_listing":
        return _parse_html_time_listing(feed_url)
    if parser is not None:
        raise RuntimeError(f"Unknown parser {parser!r} for {feed_url}")
    return _parse_feed(
        feed_url,
        site_url=site_url,
        max_candidates=max_candidates,
        deadline=deadline,
    )


def _parse_feed(
    feed_url: str,
    *,
    site_url: str | None = None,
    seen: set[str] | None = None,
    max_candidates: int = 8,
    deadline: float | None = None,
) -> ParsedFeed:
    if seen is None:
        seen = set()
    if feed_url in seen:
        raise RuntimeError(f"Failed to parse feed {feed_url}: duplicate candidate")
    seen.add(feed_url)
    if len(seen) > max(1, max_candidates):
        raise _FeedBudgetExceeded(
            f"Failed to parse feed {feed_url}: exceeded {max_candidates} candidate URLs"
        )
    if deadline is not None and time.monotonic() > deadline:
        raise _FeedBudgetExceeded(
            f"Failed to parse feed {feed_url}: per-feed time budget exhausted"
        )

    try:
        payload, resolved_url = _fetch_payload_with_www_fallback(feed_url, seen)
    except Exception as exc:
        raise RuntimeError(f"Failed to parse feed {feed_url}: {exc}") from exc

    # Parse pre-fetched bytes instead of letting feedparser fetch the URL:
    # every request then runs under our own 20s timeout.
    feed = _parse_payload(payload)
    if feed.bozo:
        sanitized_feed = _parse_payload(_sanitize_feed_payload(payload))
        if getattr(sanitized_feed, "entries", None) and (
            not sanitized_feed.bozo or not getattr(feed, "entries", None)
        ):
            feed = sanitized_feed

    entries = _entries_from_feedparser(feed)
    html_text = "" if entries else payload.decode("utf-8", errors="replace")
    # feedparser parses HTML pages leniently into empty, non-bozo feeds; we
    # lost its content-type check by parsing pre-fetched bytes, so detect
    # HTML pages ourselves to let link discovery kick in.
    if entries or (not feed.bozo and not _looks_like_html(html_text)):
        if feed.bozo and entries:
            logger.warning(
                f"Feed {feed_url} reported parsing issues ({feed.bozo_exception}); continuing."
            )
        feed_title = (
        _finish_markup(feed.feed.get("title") or "", feed.feed.get("title_detail") or {})
        or feed.feed.get("link")
        or feed_url
    )
        return ParsedFeed(title=feed_title, entries=entries)

    candidates: list[str] = []
    if _looks_like_html(html_text):
        candidates.extend(_extract_feed_links(html_text, resolved_url))
    if site_url:
        try:
            site_payload = _fetch_feed_bytes(site_url)
            site_text = site_payload.decode("utf-8", errors="replace")
            if _looks_like_html(site_text):
                candidates.extend(_extract_feed_links(site_text, site_url))
        except Exception:
            pass
    candidates.extend(_candidate_feed_urls(resolved_url, site_url))

    for candidate in candidates:
        if candidate in seen:
            continue
        try:
            return _parse_feed(
                candidate,
                site_url=site_url,
                seen=seen,
                max_candidates=max_candidates,
                deadline=deadline,
            )
        except _FeedBudgetExceeded:
            raise
        except Exception:
            continue
    raise RuntimeError(
        f"Failed to parse feed {feed_url}: no entries found "
        f"({feed.bozo_exception if feed.bozo else 'empty feed'})"
    )


def fetch_recent_posts(
    feed_url: str,
    window_hours: int = 24,
    limit: Optional[int] = None,
    site_url: str | None = None,
    *,
    parser: Optional[str] = None,
    cutoff: Optional[datetime] = None,
    max_candidates: int = 8,
    fetch_budget_seconds: float = 120.0,
    needs_content: Callable[[FeedPost], bool] | None = None,
) -> List[FeedPost]:
    """Return the posts of a feed published after ``cutoff``, as FeedPosts.

    Posts whose feed text is very short are completed from their article
    pages. ``needs_content`` exempts posts from that: the caller returns
    False for those it will not use (already delivered ones), and their
    pages are not fetched.
    """
    logger.debug(f"Loading feed from {feed_url}")
    deadline = time.monotonic() + fetch_budget_seconds
    parsed = parse_feed(
        feed_url,
        site_url=site_url,
        parser=parser,
        max_candidates=max_candidates,
        deadline=deadline,
    )

    if cutoff is None:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    fetched_at = datetime.now(timezone.utc)
    posts: List[FeedPost] = []
    for index, entry in enumerate(parsed.entries):
        published = entry.published
        timestamp_known = published is not None
        if published is None:
            if index < _UNDATED_HEAD_LIMIT:
                published = fetched_at
                logger.info(
                    "Including untimestamped entry at position {} from {}",
                    index,
                    feed_url,
                )
            else:
                logger.debug("Skipping entry without timestamp from {}", feed_url)
                continue
        if published < cutoff:
            continue

        link = entry.link or parsed.title
        if not link:
            continue
        if not urlparse(link).scheme:
            # Relative entry links are resolved against the feed URL because
            # we parse pre-fetched bytes (feedparser would have done this had
            # it fetched the URL itself); absolute links pass through as-is.
            link = urljoin(feed_url, link)

        raw_html = _entry_html(entry)
        soup = BeautifulSoup(raw_html or "", "html.parser")
        text = _trim_boilerplate_lines(_normalize_text_blocks(soup.get_text("\n")))
        title = (entry.title or text or "New post").strip()
        if len(title) > _TITLE_MAX_LEN:
            title = title[:_TITLE_MAX_LEN].rstrip() + "…"

        posts.append(
            FeedPost(
                id=entry.id or link,
                url=link,
                title=title,
                published=published,
                content_html=raw_html
                or (f"<p>{html_escape(text)}</p>" if text else f"<p>{html_escape(title)}</p>"),
                content_text=text or title,
                source=parsed.title,
                feed_url=feed_url,
                timestamp_known=timestamp_known,
            )
        )

    # Sort before limiting so a per-feed cap keeps the newest posts; feeds
    # list newest-first, and capping that order would keep the oldest.
    posts.sort(key=lambda p: p.published)
    dated = [p for p in posts if p.timestamp_known]
    undated = [p for p in posts if not p.timestamp_known]
    if limit is not None and limit > 0:
        dated = dated[-limit:]
        undated = undated[: max(0, limit - len(dated))]
    posts = dated + undated

    # Enrich short-content posts from their article pages only AFTER the
    # per-feed limit picked the keepers, so the fetch budget is spent on
    # posts that actually ship in the digest.
    article_fetches = 0
    for post in posts:
        if (
            len(post.content_text) < _MIN_CONTENT_CHARS
            and post.url.startswith("http")
            and article_fetches < _MAX_ARTICLE_FETCHES_PER_FEED
            and (needs_content is None or needs_content(post))
        ):
            article_fetches += 1
            article = _fetch_article_content(
                post.url, current_text=post.content_text, feed_url=feed_url
            )
            if article is not None:
                post.content_html, post.content_text = article

    return posts
