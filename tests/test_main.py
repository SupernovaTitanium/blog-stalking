from __future__ import annotations

import argparse
import io
import unittest
from unittest.mock import patch

import main
from datetime import datetime, timezone

from feeds import FeedPost, load_feed_configs_from_file
from main import (
    _post_key,
    _split_posts_for_email,
    _truncate_for_translation,
)


def _post(
    url: str,
    *,
    title: str = "Post",
    content_html: str = "<p>body</p>",
    translation: str | None = None,
    source: str = "Example",
) -> FeedPost:
    return FeedPost(
        id=url,
        url=url,
        title=title,
        published=datetime(2026, 9, 2, tzinfo=timezone.utc),
        content_html=content_html,
        content_text="body",
        source=source,
        feed_url="https://example.com/feed",
        translation=translation,
    )


class PostKeyTest(unittest.TestCase):
    def test_same_article_in_two_feeds_collapses_to_one_key(self) -> None:
        blog = _post("https://blog.example.com/2026/09/post/")
        mastodon = _post("https://blog.example.com/2026/09/post", source="Mastodon")

        self.assertEqual(_post_key(blog), _post_key(mastodon))

    def test_tracking_parameters_are_stripped(self) -> None:
        tracked = _post(
            "https://example.com/p?utm_source=rss&fbclid=abc&keep=1"
        )
        clean = _post("https://example.com/p?keep=1")

        self.assertEqual(_post_key(tracked), _post_key(clean))

    def test_www_and_scheme_case_are_normalized(self) -> None:
        a = _post("https://WWW.Example.com/p")
        b = _post("https://example.com/p")

        self.assertEqual(_post_key(a), _post_key(b))

    def test_falls_back_to_source_and_id_without_url(self) -> None:
        post = _post("")
        post.id = "guid-1"

        self.assertEqual(_post_key(post), f"{post.source}:guid-1")


class SplitPostsForEmailTest(unittest.TestCase):
    def test_splits_by_max_posts(self) -> None:
        posts = [_post(f"https://example.com/{i}") for i in range(7)]

        batches = _split_posts_for_email(posts, max_posts=3, max_bytes=10**9)

        self.assertEqual([len(b) for b in batches], [3, 3, 1])

    def test_splits_by_estimated_size(self) -> None:
        posts = [
            _post("https://example.com/1", content_html="<p>" + "x" * 4000 + "</p>"),
            _post("https://example.com/2", content_html="<p>" + "y" * 4000 + "</p>"),
            _post("https://example.com/3", content_html="<p>" + "z" * 4000 + "</p>"),
        ]

        # Each post estimates to ~6KB, so two fit under 12500 bytes; the
        # third starts a new email.
        batches = _split_posts_for_email(posts, max_posts=10, max_bytes=12500)

        self.assertEqual([len(b) for b in batches], [2, 1])

    def test_size_estimate_counts_utf8_bytes_for_cjk(self) -> None:
        # 2,000 CJK characters are ~6,000 bytes, so two posts (~8KB each with
        # overhead) cannot share a 12,500-byte email even though their
        # character count alone would fit.
        posts = [
            _post("https://example.com/1", content_html="<p>" + "中" * 2000 + "</p>"),
            _post("https://example.com/2", content_html="<p>" + "文" * 2000 + "</p>"),
        ]

        batches = _split_posts_for_email(posts, max_posts=10, max_bytes=12500)

        self.assertEqual([len(b) for b in batches], [1, 1])

    def test_oversized_single_post_still_delivered_alone(self) -> None:
        huge = _post("https://example.com/huge", content_html="x" * 200_000)
        small = _post("https://example.com/small")

        batches = _split_posts_for_email([huge, small], max_posts=10, max_bytes=1000)

        self.assertEqual([len(b) for b in batches], [1, 1])
        self.assertIs(batches[0][0], huge)

    def test_empty_posts_yield_single_batch_for_send_empty(self) -> None:
        self.assertEqual(_split_posts_for_email([], max_posts=5, max_bytes=1000), [[]])


