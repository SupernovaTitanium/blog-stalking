from __future__ import annotations

import socket
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html import unescape
from unittest.mock import patch

import feedparser
from feedparser import FeedParserDict

import feeds
from feeds import (
    _entry_content,
    _extract_entry_datetime,
    _fetch_feed_bytes,
    _parse_feed,
    _race_connect,
    _sanitize_feed_payload,
    _trim_boilerplate_lines,
    fetch_recent_posts,
)


class JekyllListingTest(unittest.TestCase):
    # Trimmed from the real https://www.minregret.com/blog/ listing page;
    # the site publishes no feed, so posts are rebuilt from these anchors.
    LISTING_HTML = (
        "<html><head><title>Blog - Minimizing Regret</title></head><body>"
        '<ul class="post-list">'
        '<li><a href="/2026/09/15/two-decades-of-online-convex-optimization.html">'
        "Two decades of online convex optimization: a personal recollection</a></li>"
        '<li><a href="/2026/06/27/orthogonality.html">'
        "The Statistical Orthogonality Thesis</a></li>"
        '<li><a href="/2025/05/07/agentic-alignment.html">'
        "AI Alignment via Incentives and Correction</a></li>"
        '<li><a href="/2024/06/04/spectral_transformers.html">'
        "Spectral Transformers</a></li>"
        '<li><a href="/2020/10/06/blackwell-approachability-meets-online-convex-optimization.html">'
        "Blackwell approachability meets Online Conve Optimization</a></li>"
        "</ul>"
        '<footer><a href="/2026/06/27/orthogonality.html">duplicate sidebar link</a></footer>'
        "</body></html>"
    ).encode("utf-8")
    ARTICLE_HTML = (
        "<html><body><main><p>" + "Full article body text. " * 30 + "</p></main></body></html>"
    ).encode("utf-8")

    def _fetch(self, cutoff: datetime, **kwargs):
        with patch(
            "feeds._fetch_feed_bytes",
            side_effect=lambda url, *a, **kw: self.LISTING_HTML
            if url == "https://www.minregret.com/blog/"
            else self.ARTICLE_HTML,
        ):
            return fetch_recent_posts(
                "https://www.minregret.com/blog/",
                parser="jekyll_listing",
                cutoff=cutoff,
                **kwargs,
            )

    def test_listing_links_become_dated_posts(self) -> None:
        posts = self._fetch(datetime(2020, 1, 1, tzinfo=timezone.utc))

        self.assertEqual(len(posts), 5)  # duplicate anchor collapsed
        self.assertEqual(
            posts[-1].url,
            "https://www.minregret.com/2026/09/15/two-decades-of-online-convex-optimization.html",
        )
        self.assertEqual(
            posts[-1].title,
            "Two decades of online convex optimization: a personal recollection",
        )
        self.assertEqual(
            posts[-1].published, datetime(2026, 9, 15, tzinfo=timezone.utc)
        )
        self.assertTrue(all(p.timestamp_known for p in posts))
        # Titles alone are under the short-content bar, so article pages are
        # fetched to fill in the body.
        self.assertIn("Full article body text.", posts[-1].content_text)

    def test_window_excludes_older_posts(self) -> None:
        posts = self._fetch(datetime(2026, 5, 1, tzinfo=timezone.utc))
        self.assertEqual([p.url.rsplit("/", 1)[-1] for p in posts], ["orthogonality.html", "two-decades-of-online-convex-optimization.html"])

    def test_non_html_payload_raises(self) -> None:
        with patch(
            "feeds._fetch_feed_bytes",
            return_value=b'<rss version="2.0"><channel><title>T</title></channel></rss>',
        ):
            with self.assertRaisesRegex(RuntimeError, "not an HTML page"):
                fetch_recent_posts(
                    "https://www.minregret.com/blog/",
                    parser="jekyll_listing",
                )

    def test_listing_without_dated_links_raises(self) -> None:
        with patch(
            "feeds._fetch_feed_bytes",
            return_value=b"<html><body><a href='/about'>About</a></body></html>",
        ):
            with self.assertRaisesRegex(RuntimeError, "no dated post links"):
                fetch_recent_posts(
                    "https://www.minregret.com/blog/",
                    parser="jekyll_listing",
                )

    def test_unknown_parser_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Unknown parser"):
            fetch_recent_posts(
                "https://www.minregret.com/blog/",
                parser="scrapydoo",
            )


