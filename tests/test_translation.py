from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from openai import BadRequestError

from translation import (
    BatchItem,
    PostDigest,
    Translator,
    Usage,
    has_translatable_prose,
    looks_like_target_language,
)

# Dummy auth value for the mocked OpenAI client; never a real credential.
_TEST_AUTH_VALUE = "unit-test-dummy"


class _FakeBadRequest(BadRequestError):
    """BadRequestError with a duck-typed response.

    Subclassing skips openai's __init__ (which requires a real HTTP
    response object whose type changed across openai 1.x -> 3.x); the
    translator only ever reads exc.response.json() and str(exc).
    """

    def __init__(self, payload: dict):
        self.response = SimpleNamespace(json=lambda: payload)


def _bad_request(payload: dict) -> BadRequestError:
    return _FakeBadRequest(payload)


def _rate_limit_error() -> Exception:
    exc = Exception("Error code: 429 - Too Many Requests")
    exc.status_code = 429
    return exc


def _response(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=content),
            )
        ]
    )


class LooksLikeTargetLanguageTest(unittest.TestCase):
    def test_chinese_target_accepts_chinese_and_rejects_english(self) -> None:
        self.assertTrue(looks_like_target_language("這是一段中文摘要。", "Chinese (Traditional)"))
        self.assertFalse(
            looks_like_target_language(
                "This is a long English sentence that should not pass.",
                "Chinese (Traditional)",
            )
        )

    def test_short_strings_are_accepted(self) -> None:
        self.assertTrue(looks_like_target_language("f(x) = x²", "Chinese (Traditional)"))

    def test_non_chinese_targets_are_accepted_as_is(self) -> None:
        self.assertTrue(looks_like_target_language("anything", "French"))


class HasTranslatableProseTest(unittest.TestCase):
    def test_hashes_numbers_and_urls_have_no_prose(self) -> None:
        for text in (
            "e131fa0bff36774eb8f046777bc231476a8d51753a11bfb80790281f5505cfec",
            "3.14159 2.71828",
            "https://example.com/some/path",
            "",
        ):
            self.assertFalse(has_translatable_prose(text), text)

    def test_words_count_as_prose(self) -> None:
        self.assertTrue(has_translatable_prose("source text"))
        self.assertTrue(has_translatable_prose("See https://example.com"))


class DigestRequestTest(unittest.TestCase):
    def _translator(self, **kwargs) -> Translator:
        return Translator(
            api_key=_TEST_AUTH_VALUE,
            model="glm-5.3",
            target_language="Chinese (Traditional)",
            **kwargs,
        )

    def test_single_request_returns_summary_and_translation(self) -> None:
        translator = self._translator()
        create_mock = MagicMock(
            return_value=_response('{"summary":"中文摘要","translation":"完整中文翻譯"}')
        )
        translator.client.chat.completions.create = create_mock

        digests = translator.digest_texts(["source text"])

        self.assertEqual(digests, [PostDigest(summary="中文摘要", translation="完整中文翻譯")])
        self.assertEqual(create_mock.call_count, 1)
        response_format = create_mock.call_args.kwargs["response_format"]
        self.assertEqual(response_format["type"], "json_schema")
        self.assertEqual(response_format["json_schema"]["name"], "post_digest")

    def test_invalid_structured_output_returns_markers(self) -> None:
        translator = self._translator()
        translator.client.chat.completions.create = MagicMock(
            return_value=_response("not-json-response")
        )

        digests = translator.digest_texts(["source text"])

        self.assertEqual(
            digests,
            [PostDigest(Translator.INVALID_RESPONSE, Translator.INVALID_RESPONSE)],
        )

    def test_english_translation_is_rejected_for_chinese_target(self) -> None:
        translator = self._translator()
        translator.client.chat.completions.create = MagicMock(
            return_value=_response(
                '{"summary":"這是中文摘要","translation":"This is a long English translation '
                'that should not pass for a Chinese translation output."}'
            )
        )

        digests = translator.digest_texts(["source text"])

        self.assertEqual(digests[0].translation, Translator.INVALID_RESPONSE)

    def test_echoed_translation_of_untranslatable_source_is_accepted(self) -> None:
        source = "e131fa0bff36774eb8f046777bc231476a8d51753a11bfb80790281f5505cfec"
        translator = self._translator()
        translator.client.chat.completions.create = MagicMock(
            return_value=_response(
                '{"summary":"提供的內容是一串十六進位字元，未包含其他文字。",'
                '"translation":"%s"}' % source
            )
        )

        digests = translator.digest_texts([source])

        self.assertFalse(digests[0].failed)
        self.assertEqual(digests[0].translation, source)

    def test_bad_summary_is_salvaged_from_good_translation(self) -> None:
        translation = "這是一段足夠長的中文翻譯，用來作為摘要的替代品，包含技術細節與結論。"
        translator = self._translator()
        translator.client.chat.completions.create = MagicMock(
            return_value=_response(
                '{"summary":"This is an English summary that must be rejected.","translation":"%s"}'
                % translation
            )
        )

        digests = translator.digest_texts(["source text"])

        self.assertIn("中文翻譯", digests[0].summary)
        self.assertEqual(digests[0].translation, translation)

    def test_oversized_summary_is_clamped(self) -> None:
        translator = self._translator()
        translator.client.chat.completions.create = MagicMock(
            return_value=_response('{"summary":"' + "摘" * 400 + '","translation":"翻譯"}')
        )

        digests = translator.digest_texts(["source text"])

        self.assertLessEqual(len(digests[0].summary), Translator.SUMMARY_MAX_CHARS)

    def test_empty_text_is_free(self) -> None:
        translator = self._translator()
        create_mock = MagicMock(return_value=_response("{}"))
        translator.client.chat.completions.create = create_mock

        digests = translator.digest_texts([""])

        self.assertEqual(digests, [PostDigest(summary="", translation="")])
        create_mock.assert_not_called()


