"""Regression tests for the bugs listed in claude_modify.md."""

from __future__ import annotations

import argparse
import io
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import main as main_module
from construct_email import _render_text_with_math
from feeds import FeedConfig, FeedPost
from translation import PostDigest, Translator

# Dummy auth value for the mocked OpenAI client; never a real credential.
_TEST_AUTH_VALUE = "unit-test-dummy"
_GOOD = '{"summary":"摘要","translation":"翻譯"}'


def _response(content: str, finish_reason: str = "stop") -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason=finish_reason,
                message=SimpleNamespace(content=content),
            )
        ]
    )


def _translator(**kwargs) -> Translator:
    return Translator(
        api_key=_TEST_AUTH_VALUE,
        model="glm-5.3",
        target_language="Chinese (Traditional)",
        **kwargs,
    )


# --- Bug 1: "429" substring false positive ---------------------------------


class RateLimitDetectionTest(unittest.TestCase):
    def test_token_count_containing_429_is_not_a_rate_limit(self) -> None:
        exc = Exception(
            "This model's maximum context length is 128000 tokens. "
            "However, you requested 130429 tokens"
        )
        self.assertFalse(_translator()._is_rate_limit_error(exc))

    def test_real_rate_limits_are_still_detected(self) -> None:
        by_status = Exception("boom")
        by_status.status_code = 429
        by_text = Exception("Too Many Requests")
        self.assertTrue(_translator()._is_rate_limit_error(by_status))
        self.assertTrue(_translator()._is_rate_limit_error(by_text))


# --- Bug 2: failed digests must be detectable ------------------------------


class PostDigestFailedTest(unittest.TestCase):
    def test_error_and_rate_limited_markers_are_failures(self) -> None:
        self.assertTrue(PostDigest("x", Translator.INVALID_RESPONSE).failed)
        self.assertTrue(PostDigest("x", "[Translation error: boom]").failed)
        self.assertTrue(PostDigest("x", Translator.RATE_LIMITED).failed)

    def test_success_and_permanent_skips_are_not_failures(self) -> None:
        self.assertFalse(PostDigest("摘要", "完整翻譯").failed)
        self.assertFalse(PostDigest("", "").failed)
        self.assertFalse(PostDigest(Translator.FILTERED, Translator.FILTERED).failed)
        self.assertFalse(PostDigest(Translator.TRUNCATED, Translator.TRUNCATED).failed)


# --- Bug 3: finish_reason == "length" --------------------------------------


class TruncatedOutputTest(unittest.TestCase):
    def test_truncated_response_is_split_and_retried(self) -> None:
        translator = _translator()
        paragraphs = ["第一段內容 " * 30, "第二段內容 " * 30]
        text = "\n\n".join(paragraphs)
        create_mock = MagicMock(
            side_effect=[
                _response('{"summary":"摘', finish_reason="length"),
                _response(_GOOD),
                _response(_GOOD),
            ]
        )
        translator.client.chat.completions.create = create_mock

        digest = translator.digest_texts([text])[0]

        self.assertEqual(create_mock.call_count, 3)
        self.assertEqual(digest.translation, "翻譯\n\n翻譯")
        self.assertFalse(digest.failed)

    def test_unsplittable_truncation_gets_permanent_marker(self) -> None:
        translator = _translator()
        create_mock = MagicMock(return_value=_response("{", finish_reason="length"))
        translator.client.chat.completions.create = create_mock

        digest = translator.digest_texts(["short text"])[0]

        self.assertEqual(digest.translation, Translator.TRUNCATED)
        self.assertFalse(digest.failed)


# --- Minor: "$5 ... $10" is not math ---------------------------------------


class CurrencyIsNotMathTest(unittest.TestCase):
    def test_prices_stay_plain_text(self) -> None:
        rendered = _render_text_with_math("售價 $5，另一款售價 $10，差距很小。")
        self.assertNotIn("math-inline", rendered)
        self.assertIn("$5", rendered)
        self.assertIn("$10", rendered)

    def test_real_inline_math_still_renders(self) -> None:
        for source in ("結論是 $E=mc^2$。", "令 $x$ 與 $y$ 為實數", "見 $n$-th 項"):
            self.assertIn("math-inline", _render_text_with_math(source), source)

    def test_math_starting_with_a_digit_still_renders(self) -> None:
        self.assertIn("math-inline", _render_text_with_math("令 $2x+1$ 為奇數"))


# --- Bugs 2/4 + minor: run-state handling in main() ------------------------


def _post(url: str, feed_url: str = "https://a.example.com/feed") -> FeedPost:
    return FeedPost(
        id=url,
        url=url,
        title=url,
        published=datetime.now(timezone.utc) - timedelta(hours=1),
        content_html="<p>body</p>",
        content_text="body text",
        source="Example",
        feed_url=feed_url,
    )