class FetchRecentPostsTitleTest(unittest.TestCase):
    def _feed_with_title(self, title: str) -> bytes:
        escaped = title.replace("&", "&amp;")
        return (
            '<rss version="2.0"><channel><title>T</title><link>https://example.com/</link>'
            f"<item><title>{escaped}</title>"
            "<link>https://example.com/post</link>"
            "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
            "<description>body text</description></item>"
            "</channel></rss>"
        ).encode("utf-8")

    def test_oversized_titles_are_truncated(self) -> None:
        # Mastodon-style feeds put the whole post text into the title.
        huge_title = "字" * 300

        with patch(
            "feeds._fetch_feed_bytes",
            return_value=self._feed_with_title(huge_title),
        ):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertEqual(len(posts), 1)
        self.assertLessEqual(len(posts[0].title), 141)
        self.assertTrue(posts[0].title.endswith("…"))
        # The full text is still available as content.
        self.assertIn("body text", posts[0].content_text)

    def test_normal_titles_are_untouched(self) -> None:
        with patch(
            "feeds._fetch_feed_bytes",
            return_value=self._feed_with_title("A perfectly normal title"),
        ):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertEqual(posts[0].title, "A perfectly normal title")


class ArticleContentFallbackTest(unittest.TestCase):
    FEED_XML = (
        '<rss version="2.0"><channel><title>T</title>'
        "<item><title>Excerpt post</title>"
        "<link>https://example.com/post</link>"
        "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
        "<description>Climate</description></item>"
        "</channel></rss>"
    ).encode("utf-8")
    ARTICLE_HTML = (
        "<html><body><nav>menu</nav>"
        "<main><p>" + "Full article body text. " * 30 + "</p></main>"
        "</body></html>"
    ).encode("utf-8")

    def test_short_feed_text_is_enriched_from_article_page(self) -> None:
        calls: list[str] = []

        def fake_fetch(url, *args, **kwargs):
            calls.append(url)
            return self.FEED_XML if len(calls) == 1 else self.ARTICLE_HTML

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertEqual(len(posts), 1)
        self.assertIn("Full article body text.", posts[0].content_text)
        self.assertGreater(len(posts[0].content_text), 200)
        self.assertEqual(calls[1], "https://example.com/post")

    def test_article_fetch_failure_keeps_feed_text(self) -> None:
        calls: list[str] = []

        def fake_fetch(url, *args, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                return self.FEED_XML
            raise RuntimeError("page down")

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertEqual(posts[0].content_text, "Climate")

    def test_long_feed_text_never_triggers_article_fetch(self) -> None:
        feed_xml = (
            '<rss version="2.0"><channel><title>T</title>'
            "<item><title>Full post</title>"
            "<link>https://example.com/post</link>"
            "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
            "<description>" + "Rich syndicated content. " * 30 + "</description>"
            "</item></channel></rss>"
        ).encode("utf-8")

        def fail_second_fetch(url, *args, **kwargs):
            if fail_second_fetch.calls:
                raise AssertionError("article fetch should not happen")
            fail_second_fetch.calls.append(url)
            return feed_xml

        fail_second_fetch.calls = []
        with patch("feeds._fetch_feed_bytes", side_effect=fail_second_fetch):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertIn("Rich syndicated content.", posts[0].content_text)

    def test_link_post_page_without_extra_content_keeps_feed_text(self) -> None:
        # Schneier-style: the feed one-liner is clean, and the article page
        # only adds the title plus boilerplate — the page must NOT replace it.
        feed_xml = (
            '<rss version="2.0"><channel><title>T</title>'
            "<item><title>Researching Employment Scams</title>"
            "<link>https://example.com/post</link>"
            "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
            "<description>&lt;p&gt;Researchers built a fake company to study "
            "fake employee scams. Read the &lt;a href='https://x.example/'&gt;"
            "full analysis&lt;/a&gt; covering recruitment funnels and payouts "
            "across three months of operation.&lt;/p&gt;</description>"
            "</item></channel></rss>"
        ).encode("utf-8")
        page_html = (
            "<html><body><main>"
            "<article><h1>Researching Employment Scams</h1>"
            "<p>Researchers built a fake company to study fake employee scams.</p>"
            "</article>"
            '<div class="comments">Leave a comment Cancel reply</div>'
            "<div>Powered by WordPress</div>"
            "</main></body></html>"
        ).encode("utf-8")

        calls: list[str] = []

        def fake_fetch(url, *args, **kwargs):
            calls.append(url)
            return feed_xml if len(calls) == 1 else page_html

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertEqual(len(calls), 2)
        self.assertIn("fake employee scams", posts[0].content_text)
        self.assertNotIn("Leave a comment", posts[0].content_text)
        self.assertNotIn("Powered by WordPress", posts[0].content_text)

    def test_page_with_real_content_replaces_excerpt(self) -> None:
        feed_xml = (
            '<rss version="2.0"><channel><title>T</title>'
            "<item><title>Deep dive</title>"
            "<link>https://example.com/post</link>"
            "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
            "<description>Climate</description></item>"
            "</channel></rss>"
        ).encode("utf-8")
        body = "<p>" + "Substantial article content. " * 40 + "</p>"
        page_html = (
            "<html><body><main>"
            f"<article><h1>Deep dive</h1>{body}</article>"
            '<div class="sidebar">Related posts</div>'
            '<nav>Pagination</nav>'
            "</main></body></html>"
        ).encode("utf-8")

        calls: list[str] = []

        def fake_fetch(url, *args, **kwargs):
            calls.append(url)
            return feed_xml if len(calls) == 1 else page_html

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertIn("Substantial article content.", posts[0].content_text)
        self.assertNotIn("Related posts", posts[0].content_text)
        self.assertNotIn("Pagination", posts[0].content_text)

    def test_inline_tag_line_breaks_are_rejoined(self) -> None:
        feed_xml = (
            '<rss version="2.0"><channel><title>T</title>'
            "<item><title>Routers</title>"
            "<link>https://example.com/post</link>"
            "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
            "<description>&lt;p&gt;Comcast has &lt;em&gt;added&lt;/em&gt; "
            "motion detection.&lt;/p&gt;&lt;p&gt;Second paragraph "
            "here.&lt;/p&gt;</description>"
            "</item></channel></rss>"
        ).encode("utf-8")

        with patch("feeds._fetch_feed_bytes", return_value=feed_xml):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertIn("Comcast has added motion detection.", posts[0].content_text)
        self.assertIn("Second paragraph here.", posts[0].content_text)


class BoilerplateTrimTest(unittest.TestCase):
    def test_trailing_wordpress_footer_is_removed(self) -> None:
        text = (
            "Real article content sentence.\n\n"
            "Tags: security, scam\n"
            "Posted on August 31, 2026 at 7:03 AM\n"
            "Blog moderation policy.\n"
        )
        trimmed = _trim_boilerplate_lines(text)
        self.assertIn("Real article content sentence.", trimmed)
        self.assertNotIn("Tags:", trimmed)
        self.assertNotIn("Posted on", trimmed)
        self.assertNotIn("moderation", trimmed)

    def test_related_posts_heading_truncates_rest(self) -> None:
        text = "Intro paragraph.\n\nRelated posts\nSome other article\nAnother article"
        trimmed = _trim_boilerplate_lines(text)
        self.assertIn("Intro paragraph.", trimmed)
        self.assertNotIn("Some other article", trimmed)

    def test_sentences_containing_posted_on_survive(self) -> None:
        text = (
            "At one point Intel 471 finds Express posted on Breachforums "
            "for months in 2025 using fake stores."
        )
        trimmed = _trim_boilerplate_lines(text)
        self.assertIn("posted on Breachforums", trimmed)

    def test_leading_nav_words_removed(self) -> None:
        text = "Home\nBlog\n\nFirst real paragraph here."
        trimmed = _trim_boilerplate_lines(text)
        self.assertTrue(trimmed.startswith("First real paragraph"))


class ArticleHostSwapTest(unittest.TestCase):
    FEED_XML = (
        '<rss version="2.0"><channel><title>V</title>'
        "<item><title>Obfuscation III</title>"
        "<link>https://dead.example/general/2026/08/21/post.html</link>"
        "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
        "<description></description></item>"
        "</channel></rss>"
    ).encode("utf-8")
    PAGE_HTML = (
        "<html><body><p>" + "Recovered article body. " * 40 + "</p></body></html>"
    ).encode("utf-8")

    def test_dead_entry_domain_retried_on_feed_host(self) -> None:
        calls: list[str] = []

        def fake_fetch(url, *args, **kwargs):
            calls.append(url)
            if "dead.example" in url:
                raise RuntimeError("DNS fail")
            if len(calls) == 1:
                return self.FEED_XML
            return self.PAGE_HTML

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            posts = fetch_recent_posts(
                "https://live.example/feed.xml",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertIn("Recovered article body.", posts[0].content_text)
        self.assertTrue(any("live.example/general/2026/08/21/post.html" in c for c in calls))


class WholePageExtractionTest(unittest.TestCase):
    def test_containerless_page_falls_back_to_whole_soup(self) -> None:
        feed_xml = (
            '<rss version="2.0"><channel><title>T</title>'
            "<item><title>Containerless</title>"
            "<link>https://example.com/post</link>"
            "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
            "<description>Excerpt</description></item>"
            "</channel></rss>"
        ).encode("utf-8")
        page_html = (
            "<html><div><p>" + "Bare page body content. " * 60 + "</p></div></html>"
        ).encode("utf-8")
        calls: list[str] = []

        def fake_fetch(url, *args, **kwargs):
            calls.append(url)
            return feed_xml if len(calls) == 1 else page_html

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
            )

        self.assertIn("Bare page body content.", posts[0].content_text)


class PerFeedLimitTest(unittest.TestCase):
    def test_limit_keeps_newest_posts_not_oldest(self) -> None:
        # Feeds list newest-first; capping before sorting would keep the
        # oldest entries instead of the newest.
        items = "".join(
            f"<item><title>post {day}</title>"
            f"<link>https://example.com/{day}</link>"
            f"<pubDate>Wed, 0{day} Sep 2026 06:00:00 +0000</pubDate>"
            "<description>enough body text to avoid article fetches</description></item>"
            for day in (1, 2, 3, 4)
        )
        feed_xml = (
            '<rss version="2.0"><channel><title>T</title>'
            f"{items}</channel></rss>"
        ).encode("utf-8")

        with patch("feeds._fetch_feed_bytes", return_value=feed_xml):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                window_hours=24,
                limit=2,
                cutoff=datetime(2026, 9, 1, tzinfo=timezone.utc),
            )

        self.assertEqual([p.title for p in posts], ["post 3", "post 4"])