class TranslatorOptionsTest(unittest.TestCase):
    def _translator(self, **kwargs) -> Translator:
        return Translator(
            api_key=_TEST_AUTH_VALUE,
            model="glm-5.3",
            target_language="Chinese (Traditional)",
            **kwargs,
        )

    def test_max_tokens_sent_when_positive(self) -> None:
        translator = self._translator(max_tokens=16384)
        create_mock = MagicMock(
            return_value=_response('{"summary":"摘要","translation":"翻譯"}')
        )
        translator.client.chat.completions.create = create_mock

        translator.digest_texts(["text"])

        self.assertEqual(create_mock.call_args.kwargs["max_tokens"], 16384)

    def test_max_tokens_omitted_when_unset(self) -> None:
        translator = self._translator(max_tokens=None)
        create_mock = MagicMock(
            return_value=_response('{"summary":"摘要","translation":"翻譯"}')
        )
        translator.client.chat.completions.create = create_mock

        translator.digest_texts(["text"])

        self.assertNotIn("max_tokens", create_mock.call_args.kwargs)

    def test_reasoning_effort_sent_only_when_set(self) -> None:
        for effort in (None, "none", "minimal", "low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                translator = self._translator(reasoning_effort=effort)
                create_mock = MagicMock(
                    return_value=_response('{"summary":"摘要","translation":"翻譯"}')
                )
                translator.client.chat.completions.create = create_mock
                translator.digest_texts(["text"])
                if effort is None:
                    self.assertNotIn("reasoning_effort", create_mock.call_args.kwargs)
                else:
                    self.assertEqual(create_mock.call_args.kwargs["reasoning_effort"], effort)

    def test_invalid_reasoning_effort_rejected_before_client_creation(self) -> None:
        with patch("translation.OpenAI") as client, self.assertRaises(ValueError):
            self._translator(reasoning_effort="maximum")
        client.assert_not_called()

    def test_base_url_is_forwarded_to_client(self) -> None:
        translator = self._translator(base_url="https://api.z.ai/api/coding/paas/v4")
        self.assertEqual(
            translator.client.base_url, "https://api.z.ai/api/coding/paas/v4/"
        )


class TranslationChunkingTest(unittest.TestCase):
    SHORT_TEXT = ("Paragraph with a few sentences. " * 8 + "\n\n") * 10  # ~2.6k chars (<8k)
    LONG_TEXT = ("Paragraph with a few sentences. " * 8 + "\n\n") * 40  # ~10.3k chars (>=8k)

    def _translator(self, **kwargs) -> Translator:
        return Translator(
            api_key=_TEST_AUTH_VALUE,
            model="glm-5.3",
            target_language="Chinese (Traditional)",
            **kwargs,
        )

    def _mock_create(self, translator) -> MagicMock:
        create_mock = MagicMock(
            return_value=_response('{"summary":"中文摘要","translation":"完整中文翻譯"}')
        )
        translator.client.chat.completions.create = create_mock
        return create_mock

    def test_default_chunk_chars_sends_whole_short_article_in_one_request(self) -> None:
        translator = self._translator()
        create_mock = self._mock_create(translator)

        digests = translator.digest_texts([self.SHORT_TEXT])

        self.assertEqual(create_mock.call_count, 1)
        sent = create_mock.call_args.kwargs["messages"][1]["content"]
        self.assertEqual(len(sent), len(self.SHORT_TEXT))
        self.assertEqual(digests[0].mode, "full")

    def test_positive_chunk_chars_splits_short_article_requests(self) -> None:
        translator = self._translator(chunk_chars=300)
        create_mock = self._mock_create(translator)

        digests = translator.digest_texts([self.SHORT_TEXT])

        self.assertGreater(create_mock.call_count, 1)
        for call in create_mock.call_args_list:
            self.assertLessEqual(len(call.kwargs["messages"][1]["content"]), 300)
        # Summary comes from the first chunk; translations are joined.
        self.assertEqual(digests[0].summary, "中文摘要")
        self.assertIn("完整中文翻譯", digests[0].translation)
        self.assertEqual(digests[0].mode, "full")

    def test_long_article_routes_to_deep_summary_in_one_request(self) -> None:
        translator = self._translator()
        create_mock = MagicMock(
            return_value=_response(
                '{"summary":"長文核心概覽","core_thesis":"本文核心論點。",'
                '"key_points":["重點一","重點二"],'
                '"technical_details":"實驗與推導細節。",'
                '"takeaways":["啟示一"]}'
            )
        )
        translator.client.chat.completions.create = create_mock

        digests = translator.digest_texts([self.LONG_TEXT])

        self.assertEqual(create_mock.call_count, 1)
        self.assertEqual(
            create_mock.call_args.kwargs["response_format"]["json_schema"]["name"],
            "post_deep_summary",
        )
        self.assertEqual(digests[0].mode, "deep_summary")
        self.assertEqual(digests[0].summary, "長文核心概覽")
        self.assertIn("【核心論點】", digests[0].translation)
        self.assertIn("• 重點一", digests[0].translation)
        self.assertIn("【結論與啟示】", digests[0].translation)


class LongArticleParallelSectionTest(unittest.TestCase):
    def _translator(self, **kwargs) -> Translator:
        return Translator(
            api_key=_TEST_AUTH_VALUE,
            model="gpt-6.3-astra",
            target_language="Chinese (Traditional)",
            **kwargs,
        )

    def test_extra_long_article_splits_sections_in_parallel_then_synthesizes(self) -> None:
        import threading
        import time

        # ~24,000 chars with section cap 9,000 -> 3 sections + 1 synthesis = 4 calls
        extra_long = ("Section paragraph with concrete technical details. " * 20 + "\n\n") * 24
        translator = self._translator(
            workers=2,
            long_article_chars=8000,
            long_section_chars=9000,
            long_section_workers=2,
        )
        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        schemas: list[str] = []

        def create(**kwargs):
            nonlocal in_flight, max_in_flight
            schema_name = kwargs["response_format"]["json_schema"]["name"]
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                schemas.append(schema_name)
            try:
                if schema_name == "section_notes":
                    time.sleep(0.05)
                    return _response('{"section_notes":"• 段落關鍵技術要點與數據"}')
                return _response(
                    '{"summary":"整合後核心摘要","core_thesis":"全文核心論點。",'
                    '"key_points":["整合要點一","整合要點二"],'
                    '"technical_details":"完整推導細節。",'
                    '"takeaways":["最終結論"]}'
                )
            finally:
                with lock:
                    in_flight -= 1

        translator.client.chat.completions.create = MagicMock(side_effect=create)
        (digest,) = translator.digest_texts([extra_long])

        self.assertEqual(digest.mode, "deep_summary")
        self.assertFalse(digest.failed)
        self.assertEqual(digest.summary, "整合後核心摘要")
        self.assertIn("【核心論點】", digest.translation)
        self.assertGreaterEqual(schemas.count("section_notes"), 2)
        self.assertEqual(schemas[-1], "post_deep_summary")
        # Ran in parallel (>1) while strictly respecting concurrency cap (<=2)
        self.assertEqual(max_in_flight, 2)

    def test_threshold_boundary_7999_vs_8000(self) -> None:
        translator = self._translator(long_article_chars=8000, long_section_chars=15000)
        schemas: list[str] = []

        def create(**kwargs):
            name = kwargs["response_format"]["json_schema"]["name"]
            schemas.append(name)
            if name == "post_deep_summary":
                return _response(
                    '{"summary":"長摘要","core_thesis":"核心","key_points":["要點"],'
                    '"technical_details":"細節","takeaways":["結論"]}'
                )
            return _response('{"summary":"短摘要","translation":"短文完整翻譯"}')

        translator.client.chat.completions.create = MagicMock(side_effect=create)
        digests = translator.digest_texts(["a" * 7999, "b" * 8000])

        self.assertEqual([d.mode for d in digests], ["full", "deep_summary"])
        self.assertEqual(sorted(schemas), ["post_deep_summary", "post_digest"])

    def test_retryable_section_error_marks_long_post_failed(self) -> None:
        extra_long = ("Technical paragraph content here. " * 25 + "\n\n") * 22
        translator = self._translator(
            workers=1,
            long_article_chars=8000,
            long_section_chars=9000,
            transient_retries=0,
        )
        translator.client.chat.completions.create = MagicMock(
            side_effect=RuntimeError("network drop")
        )

        (digest,) = translator.digest_texts([extra_long])

        self.assertEqual(digest.mode, "deep_summary")
        self.assertTrue(digest.failed)


class BatchDigestTest(unittest.TestCase):
    def _translator(self, **kwargs) -> Translator:
        kwargs.setdefault("workers", 2)
        return Translator(
            api_key=_TEST_AUTH_VALUE,
            model="gpt-6.3-astra",
            target_language="Chinese (Traditional)",
            **kwargs,
        )

    def _items(self, count: int) -> list[BatchItem]:
        return [
            BatchItem(
                title=f"TR26-3{i:02d} | Paper {i}",
                url=f"https://eccc.weizmann.ac.il/report/2026/3{i:02d}",
                content=f"Abstract content for TCS paper number {i}.",
                published="2026-12-12",
            )
            for i in range(1, count + 1)
        ]

    def test_packs_23_items_into_3_calls_of_10_10_3(self) -> None:
        import json

        translator = self._translator()
        call_sizes: list[int] = []

        def create(**kwargs):
            user_msg = kwargs["messages"][1]["content"]
            parts = user_msg.split("\n\n---\n\n")
            call_sizes.append(len(parts))
            payload = {
                "batch_overview": "本批理論計算機論文彙整。",
                "items": [
                    {
                        "index": pos,
                        "title_zh": f"論文標題 {pos}",
                        "category": "論文",
                        "summary": f"這是第 {pos} 篇理論計算機科學論文的核心摘要。",
                    }
                    for pos in range(1, len(parts) + 1)
                ],
            }
            return _response(json.dumps(payload, ensure_ascii=False))

        translator.client.chat.completions.create = MagicMock(side_effect=create)
        handed: list[int] = []
        digests = translator.digest_batch(
            self._items(23),
            batch_size=10,
            on_digest=lambda idx, d: handed.append(idx),
        )

        self.assertEqual(len(digests), 23)
        self.assertEqual(sorted(call_sizes, reverse=True), [10, 10, 3])
        self.assertEqual(sorted(handed), list(range(23)))
        self.assertTrue(all(d.mode == "batch_summary" and not d.failed for d in digests))
        self.assertIn("【論文】論文標題 1", digests[0].translation)

    def test_retries_only_missing_items_from_partial_batch(self) -> None:
        import json

        translator = self._translator(workers=1)
        call_sizes: list[int] = []

        def create(**kwargs):
            user_msg = kwargs["messages"][1]["content"]
            parts = user_msg.split("\n\n---\n\n")
            call_sizes.append(len(parts))
            if len(call_sizes) == 1:
                # Deliberately omit item 3 out of 4
                returned = [1, 2, 4]
            else:
                returned = list(range(1, len(parts) + 1))
            payload = {
                "batch_overview": "批次總覽",
                "items": [
                    {
                        "index": pos,
                        "title_zh": f"中文標題 {pos}",
                        "category": "論文",
                        "summary": f"這是第 {pos} 篇論文的精要中文摘要。",
                    }
                    for pos in returned
                ],
            }
            return _response(json.dumps(payload, ensure_ascii=False))

        translator.client.chat.completions.create = MagicMock(side_effect=create)
        digests = translator.digest_batch(self._items(4), batch_size=10)

        self.assertEqual(call_sizes, [4, 1])
        self.assertTrue(all(not d.failed for d in digests))

    def test_truncated_batch_splits_in_half_and_recovers(self) -> None:
        import json

        translator = self._translator(workers=1)
        calls = 0

        def create(**kwargs):
            nonlocal calls
            calls += 1
            parts = kwargs["messages"][1]["content"].split("\n\n---\n\n")
            if calls == 1:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="length",
                            message=SimpleNamespace(content='{"batch_overview": "cut'),
                        )
                    ]
                )
            payload = {
                "batch_overview": "半批總覽",
                "items": [
                    {
                        "index": pos,
                        "title_zh": f"標題 {pos}",
                        "category": "公告",
                        "summary": f"這是第 {pos} 筆回復後的中文摘要內容。",
                    }
                    for pos in range(1, len(parts) + 1)
                ],
            }
            return _response(json.dumps(payload, ensure_ascii=False))

        translator.client.chat.completions.create = MagicMock(side_effect=create)
        digests = translator.digest_batch(self._items(4), batch_size=10)

        self.assertEqual(calls, 3)  # 1 truncated (4) -> 2 halves (2 + 2)
        self.assertTrue(all(not d.failed for d in digests))