class LogEncodingTest(unittest.TestCase):
    def test_log_is_utf8_whatever_the_code_page_of_the_redirected_stdout(self) -> None:
        raw = io.BytesIO()
        stdout = io.TextIOWrapper(raw, encoding="cp950")  # what the runner's redirect got
        self.addCleanup(lambda: (main_module.logger.remove(), main_module.logger.add(sys.stderr)))

        with patch("sys.stdout", stdout), patch("sys.argv", ["main.py"]), patch.object(
            main_module, "parser", argparse.ArgumentParser()
        ):
            main_module._register_arguments()
            main_module.logger.info("café · ó · 中文")
            stdout.flush()

        self.assertIn("café · ó · 中文", raw.getvalue().decode("utf-8"))

    def test_stdout_that_cannot_be_reconfigured_is_used_as_it_is(self) -> None:
        stdout = io.StringIO()
        self.addCleanup(lambda: (main_module.logger.remove(), main_module.logger.add(sys.stderr)))

        with patch("sys.stdout", stdout), patch("sys.argv", ["main.py"]), patch.object(
            main_module, "parser", argparse.ArgumentParser()
        ):
            main_module._register_arguments()
            main_module.logger.info("still logged")

        self.assertIn("still logged", stdout.getvalue())


class DigestKeyTest(unittest.TestCase):
    def test_every_setting_that_shapes_the_answer_is_part_of_the_key(self) -> None:
        settings = dict(
            translation_max_chars=0,
            openai_model="m",
            target_language="Chinese (Traditional)",
            openai_reasoning_effort="low",
            openai_max_tokens=16384,
            translation_chunk_chars=-1,
        )
        post = _post("https://a.example.com/1")
        post.content_text = "A sentence. " * 50  # long enough for the cap below to cut
        key = main_module._digest_key(post, argparse.Namespace(**settings))

        for name, other in (
            ("openai_model", "n"),
            ("target_language", "Japanese"),
            ("openai_reasoning_effort", "high"),
            ("openai_max_tokens", 1024),
            ("translation_chunk_chars", 8000),
            ("translation_max_chars", 100),
        ):
            with self.subTest(setting=name):
                changed = argparse.Namespace(**{**settings, name: other})
                self.assertNotEqual(main_module._digest_key(post, changed), key)