class ExtractEntryHtmlTest(unittest.TestCase):
    def test_prefers_content_payload(self) -> None:
        entry = {
            "content": [
                {"value": "<p>primary</p>"},
                {"value": "<p>secondary</p>"},
            ],
            "summary": "<p>ignored</p>",
        }
        self.assertEqual(
            [value for value, _ in _entry_content(entry)],
            ["<p>primary</p>", "<p>secondary</p>", "<p>ignored</p>"],
        )

    def test_falls_back_to_summary_detail(self) -> None:
        entry = {
            "summary_detail": {
                "value": "<div>summary detail</div>",
            }
        }
        self.assertEqual(
            _entry_content(entry)[0][0],
            "<div>summary detail</div>",
        )

    def test_uses_plain_summary_when_html_missing(self) -> None:
        entry = {"summary": "Plain text fallback"}
        self.assertEqual(_entry_content(entry)[0][0], "Plain text fallback")

    def test_offers_nothing_when_no_content(self) -> None:
        self.assertEqual(_entry_content({}), [])


class DeferredMarkupTest(unittest.TestCase):
    """Feeds are parsed with feedparser's sanitizer off; the entries that are
    kept must still come out exactly as feedparser would have delivered them,
    and the archive behind them must not be sanitized at all."""

    @staticmethod
    def _entry(slug: str, updated: str, title: str) -> str:
        return (
            f"<entry>{title}"
            f'<link href="https://example.com/blog/{slug}"/><id>{slug}</id>'
            f"<updated>{updated}</updated>"
            '<content type="html">&lt;p onclick="evil()"&gt;Body of '
            f'{slug} &lt;a href="rel/{slug}"&gt;link&lt;/a&gt;&lt;/p&gt;'
            "&lt;script&gt;alert(1)&lt;/script&gt;"
            '&lt;img src="/img.png"&gt;</content></entry>'
        )

    def setUp(self) -> None:
        self.feed_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            'xml:base="https://example.com/blog/"><title>T</title>'
            + self._entry(
                "new",
                "2026-09-02T06:00:00Z",
                '<title type="html">New &lt;em&gt;post&lt;/em&gt;'
                "&lt;script&gt;x()&lt;/script&gt;</title>",
            )
            + "".join(
                self._entry(f"old{i}", f"2026-08-0{i}T06:00:00Z", f"<title>Old {i}</title>")
                for i in range(1, 4)
            )
            + "</feed>"
        ).encode("utf-8")

    def _posts(self):
        with patch("feeds._fetch_feed_bytes", return_value=self.feed_xml):
            return fetch_recent_posts(
                "https://example.com/feed",
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
                needs_content=lambda post: False,
            )

    def test_kept_entry_matches_feedparser_output(self) -> None:
        reference = feedparser.parse(self.feed_xml).entries[0]

        (post,) = self._posts()

        self.assertEqual(post.content_html, reference.content[0].value)
        self.assertEqual(post.title, unescape(reference.title))
        self.assertNotIn("script", post.content_html)
        self.assertNotIn("onclick", post.content_html)
        self.assertIn('href="https://example.com/blog/rel/new"', post.content_html)
        self.assertIn('src="https://example.com/img.png"', post.content_html)
        self.assertNotIn("alert(1)", post.content_text)

    def test_entries_outside_the_window_are_not_sanitized(self) -> None:
        with patch("feeds._sanitize_html", wraps=feeds._sanitize_html) as sanitize, patch(
            "feedparser.mixin._sanitize_html", wraps=feeds._sanitize_html
        ) as sanitize_while_parsing:
            self._posts()

        # The kept entry's HTML title and its body; none of the three old bodies.
        sanitized = [call.args[0] for call in sanitize.call_args_list]
        self.assertEqual(len(sanitized), 2)
        self.assertIn("Body of new", sanitized[1])
        self.assertNotIn("Body of old", "".join(sanitized))
        self.assertEqual(sanitize_while_parsing.call_count, 0)

    def _first_post_of(self, feed_body: str):
        self.feed_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            f'xml:base="https://example.com/">{feed_body}</feed>'
        ).encode("utf-8")
        return self._posts()[0], feedparser.parse(self.feed_xml)

    def test_payload_that_sanitizes_to_nothing_gives_way_to_the_next_one(self) -> None:
        post, _ = self._first_post_of(
            "<title>T</title><entry><title>Post</title>"
            '<link href="https://example.com/post"/><id>post</id>'
            "<updated>2026-09-02T06:00:00Z</updated>"
            '<summary type="html">&lt;p&gt;Useful summary&lt;/p&gt;</summary>'
            '<content type="html">&lt;script&gt;ignored&lt;/script&gt;</content></entry>'
        )

        self.assertEqual(post.content_html, "<p>Useful summary</p>")

    def test_markup_is_sanitized_even_when_its_detail_describes_another_element(self) -> None:
        # feedparser keeps the first <subtitle> as the value and the nested,
        # plain-text one as subtitle_detail.
        post, reference = self._first_post_of(
            "<title>T</title><entry><title>Post</title>"
            '<link href="https://example.com/post"/><id>post</id>'
            "<updated>2026-09-02T06:00:00Z</updated>"
            '<subtitle type="html">&lt;a href="/article" onclick="evil()"&gt;'
            "Read&lt;/a&gt;</subtitle>"
            '<unknown><subtitle type="text">Other</subtitle></unknown></entry>'
        )

        self.assertEqual(reference.entries[0].subtitle_detail.type, "text/plain")
        self.assertEqual(post.content_html, reference.entries[0].subtitle)
        self.assertEqual(post.content_html, '<a href="https://example.com/article">Read</a>')

    def test_feed_title_is_sanitized_too(self) -> None:
        post, reference = self._first_post_of(
            '<title type="html">Feed &lt;b&gt;name&lt;/b&gt;'
            "&lt;script&gt;evil()&lt;/script&gt;</title>"
            "<entry><title>Post</title>"
            '<link href="https://example.com/post"/><id>post</id>'
            "<updated>2026-09-02T06:00:00Z</updated>"
            "<summary>text</summary></entry>"
        )

        self.assertEqual(post.source, reference.feed.title)
        self.assertNotIn("evil", post.source)