class RetryPolicyTest(unittest.TestCase):
    def _translator(self, **kwargs) -> Translator:
        return Translator(
            api_key=_TEST_AUTH_VALUE,
            model="glm-5.3",
            target_language="Chinese (Traditional)",
            **kwargs,
        )

    def test_rate_limit_is_retried_then_succeeds(self) -> None:
        translator = self._translator(rate_limit_retries=1, rate_limit_base_sleep=1)
        create_mock = MagicMock(
            side_effect=[
                _rate_limit_error(),
                _response('{"summary":"摘要","translation":"翻譯"}'),
            ]
        )
        translator.client.chat.completions.create = create_mock

        with patch("translation.time.sleep") as sleep_mock:
            digests = translator.digest_texts(["source text"])

        self.assertEqual(digests[0].translation, "翻譯")
        self.assertEqual(create_mock.call_count, 2)
        sleep_mock.assert_called_once_with(1.0)

    def test_rate_limit_exhaustion_opens_skip_circuit(self) -> None:
        translator = self._translator(rate_limit_retries=0)
        create_mock = MagicMock(side_effect=_rate_limit_error())
        translator.client.chat.completions.create = create_mock

        with patch("translation.time.sleep"):
            first = translator.digest_texts(["source text"])
            second = translator.digest_texts(["source text"])

        self.assertEqual(first[0].summary, Translator.RATE_LIMITED)
        self.assertEqual(first[0].translation, Translator.RATE_LIMITED)
        # The circuit stays open: no further API calls are made.
        self.assertEqual(create_mock.call_count, 1)
        self.assertEqual(second[0].translation, Translator.RATE_LIMITED)

    def test_transient_server_errors_are_retried(self) -> None:
        translator = self._translator(transient_retries=1, transient_base_sleep=1)
        exc = Exception("boom")
        exc.status_code = 503
        create_mock = MagicMock(
            side_effect=[exc, _response('{"summary":"摘要","translation":"翻譯"}')]
        )
        translator.client.chat.completions.create = create_mock

        with patch("translation.time.sleep"):
            digests = translator.digest_texts(["source text"])

        self.assertEqual(digests[0].translation, "翻譯")
        self.assertEqual(create_mock.call_count, 2)

    def test_unsupported_response_format_falls_back_to_json_object(self) -> None:
        translator = self._translator()
        create_mock = MagicMock(
            side_effect=[
                _bad_request(
                    {
                        "error": {
                            "code": "unsupported",
                            "message": "json_schema not supported",
                        }
                    }
                ),
                _response('{"summary":"摘要","translation":"翻譯"}'),
            ]
        )
        translator.client.chat.completions.create = create_mock

        digests = translator.digest_texts(["source text"])

        self.assertEqual(digests[0].translation, "翻譯")
        self.assertEqual(create_mock.call_count, 2)
        self.assertEqual(
            create_mock.call_args_list[-1].kwargs["response_format"],
            {"type": "json_object"},
        )

    def test_effort_preserved_through_retry_and_all_format_fallbacks(self) -> None:
        translator = self._translator(reasoning_effort="max", transient_retries=1)
        transient = Exception("server error")
        transient.status_code = 503
        create_mock = MagicMock(side_effect=[
            transient,
            _bad_request({"error": {"param": "response_format", "message": "unsupported"}}),
            _bad_request({"error": {"message": "json_object response_format unsupported"}}),
            _response('{"summary":"摘要","translation":"翻譯"}'),
        ])
        translator.client.chat.completions.create = create_mock
        with patch("translation.time.sleep"):
            digests = translator.digest_texts(["source text"])
        self.assertEqual(digests[0].translation, "翻譯")
        calls = create_mock.call_args_list
        self.assertEqual(len(calls), 4)
        self.assertEqual([call.kwargs["reasoning_effort"] for call in calls], ["max"] * 4)
        self.assertEqual(calls[0].kwargs["response_format"]["type"], "json_schema")
        self.assertEqual(calls[1].kwargs["response_format"]["type"], "json_schema")
        self.assertEqual(calls[2].kwargs["response_format"], {"type": "json_object"})
        self.assertNotIn("response_format", calls[3].kwargs)

    def test_unrelated_unsupported_errors_do_not_degrade_format(self) -> None:
        for error in (
            {"code": "unsupported", "message": "reasoning_effort max unsupported"},
            {"code": "unsupported", "param": "reasoning_effort", "message": "unsupported"},
            {"param": "reasoning_effort", "message": "unsupported with response_format json_schema"},
            {"code": "unsupported", "param": "model", "message": "unsupported"},
            {"code": "unsupported", "message": "unsupported parameter"},
        ):
            with self.subTest(error=error):
                translator = self._translator(reasoning_effort="max")
                exc = _bad_request({"error": error})
                create_mock = MagicMock(side_effect=exc)
                translator.client.chat.completions.create = create_mock
                with self.assertRaises(BadRequestError):
                    translator._chat_with_format_fallback(
                        messages=[{"role": "user", "content": "text"}],
                        formats=(translator._response_format(), {"type": "json_object"}, None),
                    )
                self.assertEqual(create_mock.call_count, 1)
                self.assertEqual(create_mock.call_args.kwargs["reasoning_effort"], "max")

    def test_content_filter_marks_unsplittable_chunk(self) -> None:
        translator = self._translator()
        create_mock = MagicMock(
            side_effect=_bad_request(
                {"error": {"code": "content_filter", "message": "ResponsibleAIPolicyViolation"}}
            )
        )
        translator.client.chat.completions.create = create_mock

        digests = translator.digest_texts(["too short to split"])

        self.assertEqual(digests[0].summary, Translator.FILTERED)
        self.assertEqual(digests[0].translation, Translator.FILTERED)