class TranslationTruncationTest(unittest.TestCase):
    def test_short_text_passes_through(self) -> None:
        self.assertEqual(_truncate_for_translation("短文", 4000), "短文")

    def test_cap_zero_or_negative_disables_cap(self) -> None:
        long_text = "x" * 9000
        self.assertEqual(_truncate_for_translation(long_text, 0), long_text)
        self.assertEqual(_truncate_for_translation(long_text, -1), long_text)

    def test_long_text_is_cut_at_sentence_boundary(self) -> None:
        sentences = ["這是第 %d 句完整的句子。" % i for i in range(400)]
        text = "".join(sentences)

        truncated = _truncate_for_translation(text, 4000)

        self.assertLessEqual(len(truncated), 4000)
        # never a dangling fragment: always ends with a full sentence
        self.assertTrue(truncated.endswith("。"))
        self.assertNotEqual(truncated, text)


class PinnedFeedConfigTest(unittest.TestCase):
    def test_loads_pinned_flag_from_catalog(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feeds.json"
            path.write_text(
                json.dumps(
                    [
                        {"feed": "https://a.example.com/feed"},
                        {"feed": "https://b.example.com/feed", "pinned": True},
                    ]
                ),
                encoding="utf-8",
            )
            configs = load_feed_configs_from_file(str(path))

        self.assertFalse(configs[0].pinned)
        self.assertTrue(configs[1].pinned)


class ReasoningEffortArgumentsTest(unittest.TestCase):
    def _parse(self, flags=(), env=None):
        with (
            patch.object(main, "parser", argparse.ArgumentParser()),
            patch.dict("os.environ", env or {}, clear=True),
            patch("sys.argv", ["main.py", *flags]),
        ):
            return main._register_arguments()

    def test_unset_effort_is_none(self) -> None:
        self.assertIsNone(self._parse().openai_reasoning_effort)

    def test_legal_cli_values(self) -> None:
        for effort in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                args = self._parse(["--openai_reasoning_effort", effort])
                self.assertEqual(args.openai_reasoning_effort, effort)

    def test_empty_env_is_unset(self) -> None:
        self.assertIsNone(self._parse(env={"OPENAI_REASONING_EFFORT": ""}).openai_reasoning_effort)

    def test_env_max_and_cli_override(self) -> None:
        env = {"OPENAI_REASONING_EFFORT": "max"}
        self.assertEqual(self._parse(env=env).openai_reasoning_effort, "max")
        args = self._parse(["--openai_reasoning_effort", "high"], env)
        self.assertEqual(args.openai_reasoning_effort, "high")

    def test_invalid_cli_and_env_are_rejected(self) -> None:
        for flags, env in (
            (["--openai_reasoning_effort", "maximum"], {}),
            ([], {"OPENAI_REASONING_EFFORT": "maximum"}),
        ):
            with self.subTest(flags=flags, env=env):
                with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
                    self._parse(flags, env)

    def test_translate_posts_forwards_effort(self) -> None:
        args = self._parse(["--openai_reasoning_effort", "max"])
        with patch("main.Translator") as translator:
            from translation import PostDigest

            translator.return_value.digest_texts.return_value = [PostDigest("摘要", "翻譯")]
            post = _post("https://example.com/post")
            self.assertEqual(main._translate_posts([post], args), [])
            self.assertEqual(translator.call_args.kwargs["reasoning_effort"], "max")
            self.assertEqual(post.translation, "翻譯")


class UniformThresholdBatchAndDryRunTest(unittest.TestCase):
    def _parse(self, flags=(), env=None):
        with (
            patch.object(main, "parser", argparse.ArgumentParser()),
            patch.dict("os.environ", env or {}, clear=True),
            patch("sys.argv", ["main.py", *flags]),
        ):
            return main._register_arguments()

    def test_uniform_8000_threshold_applies_without_whitelist(self) -> None:
        args = self._parse()
        short_post = _post("https://terrytao.wordpress.com/short")
        short_post.pinned = True
        short_post.content_text = "a" * 7999

        long_pinned = _post("https://terrytao.wordpress.com/long")
        long_pinned.pinned = True
        long_pinned.content_text = "a" * 8000

        self.assertEqual(main._post_digest_mode(short_post, args), "full")
        self.assertEqual(main._post_digest_mode(long_pinned, args), "deep_summary")

    def test_batch_source_posts_route_to_digest_batch_and_stay_in_one_email(self) -> None:
        args = self._parse()
        batch_posts = []
        for i in range(12):
            p = _post(f"https://eccc.weizmann.ac.il/report/2026/{i}", source="Theory of Computing Report")
            p.source_name = "Theory of Computing Report"
            p.feed_url = "https://theory.report/rss20.xml"
            p.batch_size = 10
            p.content_text = f"Abstract for paper {i}"
            batch_posts.append(p)

        with patch("main.Translator") as translator_cls:
            from translation import PostDigest

            translator_cls.return_value.digest_batch.return_value = [
                PostDigest(f"摘要 {i}", f"【論文】標題 {i}\n摘要 {i}", mode="batch_summary")
                for i in range(12)
            ]
            failed = main._translate_posts(batch_posts, args)

        self.assertEqual(failed, [])
        translator_cls.return_value.digest_texts.assert_not_called()
        translator_cls.return_value.digest_batch.assert_called_once()
        self.assertEqual(translator_cls.return_value.digest_batch.call_args.kwargs["batch_size"], 10)
        self.assertTrue(all(p.digest_mode == "batch_summary" for p in batch_posts))

        # All 12 batch posts stay together as 1 logical unit even with max_posts=5
        email_batches = _split_posts_for_email(batch_posts, max_posts=5, max_bytes=90000)
        self.assertEqual(len(email_batches), 1)
        self.assertEqual(len(email_batches[0]), 12)

    def test_deep_summary_posts_exclude_raw_html_from_email_size_estimate(self) -> None:
        posts = []
        for i in range(3):
            p = _post(f"https://example.com/long-{i}", content_html="<p>" + "x" * 50000 + "</p>")
            p.digest_mode = "deep_summary"
            p.summary = "簡短摘要"
            p.translation = "【核心論點】\n精要摘要內容"
            posts.append(p)

        batches = _split_posts_for_email(posts, max_posts=5, max_bytes=20000)
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]), 3)

    def test_dry_run_skips_mailer_and_state_writes(self) -> None:
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock

        from translation import PostDigest

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            feed_list = tmp_path / "feeds.json"
            feed_list.write_text(json.dumps([{"feed": "https://a.example.com/feed"}]), encoding="utf-8")
            html_dir = tmp_path / "out"

            post = _post("https://a.example.com/1")
            argv = [
                "main.py",
                "--dry-run",
                "--feed_list", str(feed_list),
                "--state_file", str(state_path),
                "--email_html_dir", str(html_dir),
                "--openai_api_key", "unit-test-dummy",
                "--openai_model", "gpt-6.3-astra",
            ]
            mailer_cls = MagicMock()
            with patch.object(main, "parser", argparse.ArgumentParser()), \
                 patch("sys.argv", argv), \
                 patch.object(main, "fetch_recent_posts", return_value=[post]), \
                 patch.object(main.Translator, "digest_texts", return_value=[PostDigest("摘要", "翻譯")]), \
                 patch.object(main, "Mailer", mailer_cls):
                main.main()

            mailer_cls.assert_not_called()
            self.assertFalse(state_path.exists())
            self.assertFalse((tmp_path / main.PENDING_DIGESTS_FILE).exists())
            rendered_files = list(html_dir.glob("dryrun-digest-*.html"))
            self.assertEqual(len(rendered_files), 1)


if __name__ == "__main__":
    unittest.main()