class OpenerTest(unittest.TestCase):
    def test_proxy_settings_loaded_after_import_are_used(self) -> None:
        # main.py imports this module first and loads .env afterwards.
        feeds._opener.cache_clear()
        self.addCleanup(feeds._opener.cache_clear)

        with patch.dict("os.environ", {"HTTPS_PROXY": "http://proxy.example:3128"}):
            handlers = feeds._opener().handlers

        proxies = [h.proxies for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual([p.get("https") for p in proxies], ["http://proxy.example:3128"])


class NeedsContentTest(unittest.TestCase):
    FEED_XML = (
        '<rss version="2.0"><channel><title>T</title><link>https://example.com/</link>'
        "<item><title>Short</title><link>https://example.com/post</link>"
        "<pubDate>Wed, 02 Sep 2026 06:00:00 +0000</pubDate>"
        "<description>body text</description></item>"
        "</channel></rss>"
    ).encode("utf-8")
    ARTICLE_HTML = (
        "<html><body><main><p>" + "Full article body text. " * 30 + "</p></main></body></html>"
    ).encode("utf-8")

    def _fetch(self, **kwargs):
        urls: list[str] = []

        def fake_fetch(url, *args, **kw):
            urls.append(url)
            return self.FEED_XML if url.endswith("/feed") else self.ARTICLE_HTML

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            posts = fetch_recent_posts(
                "https://example.com/feed",
                cutoff=datetime(2026, 9, 2, tzinfo=timezone.utc),
                **kwargs,
            )
        return posts, urls

    def test_short_post_is_completed_from_its_page(self) -> None:
        posts, urls = self._fetch()

        self.assertEqual(urls, ["https://example.com/feed", "https://example.com/post"])
        self.assertIn("Full article body text.", posts[0].content_text)

    def test_post_the_caller_does_not_need_costs_no_request(self) -> None:
        posts, urls = self._fetch(needs_content=lambda post: False)

        self.assertEqual(urls, ["https://example.com/feed"])
        self.assertEqual(posts[0].content_text, "body text")


class ConnectRaceTest(unittest.TestCase):
    # 192.0.2.0/24 is reserved for documentation (RFC 5737): nothing answers.
    DEAD = (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.1", 443))

    def test_dead_first_address_does_not_cost_its_timeout(self) -> None:
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        alive = (socket.AF_INET, socket.SOCK_STREAM, 0, "", listener.getsockname())

        started = time.monotonic()
        sock = _race_connect([self.DEAD, alive], timeout=10, stagger=0.05)
        self.addCleanup(sock.close)

        self.assertEqual(sock.getpeername(), listener.getsockname())
        self.assertLess(time.monotonic() - started, 3)

    def test_host_that_never_answers_fails_within_the_budget(self) -> None:
        started = time.monotonic()
        with self.assertRaises(feeds._ConnectTimeout):
            _race_connect([self.DEAD], timeout=0.3, stagger=0.05)

        self.assertLess(time.monotonic() - started, 3)


class FetchRetryTest(unittest.TestCase):
    URL = "https://example.com/feed"

    def _requests_made(self, *outcomes) -> int:
        """Requests made when one after another ends as ``outcomes``, then keeps failing."""
        answers = iter(outcomes)

        def once(url, max_bytes=None):
            outcome = next(answers, outcomes[-1])
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch("feeds._fetch_feed_bytes_once", side_effect=once) as mock, patch(
            "feeds.time.sleep"
        ):
            try:
                _fetch_feed_bytes(self.URL)
            except Exception as exc:  # noqa: BLE001 - the outcome under test
                self.assertIs(exc, outcomes[-1])
        return mock.call_count

    def _status(self, code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(self.URL, code, "status", None, None)

    def test_host_that_accepts_no_connection_is_asked_once(self) -> None:
        unreachable = urllib.error.URLError(feeds._ConnectTimeout("timed out"))
        self.assertEqual(self._requests_made(unreachable), 1)

    def test_stalled_response_is_asked_for_once_more(self) -> None:
        self.assertEqual(self._requests_made(TimeoutError("The read operation timed out")), 2)
        self.assertEqual(self._requests_made(TimeoutError("timed out"), b"ok"), 2)

    def test_server_saying_not_now_is_asked_again(self) -> None:
        # wordpress.com: 503 for part of a burst of feed requests, 200 a second later.
        self.assertEqual(self._requests_made(self._status(503), b"ok"), 2)
        self.assertEqual(self._requests_made(self._status(429), self._status(503), b"ok"), 3)
        self.assertEqual(self._requests_made(self._status(503)), 3)

    def test_status_that_is_the_answer_is_not_asked_again(self) -> None:
        for code in (403, 404, 410):
            with self.subTest(code=code):
                self.assertEqual(self._requests_made(self._status(code)), 1)

    def test_connection_error_is_retried(self) -> None:
        self.assertEqual(self._requests_made(ConnectionResetError("reset"), b"ok"), 2)
        self.assertEqual(self._requests_made(ConnectionResetError("reset")), 3)

    def test_failed_www_guess_reports_what_the_real_url_answered(self) -> None:
        def fake_fetch(url, *args, **kwargs):
            if "//www." in url:
                raise OSError("certificate is not valid for 'www.example.com'")
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", None, None)

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            with self.assertRaisesRegex(RuntimeError, "HTTP Error 503"):
                _parse_feed("https://example.com/feed")



class ExtractEntryDatetimeTest(unittest.TestCase):
    def test_prefers_published_timestamp(self) -> None:
        published = time.gmtime(1_700_000_000)
        updated = time.gmtime(1_600_000_000)
        entry = {
            "published_parsed": published,
            "updated_parsed": updated,
        }
        expected = datetime.fromtimestamp(1_700_000_000, tz=timezone.utc)
        self.assertEqual(_extract_entry_datetime(entry), expected)

    def test_uses_updated_when_published_missing(self) -> None:
        updated = time.gmtime(1_600_000_000)
        entry = {"updated_parsed": updated}
        expected = datetime.fromtimestamp(1_600_000_000, tz=timezone.utc)
        self.assertEqual(_extract_entry_datetime(entry), expected)

    def test_returns_none_when_no_timestamp_fields(self) -> None:
        self.assertIsNone(_extract_entry_datetime({}))

    def test_handles_pre_epoch_timestamp_without_crashing(self) -> None:
        # datetime.fromtimestamp rejects negative values on Windows with
        # OSError [Errno 22]; such entries must be skipped (None) or produce
        # their pre-1970 datetime (Linux) — but never crash the feed.
        pre_epoch = time.struct_time((1969, 12, 30, 0, 0, 0, 1, 363, 0))
        entry = {"published_parsed": pre_epoch}
        parsed = _extract_entry_datetime(entry)
        if parsed is not None:
            self.assertLess(parsed.year, 1970)


class SanitizeFeedPayloadTest(unittest.TestCase):
    def test_preserves_escaped_html_inside_xml_text(self) -> None:
        payload = (
            b"<rss><channel><item>"
            b"<description>&lt;p&gt;escaped&lt;/p&gt;</description>"
            b"</item></channel></rss>"
        )

        self.assertEqual(_sanitize_feed_payload(payload), payload)

    def test_escapes_bare_ampersands(self) -> None:
        payload = b"<rss><channel><title>A & B</title></channel></rss>"

        self.assertIn(b"A &amp; B", _sanitize_feed_payload(payload))


class ParseFeedRecoveryTest(unittest.TestCase):
    def test_recovers_from_html_and_discovers_rss(self) -> None:
        html_payload = (
            b"<html><head>"
            b'<link rel="alternate" type="application/rss+xml" href="/rss.xml"/>'
            b"</head><body>fallback</body></html>"
        )
        rss_payload = (
            b'<rss version="2.0"><channel><title>Example</title>'
            b"<item><title>ok</title></item>"
            b"</channel></rss>"
        )

        def fake_fetch(url, *args, **kwargs):
            if url == "https://example.com/rss.xml":
                return rss_payload
            return html_payload

        with patch("feeds._fetch_feed_bytes", side_effect=fake_fetch):
            parsed = _parse_feed(
                "https://example.com/feed",
                site_url="https://example.com",
            )

        self.assertEqual(len(parsed.entries), 1)
        self.assertEqual(parsed.entries[0].title, "ok")
        self.assertEqual(parsed.title, "Example")

    def test_sanitized_reparse_recovers_bozo_feed_without_entries(self) -> None:
        calls: list[bytes] = []

        def fake_parse(input_data, **kwargs):
            calls.append(input_data)
            if len(calls) == 1:
                return FeedParserDict(
                    bozo=True,
                    bozo_exception=Exception("bad xml"),
                    entries=[],
                    feed={},
                )
            return FeedParserDict(
                bozo=False,
                entries=[
                    FeedParserDict(title="clean", link="https://example.com/p")
                ],
                feed={"title": "Example"},
            )

        with patch("feeds.feedparser.parse", side_effect=fake_parse):
            with patch("feeds._fetch_feed_bytes", return_value=b"<rss>dirty</rss>"):
                parsed = _parse_feed("https://example.com/feed")

        self.assertEqual(parsed.title, "Example")
        self.assertEqual(len(parsed.entries), 1)
        self.assertEqual(parsed.entries[0].title, "clean")

    def test_title_falls_back_to_feed_link_then_url(self) -> None:
        payload = (
            '<rss version="2.0"><channel><link>https://example.com/</link>'
            "<item><title>ok</title></item>"
            "</channel></rss>"
        ).encode("utf-8")

        with patch("feeds._fetch_feed_bytes", return_value=payload):
            parsed = _parse_feed("https://example.com/feed")

        self.assertEqual(parsed.title, "https://example.com/")


class ParseFeedBudgetTest(unittest.TestCase):
    def test_stops_after_max_candidate_urls(self) -> None:
        # HTML page with no alternate links forces the suffix-candidate path;
        # the candidate list is far longer than the budget.
        html_payload = b"<html><head></head><body>no links here</body></html>"

        with patch("feeds._fetch_feed_bytes", return_value=html_payload):
            with self.assertRaises(RuntimeError) as ctx:
                _parse_feed("https://example.com/feed", max_candidates=4)

        self.assertIn("exceeded 4 candidate URLs", str(ctx.exception))

    def test_stops_when_deadline_is_exhausted(self) -> None:
        html_payload = b"<html><head></head><body>no links here</body></html>"

        with patch("feeds._fetch_feed_bytes", return_value=html_payload):
            with self.assertRaises(RuntimeError) as ctx:
                _parse_feed(
                    "https://example.com/feed",
                    deadline=time.monotonic() - 1,
                )

        self.assertIn("time budget exhausted", str(ctx.exception))

    def test_returns_empty_valid_feed_without_recovery(self) -> None:
        empty_payload = b'<rss version="2.0"><channel><title>Empty</title></channel></rss>'
        fetch_calls: list[str] = []

        def allow_single_fetch(url):
            fetch_calls.append(url)
            if len(fetch_calls) > 1:
                raise AssertionError("recovery should not fetch anything")
            return empty_payload

        with patch("feeds._fetch_feed_bytes", side_effect=allow_single_fetch):
            parsed = _parse_feed("https://example.com/feed")

        self.assertEqual(parsed.title, "Empty")
        self.assertEqual(len(parsed.entries), 0)


class HtmlTimeListingTest(unittest.TestCase):
    LISTING_HTML = (
        "<html><head><title>Connectionism</title></head><body>"
        '<a class="post-item-link" href="/blog/end-to-end-4-bit-training/">'
        '<div><h2 class="post-title">End-to-End 4-Bit Training</h2>'
        '<div class="author">Jack Cook</div></div>'
        '<time datetime="2026-11-13">Nov 13, 2026</time></a>'
        '<a class="post-item-link" href="/blog/a-safe-path-to-open-weights/">'
        '<div><h2 class="post-title">A Safe Path to Open Weights</h2></div>'
        '<time datetime="2026-07-31T12:00:00Z">Jul 31, 2026</time></a>'
        '<a href="/blog/a-safe-path-to-open-weights/">'
        '<time datetime="2026-07-31">Duplicate</time></a>'
        '<a href="/about">About</a>'
        "</body></html>"
    ).encode("utf-8")
    ARTICLE_HTML = (
        "<html><body><article><p>" + "Detailed research content. " * 30 + "</p></article></body></html>"
    ).encode("utf-8")

    def test_extracts_dated_posts_and_enriches_body(self) -> None:
        with patch(
            "feeds._fetch_feed_bytes",
            side_effect=lambda url, *a, **kw: self.LISTING_HTML
            if url == "https://thinkingmachines.ai/blog/"
            else self.ARTICLE_HTML,
        ):
            posts = fetch_recent_posts(
                "https://thinkingmachines.ai/blog/",
                parser="html_time_listing",
                cutoff=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )

        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[-1].title, "End-to-End 4-Bit Training")
        self.assertEqual(
            posts[-1].url, "https://thinkingmachines.ai/blog/end-to-end-4-bit-training/"
        )
        self.assertEqual(posts[-1].published, datetime(2026, 11, 13, tzinfo=timezone.utc))
        self.assertEqual(
            posts[0].published, datetime(2026, 7, 31, 12, 0, tzinfo=timezone.utc)
        )
        self.assertIn("Detailed research content.", posts[-1].content_text)

    def test_raises_when_no_dated_links_found(self) -> None:
        with patch(
            "feeds._fetch_feed_bytes",
            return_value=b"<html><body><a href='/about'>About</a></body></html>",
        ):
            with self.assertRaisesRegex(RuntimeError, "no dated post links"):
                fetch_recent_posts(
                    "https://thinkingmachines.ai/blog/",
                    parser="html_time_listing",
                )


class BatchSizeCatalogTest(unittest.TestCase):
    def test_loads_batch_size_from_catalog(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blogs.json"
            path.write_text(
                json.dumps(
                    [
                        {"feed": "https://a.example.com/feed"},
                        {"feed": "https://theory.report/rss20.xml", "batch_size": 10},
                        {"feed": "https://b.example.com/feed", "batch_size": 1},
                    ]
                ),
                encoding="utf-8",
            )
            configs = feeds.load_feed_configs_from_file(str(path))

        self.assertIsNone(configs[0].batch_size)
        self.assertEqual(configs[1].batch_size, 10)
        self.assertIsNone(configs[2].batch_size)


class TruststoreFallbackTest(unittest.TestCase):
    def test_falls_back_to_truststore_only_on_cert_verification_error(self) -> None:
        import io
        import ssl
        from unittest.mock import MagicMock

        class FakeResp(io.BytesIO):
            headers: dict = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        primary = MagicMock()
        primary.open.side_effect = urllib.error.URLError(
            ssl.SSLCertVerificationError("self signed certificate in certificate chain")
        )
        fallback = MagicMock()
        fallback.open.return_value = FakeResp(b"<rss/>")

        with patch("feeds._assert_public_host"), \
             patch("feeds._opener", return_value=primary), \
             patch("feeds._truststore_opener", return_value=fallback):
            data = feeds._fetch_feed_bytes_once("https://www.math.columbia.edu/~woit/wordpress/?feed=rss2")

        self.assertEqual(data, b"<rss/>")
        primary.open.assert_called_once()
        fallback.open.assert_called_once()


if __name__ == "__main__":
    unittest.main()