class ProviderOutageTest(unittest.TestCase):
    GOOD = '{"summary":"摘要","translation":"翻譯"}'

    def setUp(self) -> None:
        self.now = 0.0  # a clock that only sleeping moves

        def sleep(seconds: float) -> None:
            self.now += seconds

        for name, fake in (("monotonic", lambda: self.now), ("sleep", sleep)):
            patcher = patch(f"translation.time.{name}", side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _translator(self, outcomes, **kwargs) -> Translator:
        """Requests end as ``outcomes`` one after another, then like the last."""
        translator = Translator(
            api_key=_TEST_AUTH_VALUE,
            model="glm-5.3",
            target_language="Chinese (Traditional)",
            workers=1,
            transient_retries=2,
            **kwargs,
        )
        answers = iter(outcomes)

        def create(**_):
            outcome = next(answers, outcomes[-1])
            if isinstance(outcome, Exception):
                raise outcome
            return _response(outcome)

        translator.client.chat.completions.create = MagicMock(side_effect=create)
        return translator

    @staticmethod
    def _down(status: int = 401) -> Exception:
        exc = Exception(
            f"Error code: {status} - OpenAI account pool has no usable account credential"
        )
        exc.status_code = status
        return exc

    def test_provider_down_for_everyone_is_waited_out(self) -> None:
        # 2026-10-17: the gateway's account pool was empty; 58 of 59 posts
        # failed within one second and waited a day.
        translator = self._translator([self._down()] * 6 + [self.GOOD])

        (digest,) = translator.digest_texts(["source text"])

        self.assertEqual(digest.translation, "翻譯")
        self.assertEqual(translator.client.chat.completions.create.call_count, 7)

    def test_outage_wait_has_a_budget_spent_once_per_run(self) -> None:
        translator = self._translator([self._down()], outage_budget=60)

        digests = translator.digest_texts(["the longer source text", "short text"])

        self.assertTrue(all(d.failed for d in digests))
        # Waits 5+10+20+30 s over five requests for the first text, then the
        # second one gets a single request.
        self.assertEqual(translator.client.chat.completions.create.call_count, 6)
        self.assertEqual(self.now, 65)

    def test_requests_that_hang_before_failing_get_no_outage_repeats(self) -> None:
        translator = self._translator([self.GOOD])

        def create(**_):
            self.now += 600  # the client's read timeout
            raise self._down(504)

        translator.client.chat.completions.create = MagicMock(side_effect=create)

        (digest,) = translator.digest_texts(["source text"])

        self.assertTrue(digest.failed)
        self.assertEqual(translator.client.chat.completions.create.call_count, 3)

    def test_slow_401_is_repeated_only_inside_the_outage_window(self) -> None:
        translator = self._translator([self.GOOD])

        def create(**_):
            self.now += 600
            raise self._down(401)

        translator.client.chat.completions.create = MagicMock(side_effect=create)

        (digest,) = translator.digest_texts(["source text"])

        self.assertTrue(digest.failed)
        # Asked once more: 300 s window + one 600 s request beyond the old single request.
        self.assertEqual(translator.client.chat.completions.create.call_count, 2)
        self.assertLessEqual(self.now - 600, 300 + 600 + 5)

    def test_401_while_others_get_through_is_not_repeated(self) -> None:
        translator = self._translator([self.GOOD])

        def create(**_):
            translator._successes += 1
            raise self._down(401)

        translator.client.chat.completions.create = MagicMock(side_effect=create)

        (digest,) = translator.digest_texts(["source text"])

        self.assertTrue(digest.failed)
        self.assertEqual(translator.client.chat.completions.create.call_count, 1)

    def test_outage_window_opens_once_per_run(self) -> None:
        # Each request fails eleven times before it gets through: the first
        # is waited for inside the window, the second only until it closes.
        flaky = [self._down(503)] * 11 + [self.GOOD]
        translator = self._translator(flaky * 2)

        digests = translator.digest_texts(["the longer source text", "short"])

        self.assertEqual([d.failed for d in digests], [False, True])
        self.assertEqual(translator.client.chat.completions.create.call_count, 16)
        self.assertEqual(self.now, 310)  # old code: 30 s, both posts held

    def test_a_success_after_the_budget_ran_out_restores_retries(self) -> None:
        # The budget runs out while no request succeeds; one then succeeds
        # and the next failing request gets its retries again.
        translator = self._translator(
            [self._down()] * 5 + [self.GOOD, self._down(503), self.GOOD], outage_budget=60
        )

        digests = translator.digest_texts(["the longer source text", "short", "x"])

        self.assertEqual(
            [d.failed for d in digests], [True, False, False]
        )
        self.assertFalse(translator._outage_spent)

    def test_request_failing_while_others_get_through_gets_only_its_retries(self) -> None:
        translator = self._translator([self.GOOD])

        def create(**_):
            translator._successes += 1  # another worker's request succeeded meanwhile
            raise self._down(503)

        translator.client.chat.completions.create = MagicMock(side_effect=create)

        (digest,) = translator.digest_texts(["source text"])

        self.assertTrue(digest.failed)
        self.assertEqual(translator.client.chat.completions.create.call_count, 3)


class UsageAndHandoverTest(unittest.TestCase):
    def _translator(self, **kwargs) -> Translator:
        return Translator(
            api_key=_TEST_AUTH_VALUE,
            model="glm-5.3",
            target_language="Chinese (Traditional)",
            **kwargs,
        )

    def test_usage_is_summed_over_responses(self) -> None:
        translator = self._translator()
        reported = _response('{"summary":"摘要","translation":"翻譯"}')
        reported.usage = SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=40,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=10),
            prompt_tokens_details=SimpleNamespace(cached_tokens=64),
        )
        unreported = _response('{"summary":"摘要","translation":"翻譯"}')  # usage is optional
        translator.client.chat.completions.create = MagicMock(
            side_effect=[reported, unreported]
        )

        translator.digest_texts(["one text", "two"])

        self.assertEqual(
            translator.usage,
            Usage(
                responses=2,
                prompt_tokens=100,
                completion_tokens=40,
                reasoning_tokens=10,
                cached_tokens=64,
            ),
        )

    def test_each_digest_is_handed_over_as_soon_as_it_is_done(self) -> None:
        translator = self._translator(workers=2)
        translator.client.chat.completions.create = MagicMock(
            side_effect=lambda **kwargs: _response(
                '{"summary":"摘要","translation":"譯 %s"}' % kwargs["messages"][1]["content"]
            )
        )
        handed: list[tuple[int, str]] = []
        texts = ["aa", "b", "cccc"]

        digests = translator.digest_texts(
            texts, on_digest=lambda index, digest: handed.append((index, digest.translation))
        )

        self.assertEqual(sorted(handed), [(i, d.translation) for i, d in enumerate(digests)])