class MainRunStateTest(unittest.TestCase):
    """Drives main.main() end to end with the network/LLM/SMTP stubbed out."""

    def setUp(self) -> None:
        self.digested: list[str] = []  # every text the LLM was asked for, in all runs

    def _run(
        self,
        *,
        fetch,
        digest_side_effect=None,
        send_side_effect=None,
        extra_args=(),
        feeds=("https://a.example.com/feed", "https://b.example.com/feed"),
        delivered_before=(),
        workdir: Path | None = None,
    ) -> tuple[dict, BaseException | None, MagicMock]:
        """One run of main(); runs given the same ``workdir`` share their state."""
        with TemporaryDirectory() as scratch:
            tmp = workdir or Path(scratch)
            state_path = Path(tmp) / "state.json"
            if delivered_before:
                state_path.write_text(
                    json.dumps(
                        {
                            "window_end": datetime.now(timezone.utc).isoformat(),
                            "seen_posts": list(delivered_before),
                        }
                    )
                )
            feed_list = Path(tmp) / "feeds.json"
            feed_list.write_text(json.dumps([{"feed": url} for url in feeds]))

            def fake_digest(self_, texts, on_digest=None):
                self.digested.extend(texts)
                if digest_side_effect is not None:
                    results = digest_side_effect(texts)
                else:
                    results = [PostDigest("摘要", "翻譯") for _ in texts]
                for index, digest in enumerate(results):
                    if on_digest is not None:
                        on_digest(index, digest)
                return results

            argv = [
                "main.py",
                "--feed_list", str(feed_list),
                "--state_file", str(state_path),
                "--email_html_dir", "none",
                "--openai_api_key", _TEST_AUTH_VALUE,
                "--openai_model", "m",
                "--smtp_server", "smtp.example.com",
                "--sender", "a@example.com",
                "--sender_password", _TEST_AUTH_VALUE,
                "--receiver", "b@example.com",
                *extra_args,
            ]
            send_mock = MagicMock(side_effect=send_side_effect)
            mailer_class = MagicMock()
            mailer_class.return_value.__enter__.return_value.send = send_mock
            mailer_class.return_value.__exit__.return_value = False  # let exceptions out
            error: BaseException | None = None
            # Fresh parser per call: main.py builds a module-level parser.
            with patch.object(main_module, "parser", argparse.ArgumentParser()), \
                 patch("sys.argv", argv), \
                 patch.object(main_module, "fetch_recent_posts", side_effect=fetch), \
                 patch.object(Translator, "digest_texts", fake_digest), \
                 patch.object(main_module, "Mailer", mailer_class):
                try:
                    main_module.main()
                except BaseException as exc:  # noqa: BLE001 - asserted by callers
                    error = exc
            state = json.loads(state_path.read_text()) if state_path.exists() else {}
            return state, error, send_mock

    def test_failed_translation_is_not_marked_delivered_and_run_fails(self) -> None:
        good, bad = _post("https://a.example.com/good"), _post("https://a.example.com/bad")

        def fetch(url, *args, **kwargs):
            return [good, bad] if "a.example" in url else []

        def digest(texts):
            return [
                PostDigest("摘要", "翻譯"),
                PostDigest("[Translation error: boom]", "[Translation error: boom]"),
            ]

        state, error, send_mock = self._run(fetch=fetch, digest_side_effect=digest)

        self.assertIsNotNone(error)
        self.assertIn("held back for retry", str(error))
        self.assertEqual(send_mock.call_count, 1)  # the good post still ships
        self.assertEqual(state["seen_posts"], [main_module._post_key(good)])

    def test_failed_feed_holds_the_window_back(self) -> None:
        def fetch(url, *args, **kwargs):
            if "b.example" in url:
                raise RuntimeError("Failed to parse feed")
            return [_post("https://a.example.com/p")]

        before = datetime.now(timezone.utc)
        state, error, _ = self._run(fetch=fetch)

        self.assertIsNone(error)
        window_end = datetime.fromisoformat(state["window_end"])
        # Held at (run cutoff + grace), i.e. ~24h ago, not "now".
        self.assertLess(window_end, before - timedelta(hours=23))

    def test_healthy_run_advances_the_window(self) -> None:
        before = datetime.now(timezone.utc)
        state, error, _ = self._run(
            fetch=lambda url, *a, **k: [_post("https://a.example.com/p")]
            if "a.example" in url
            else []
        )

        self.assertIsNone(error)
        self.assertGreaterEqual(datetime.fromisoformat(state["window_end"]), before)

    def test_partial_email_failure_records_only_sent_posts(self) -> None:
        posts = [_post(f"https://a.example.com/{i}") for i in range(4)]

        def fetch(url, *args, **kwargs):
            return posts if "a.example" in url else []

        state, error, send_mock = self._run(
            fetch=fetch,
            extra_args=("--email_max_posts", "2"),
            send_side_effect=[None, RuntimeError("smtp down")],
        )

        self.assertIsNotNone(error)
        self.assertEqual(send_mock.call_count, 2)
        self.assertEqual(
            state["seen_posts"],
            [main_module._post_key(p) for p in posts[:2]],
        )

    def test_digests_of_an_email_that_failed_are_not_bought_again(self) -> None:
        posts = [_post(f"https://a.example.com/{i}") for i in range(2)]

        def fetch(url, *args, **kwargs):
            return posts if "a.example" in url else []

        with TemporaryDirectory() as tmp:
            _, first_error, _ = self._run(
                fetch=fetch, send_side_effect=OSError("smtp down"), workdir=Path(tmp)
            )
            asked_first = len(self.digested)
            state, second_error, send_mock = self._run(fetch=fetch, workdir=Path(tmp))
            left_over = (Path(tmp) / main_module.PENDING_DIGESTS_FILE).exists()

        self.assertIsNotNone(first_error)
        self.assertEqual(asked_first, 2)
        self.assertEqual(len(self.digested), 2)  # the second run asked for nothing
        self.assertIsNone(second_error)
        self.assertEqual(send_mock.call_count, 1)
        self.assertEqual(len(state["seen_posts"]), 2)
        self.assertFalse(left_over)

    def test_run_killed_between_parts_resumes_with_the_parts_not_yet_sent(self) -> None:
        posts = [_post(f"https://a.example.com/{i}") for i in range(4)]

        def fetch(url, *args, **kwargs):
            return posts if "a.example" in url else []

        with TemporaryDirectory() as tmp:
            _, killed, _ = self._run(
                fetch=fetch,
                extra_args=("--email_max_posts", "2"),
                send_side_effect=[None, KeyboardInterrupt()],
                workdir=Path(tmp),
            )
            state, error, send_mock = self._run(
                fetch=fetch, extra_args=("--email_max_posts", "2"), workdir=Path(tmp)
            )

        self.assertIsInstance(killed, KeyboardInterrupt)
        self.assertIsNone(error)
        self.assertEqual(send_mock.call_count, 1)  # only the part the kill interrupted
        self.assertEqual(len(self.digested), 4)  # and no digest bought twice
        self.assertEqual(
            state["seen_posts"], [main_module._post_key(p) for p in posts]
        )

    def test_digest_paid_for_after_a_torn_pending_line_survives_a_kill(self) -> None:
        def fetch(url, *args, **kwargs):
            return [_post("https://a.example.com/new")] if "a.example" in url else []

        with TemporaryDirectory() as tmp:
            pending = Path(tmp) / main_module.PENDING_DIGESTS_FILE
            torn = '{"text": "h-torn", "summary": "摘'.encode("utf-8")[:-1]
            pending.write_bytes(
                b'{"text": "h-old", "summary": "s", "translation": "t"}\n' + torn
            )
            _, killed, _ = self._run(
                fetch=fetch, send_side_effect=KeyboardInterrupt(), workdir=Path(tmp)
            )
            kept = main_module.load_pending_digests(pending)

        self.assertIsInstance(killed, KeyboardInterrupt)
        self.assertEqual(len(kept), 2)  # the old digest and the one just paid for
        self.assertIn("h-old", kept)

    def test_unreadable_state_is_reported(self) -> None:
        def fetch(url, *args, **kwargs):
            return []

        with TemporaryDirectory() as tmp:
            (Path(tmp) / "state.json").write_text("{torn", encoding="utf-8")
            with patch.object(main_module.logger, "warning") as warning:
                self._run(fetch=fetch, workdir=Path(tmp))

        self.assertIn("unreadable", " ".join(str(c.args[0]) for c in warning.call_args_list))

    def test_post_carried_by_an_aggregator_too_is_credited_to_its_author(self) -> None:
        def from_feed(feed_url: str) -> FeedPost:
            post = _post("https://a.example.com/essay")
            post.feed_url = feed_url
            return post

        def fetch(url, *args, **kwargs):
            return [from_feed(url)]

        for feeds in (
            ("https://a.example.com/feed", "https://aggregator.example.net/feed"),
            ("https://aggregator.example.net/feed", "https://a.example.com/feed"),
        ):
            with self.subTest(order=feeds), patch.object(
                main_module, "render_email", return_value="<p>x</p>"
            ) as render:
                self._run(fetch=fetch, feeds=feeds)
                (delivered,) = render.call_args.args[0]
                self.assertEqual(delivered.feed_url, "https://a.example.com/feed")

    def test_part_that_cannot_be_rendered_keeps_the_record_of_parts_already_sent(self) -> None:
        posts = [_post(f"https://a.example.com/{i}") for i in range(4)]
        second_part = [p.url for p in posts[2:]]
        real_render = main_module.render_email

        def fetch(url, *args, **kwargs):
            return posts if "a.example" in url else []

        def render(batch, language):
            if [p.url for p in batch] == second_part:
                raise OSError("disk full")
            return real_render(batch, language)

        with patch.object(main_module, "render_email", side_effect=render):
            state, error, send_mock = self._run(
                fetch=fetch, extra_args=("--email_max_posts", "2")
            )

        self.assertIn("email part 2/2: OSError: disk full", str(error))
        self.assertEqual(send_mock.call_count, 1)
        self.assertEqual(
            state["seen_posts"],
            [main_module._post_key(p) for p in posts[:2]],
        )

    def test_max_post_num_cut_holds_the_window_back(self) -> None:
        posts = [_post(f"https://a.example.com/{i}") for i in range(3)]

        def fetch(url, *args, **kwargs):
            return posts if "a.example" in url else []

        before = datetime.now(timezone.utc)
        state, error, _ = self._run(fetch=fetch, extra_args=("--max_post_num", "1"))

        self.assertIsNone(error)
        self.assertLess(datetime.fromisoformat(state["window_end"]), before - timedelta(hours=23))
        self.assertEqual(len(state["seen_posts"]), 1)

    def test_delivered_posts_are_exempt_from_article_fetches(self) -> None:
        old, new = _post("https://a.example.com/old"), _post("https://a.example.com/new")
        verdicts: dict[str, bool] = {}

        def fetch(url, *args, needs_content, **kwargs):
            if "a.example" not in url:
                return []
            verdicts.update({post.url: needs_content(post) for post in (old, new)})
            return [old, new]

        state, error, send_mock = self._run(
            fetch=fetch, delivered_before=(main_module._post_key(old),)
        )

        self.assertIsNone(error)
        self.assertEqual(verdicts, {old.url: False, new.url: True})
        self.assertEqual(send_mock.call_count, 1)
        self.assertEqual(
            state["seen_posts"], [main_module._post_key(old), main_module._post_key(new)]
        )


if __name__ == "__main__":
    unittest.main()