class ParallelDigestTest(unittest.TestCase):
    def test_all_texts_are_processed_in_order(self) -> None:
        translator = Translator(
            api_key=_TEST_AUTH_VALUE,
            model="glm-5.3",
            target_language="Chinese (Traditional)",
            workers=3,
        )
        create_mock = MagicMock(
            side_effect=lambda **kwargs: _response(
                '{"summary":"摘要","translation":"翻譯 %d"}'
                % len(kwargs["messages"][1]["content"])
            )
        )
        translator.client.chat.completions.create = create_mock

        texts = [f"source text {i}" for i in range(5)]
        digests = translator.digest_texts(texts)

        self.assertEqual([d.translation for d in digests], ["翻譯 13"] * 5)

    def test_longest_text_starts_first_and_results_keep_input_order(self) -> None:
        translator = Translator(
            api_key=_TEST_AUTH_VALUE,
            model="glm-5.3",
            target_language="Chinese (Traditional)",
            workers=1,  # one worker: requests start in submission order
        )
        started: list[str] = []

        def create(**kwargs):
            text = kwargs["messages"][1]["content"]
            started.append(text)
            return _response('{"summary":"摘要","translation":"譯 %s"}' % text)

        translator.client.chat.completions.create = MagicMock(side_effect=create)
        texts = ["bb", "dddd", "a", "ccc"]

        digests = translator.digest_texts(texts)

        self.assertEqual(started, ["dddd", "ccc", "bb", "a"])
        self.assertEqual([d.translation for d in digests], [f"譯 {t}" for t in texts])


if __name__ == "__main__":
    unittest.main()
