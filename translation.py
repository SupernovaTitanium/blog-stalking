"""LLM digest generation over any OpenAI-compatible chat-completions API.

Articles are routed uniformly by body length (no whitelist):
- Short articles (``< long_article_chars``, default 8,000 chars): summary +
  full translation in one request per article.
- Long articles (``>= long_article_chars``): structured deep summary in the
  target language (without full-text translation); extra-long articles
  (``> long_section_chars``, default 15,000 chars) are split into sections,
  extracted in parallel under a shared concurrency cap, and synthesized.
- Aggregator batch sources (e.g. Theory of Computing Report): packed into
  batches of ``batch_size`` (default 10) articles per LLM request.
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from loguru import logger
from openai import BadRequestError, OpenAI


REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
LONG_ARTICLE_THRESHOLD_CHARS = 8000
LONG_ARTICLE_SECTION_CHARS = 15000
DEFAULT_BATCH_SIZE = 10
BATCH_ITEM_MAX_CHARS = 3500


class ContentFilterTriggeredError(Exception):
    """Raised when the model returns a content-filtered response."""


class RateLimitExhaustedError(Exception):
    """Raised after provider rate-limit retries have been exhausted."""


class OutputTruncatedError(Exception):
    """Raised when the model stopped because it hit the max_tokens cap."""


def looks_like_target_language(text: str | None, target_language: str | None) -> bool:
    """Sanity check that LLM output actually matches the target language.

    Only Chinese targets get a heuristic (counting CJK vs. Latin characters);
    every other target language is accepted as-is. Short strings are accepted
    because they may legitimately be mostly symbols or math.
    """
    if not text:
        return False
    target = (target_language or "").lower()
    if "chinese" not in target and "中文" not in target:
        return True
    stripped = text.strip()
    if len(stripped) <= 24:
        return True
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", stripped))
    latin_count = len(re.findall(r"[A-Za-z]", stripped))
    return cjk_count >= 4 or (cjk_count >= 2 and latin_count <= cjk_count * 4)


def has_translatable_prose(text: str | None) -> bool:
    """Whether a source text contains words a translation could change.

    Posts whose whole body is a hash, a number, or a URL have nothing to
    translate; the model can only echo them, so a translation without
    target-language characters is the correct output, not a failure.
    """
    without_urls = re.sub(r"\S+://\S+", " ", text or "")
    return re.search(r"(?<![A-Za-z0-9])[A-Za-z]{2,}(?![A-Za-z0-9])", without_urls) is not None


# Markers that a later retry could still turn into a real translation.
# Permanent outcomes (content filter, truncation that cannot be split further)
# are delivered with their marker instead, so they cannot block a run forever.
_RETRYABLE_MARKERS = ("[Translation error", "[Translation skipped: rate limited")


@dataclass
class PostDigest:
    summary: str
    translation: str
    mode: str = "full"  # "full" | "deep_summary" | "batch_summary"

    @property
    def failed(self) -> bool:
        return any(marker in self.translation for marker in _RETRYABLE_MARKERS)


@dataclass(frozen=True)
class BatchItem:
    """One article packed into a multi-article aggregator batch request."""

    title: str
    url: str
    content: str
    published: str = ""


@dataclass
class Usage:
    """What the provider reported for the responses of one run."""

    responses: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0  # includes reasoning_tokens
    reasoning_tokens: int = 0
    cached_tokens: int = 0  # part of prompt_tokens


class Translator:
    INVALID_RESPONSE = "[Translation error: invalid structured response]"
    RATE_LIMITED = "[Translation skipped: rate limited]"
    FILTERED = "[Translation skipped: blocked by content filter]"
    TRUNCATED = "[Translation skipped: output truncated by max_tokens]"
    SUMMARY_MAX_CHARS = 200
    OUTAGE_POLL_SECONDS = 30.0

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        target_language: str,
        base_url: str | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        chunk_chars: int = -1,
        workers: int = 4,
        long_article_chars: int = LONG_ARTICLE_THRESHOLD_CHARS,
        long_section_chars: int = LONG_ARTICLE_SECTION_CHARS,
        long_section_workers: int | None = None,
        rate_limit_retries: int = 4,
        rate_limit_base_sleep: float = 65.0,
        transient_retries: int = 2,
        transient_base_sleep: float = 5.0,
        outage_budget: float = 300.0,
    ):
        if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(
                f"Invalid reasoning_effort: {reasoning_effort!r}; "
                f"choose from {', '.join(REASONING_EFFORTS)}"
            )
        self.reasoning_effort = reasoning_effort
        self.client = OpenAI(
            api_key=(api_key or "").strip(),
            base_url=(base_url or "").strip() or None,
        )
        self.model = model
        self.target_language = target_language
        # Output cap for the request. Aggregators like OpenRouter price
        # requests against the model's maximum when max_tokens is unset and
        # reject (402) when that exceeds the key's credit budget.
        self.max_tokens = int(max_tokens) if max_tokens else None
        # >0: split short-article full translation at this size; <=0: one request.
        self.chunk_chars = int(chunk_chars)
        self.workers = max(1, int(workers))
        # Uniform threshold (no whitelist): >= this length uses structured deep summary.
        self.long_article_chars = int(long_article_chars)
        self.long_section_chars = (
            max(1000, int(long_section_chars)) if int(long_section_chars) > 0 else 0
        )
        default_sec_workers = min(self.workers, 2)
        self.long_section_workers = max(
            1,
            min(
                self.workers,
                int(long_section_workers)
                if long_section_workers is not None
                else default_sec_workers,
            ),
        )
        self.rate_limit_retries = max(0, int(rate_limit_retries))
        self.rate_limit_base_sleep = max(1.0, float(rate_limit_base_sleep))
        self.transient_retries = max(0, int(transient_retries))
        self.transient_base_sleep = max(0.5, float(transient_base_sleep))
        # How long a run keeps asking a provider that answers nobody.
        self.outage_budget = max(0.0, float(outage_budget))
        self._max_filter_depth = 3
        self._rate_limit_exhausted = False
        self.usage = Usage()
        self._lock = threading.Lock()  # guards usage and the two fields below
        self._request_semaphore = threading.Semaphore(self.workers)
        self._successes = 0
        self._outage_spent = False
        self._outage_ends: float | None = None  # monotonic time; set once per run

    def is_long_article(self, text: str | None) -> bool:
        return self.long_article_chars > 0 and len(text or "") >= self.long_article_chars

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def digest_texts(
        self,
        texts: Sequence[str],
        on_digest: Callable[[int, PostDigest], None] | None = None,
    ) -> list[PostDigest]:
        """Digest every text in parallel (full translation <8k, deep summary >=8k).

        ``on_digest(index, digest)`` runs in a worker thread as soon as the
        text at ``index`` is done, so a caller can keep what has been paid
        for even if the run does not live to see the returned list.
        """
        if not texts:
            return []

        def digest(index: int) -> PostDigest:
            result = self._digest_text(texts[index])
            if on_digest is not None:
                on_digest(index, result)
            return result

        workers = min(self.workers, len(texts))
        # Longest first: a request takes time in proportion to its article,
        # so the pool should finish on short ones instead of leaving every
        # other worker idle while the last one translates a giant.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]), reverse=True)
        digests: list[PostDigest | None] = [None] * len(texts)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for index, result in zip(order, pool.map(digest, order)):
                digests[index] = result
        return digests

    def digest_batch(
        self,
        items: Sequence[BatchItem],
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        on_digest: Callable[[int, PostDigest], None] | None = None,
    ) -> list[PostDigest]:
        """Summarize aggregator items packed into groups of ``batch_size`` per LLM call."""
        if not items:
            return []

        size = max(1, int(batch_size))
        indexed = list(enumerate(items))
        chunks = [indexed[i : i + size] for i in range(0, len(indexed), size)]
        results: list[PostDigest | None] = [None] * len(items)

        def run_chunk(chunk: list[tuple[int, BatchItem]]) -> dict[int, PostDigest]:
            chunk_map = self._digest_batch_chunk(chunk)
            if on_digest is not None:
                for idx, digest in chunk_map.items():
                    on_digest(idx, digest)
            return chunk_map

        workers = min(self.workers, len(chunks))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for chunk_map in pool.map(run_chunk, chunks):
                for idx, digest in chunk_map.items():
                    results[idx] = digest

        return [
            d if d is not None else PostDigest(self.INVALID_RESPONSE, self.INVALID_RESPONSE, mode="batch_summary")
            for d in results
        ]

    # ------------------------------------------------------------------
    # Per-article pipeline
    # ------------------------------------------------------------------

    def _digest_text(self, text: str) -> PostDigest:
        if not text:
            return PostDigest(summary="", translation="", mode="full")
        if self._rate_limit_exhausted:
            mode = "deep_summary" if self.is_long_article(text) else "full"
            return PostDigest(summary=self.RATE_LIMITED, translation=self.RATE_LIMITED, mode=mode)
        if self.is_long_article(text):
            return self._digest_long_text(text)

        chunks = self._chunk_text(text) if self.chunk_chars > 0 else [text]
        summary = ""
        parts: list[str] = []
        for index, chunk in enumerate(chunks):
            chunk_summary, chunk_translation = self._digest_chunk(chunk)
            if index == 0:
                summary = chunk_summary
            parts.append(chunk_translation)

        translation = "\n\n".join(part for part in parts if part).strip()
        if not looks_like_target_language(summary, self.target_language):
            # Salvage a summary from a good translation instead of shipping
            # an error marker next to readable text.
            salvaged = self._first_chars(translation, self.SUMMARY_MAX_CHARS)
            summary = salvaged or summary
        return PostDigest(summary=summary, translation=translation, mode="full")

    def _digest_long_text(self, text: str) -> PostDigest:
        """Produce a structured deep summary for long articles (>=8,000 chars).

        Extra-long articles exceeding ``long_section_chars`` are split at
        paragraph boundaries, extracted in parallel (capped by
        ``long_section_workers`` and the shared request semaphore), then
        synthesized into one unified structured deep summary.
        """
        if self.long_section_chars > 0 and len(text) > self.long_section_chars:
            sections = self._chunk_text(text, max_chars=self.long_section_chars)
            if len(sections) > 1:
                return self._digest_long_sections(sections, original_chars=len(text))
        return self._summarize_long_single(text)

    def _summarize_long_single(self, text: str) -> PostDigest:
        prompt = (
            f"你是專業技術與學術研究編輯。使用者提供的是一篇較長的文章（約 {len(text)} 字元）。\n"
            f"請以 {self.target_language} 產出**結構化深度精要摘要**（不需逐句全文翻譯，"
            "但必須忠實保留核心論點、方法步驟、重要數學符號／LaTeX、具體數據、關鍵架構或實驗結論，不可杜撰）：\n"
            f"1. summary：不超過 {self.SUMMARY_MAX_CHARS} 字的一段核心概覽，供快速瀏覽。\n"
            "2. core_thesis：2–4 句說明文章要解決的核心問題、主要論點或關鍵貢獻。\n"
            "3. key_points：4–8 條精煉要點陣列，涵蓋文章各主要段落的論據、機制與關鍵發現。\n"
            "4. technical_details：統整重要的數學推導、演算法／系統設計、實驗數據或具體案例（若無則簡要說明背景脈絡）。\n"
            "5. takeaways：2–4 條主要結論、限制條件或值得關注的啟示。\n"
            "請維持數學符號、LaTeX、URL 與專有名詞原樣，必須輸出嚴格符合格式的 JSON 物件。"
        )
        try:
            content, finish_reason = self._chat_with_format_fallback(
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": text},
                ],
                formats=(self._deep_summary_response_format(), {"type": "json_object"}, None),
            )
            if finish_reason == "length":
                raise OutputTruncatedError(
                    f"Model stopped at max_tokens={self.max_tokens}"
                )
            if finish_reason == "content_filter" or not content:
                raise ContentFilterTriggeredError(
                    f"Model returned finish_reason={finish_reason!r}"
                )
            summary, deep_summary = self._parse_deep_summary(content, source=text)
            return PostDigest(summary=summary, translation=deep_summary, mode="deep_summary")
        except ContentFilterTriggeredError:
            parts = self._split_for_filter(text)
            if len(parts) > 1:
                return self._digest_long_sections(parts, original_chars=len(text))
            return PostDigest(summary=self.FILTERED, translation=self.FILTERED, mode="deep_summary")
        except OutputTruncatedError:
            parts = self._split_for_filter(text)
            if len(parts) > 1:
                return self._digest_long_sections(parts, original_chars=len(text))
            return PostDigest(summary=self.TRUNCATED, translation=self.TRUNCATED, mode="deep_summary")
        except RateLimitExhaustedError:
            logger.warning(
                "Long-article digest skipped because provider rate limit was exhausted; "
                "further requests this run will be skipped too."
            )
            self._rate_limit_exhausted = True
            return PostDigest(
                summary=self.RATE_LIMITED, translation=self.RATE_LIMITED, mode="deep_summary"
            )
        except Exception as exc:
            logger.exception("Long-article digest request failed")
            marker = f"[Translation error: {exc}]"
            return PostDigest(summary=marker, translation=marker, mode="deep_summary")

    def _digest_long_sections(
        self, sections: list[str], *, original_chars: int
    ) -> PostDigest:
        total = len(sections)
        section_workers = min(self.long_section_workers, total)

        def extract(idx: int) -> tuple[str, str | None]:
            return self._extract_section_notes(sections[idx], idx + 1, total)

        if section_workers > 1:
            with ThreadPoolExecutor(max_workers=section_workers) as pool:
                section_results = list(pool.map(extract, range(total)))
        else:
            section_results = [extract(i) for i in range(total)]

        for _, err in section_results:
            if err and any(marker in err for marker in _RETRYABLE_MARKERS):
                return PostDigest(summary=err, translation=err, mode="deep_summary")

        usable_notes = [
            f"=== 第 {i + 1}/{total} 段要點 ===\n{note}"
            for i, (note, err) in enumerate(section_results)
            if note and not err
        ]
        if not usable_notes:
            fallback = next((err for _, err in section_results if err), self.INVALID_RESPONSE)
            return PostDigest(summary=fallback, translation=fallback, mode="deep_summary")

        skipped_count = sum(1 for _, err in section_results if err)
        combined = "\n\n".join(usable_notes)
        if skipped_count:
            combined += f"\n\n（註：原文共有 {skipped_count} 個片段因安全過濾或輸出截斷略過。）"
        return self._synthesize_deep_summary(
            combined, total_sections=total, original_chars=original_chars
        )

    def _extract_section_notes(
        self, section: str, index: int, total: int, *, _depth: int = 0
    ) -> tuple[str, str | None]:
        if self._rate_limit_exhausted:
            return "", self.RATE_LIMITED
        prompt = (
            f"你是專業技術編輯。這是某篇長文的第 {index}/{total} 段內容。"
            f"請以 {self.target_language} 抽取此段的高密度結構化要點（條列式，約 150–350 字），"
            "保留關鍵論點、核心方法、具體數據、數學符號／LaTeX、程式碼／模型名稱與結論，不加主觀評論。\n"
            '必須輸出 JSON 物件，格式為 {"section_notes": "..."}。'
        )
        try:
            content, finish_reason = self._chat_with_format_fallback(
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": section},
                ],
                formats=(self._section_notes_response_format(), {"type": "json_object"}, None),
            )
            if finish_reason == "length":
                raise OutputTruncatedError(
                    f"Model stopped at max_tokens={self.max_tokens}"
                )
            if finish_reason == "content_filter" or not content:
                raise ContentFilterTriggeredError(
                    f"Model returned finish_reason={finish_reason!r}"
                )
            notes = self._parse_section_notes(content, source=section)
            if notes == self.INVALID_RESPONSE:
                return "", self.INVALID_RESPONSE
            return notes, None
        except ContentFilterTriggeredError as exc:
            return self._split_and_retry_section(section, index, total, _depth, str(exc), self.FILTERED)
        except OutputTruncatedError as exc:
            return self._split_and_retry_section(section, index, total, _depth, str(exc), self.TRUNCATED)
        except RateLimitExhaustedError:
            self._rate_limit_exhausted = True
            return "", self.RATE_LIMITED
        except Exception as exc:
            logger.exception("Section extraction failed")
            return "", f"[Translation error: {exc}]"

    def _split_and_retry_section(
        self,
        section: str,
        index: int,
        total: int,
        depth: int,
        reason: str,
        fallback: str,
    ) -> tuple[str, str | None]:
        can_retry = depth < self._max_filter_depth and len(section) > 200
        parts = self._split_for_filter(section) if can_retry else []
        if len(parts) <= 1:
            logger.warning(
                "Long section {}/{} could not be extracted (depth={}, chars={}): {}",
                index,
                total,
                depth,
                len(section),
                reason[:180],
            )
            return "", fallback
        merged: list[str] = []
        for part in parts:
            note, err = self._extract_section_notes(part, index, total, _depth=depth + 1)
            if err and any(marker in err for marker in _RETRYABLE_MARKERS):
                return "", err
            if note:
                merged.append(note)
        if not merged:
            return "", fallback
        return "\n".join(merged), None

    def _synthesize_deep_summary(
        self, combined_notes: str, *, total_sections: int, original_chars: int
    ) -> PostDigest:
        if self._rate_limit_exhausted:
            return PostDigest(
                summary=self.RATE_LIMITED, translation=self.RATE_LIMITED, mode="deep_summary"
            )
        prompt = (
            f"你是專業技術與學術研究編輯。以下是一篇約 {original_chars:,} 字元長文拆成 {total_sections} 段後抽取的要點。\n"
            f"請將所有段落要點整合去重，以 {self.target_language} 產出一份連貫、完整、高密度的**結構化深度精要摘要**：\n"
            f"1. summary：不超過 {self.SUMMARY_MAX_CHARS} 字的一段核心概覽。\n"
            "2. core_thesis：2–4 句說明全文核心問題、主要論點或關鍵貢獻。\n"
            "3. key_points：5–9 條結構化要點陣列，按邏輯脈絡涵蓋全文重點。\n"
            "4. technical_details：彙整關鍵數學推導、架構、實驗數據或實務案例。\n"
            "5. takeaways：2–4 條主要結論、限制條件或啟示。\n"
            "請維持數學符號、LaTeX、URL 與專有名詞原樣，不可杜撰未出現的資訊，必須輸出嚴格符合格式的 JSON 物件。"
        )
        try:
            content, finish_reason = self._chat_with_format_fallback(
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": combined_notes},
                ],
                formats=(self._deep_summary_response_format(), {"type": "json_object"}, None),
            )
            if finish_reason == "length":
                return PostDigest(
                    summary=self.TRUNCATED, translation=self.TRUNCATED, mode="deep_summary"
                )
            if finish_reason == "content_filter" or not content:
                return PostDigest(
                    summary=self.FILTERED, translation=self.FILTERED, mode="deep_summary"
                )
            summary, deep_summary = self._parse_deep_summary(content, source=combined_notes)
            return PostDigest(summary=summary, translation=deep_summary, mode="deep_summary")
        except RateLimitExhaustedError:
            self._rate_limit_exhausted = True
            return PostDigest(
                summary=self.RATE_LIMITED, translation=self.RATE_LIMITED, mode="deep_summary"
            )
        except Exception as exc:
            logger.exception("Long-article synthesis failed")
            marker = f"[Translation error: {exc}]"
            return PostDigest(summary=marker, translation=marker, mode="deep_summary")

    # ------------------------------------------------------------------
    # Aggregator batch pipeline (e.g. Theory of Computing Report)
    # ------------------------------------------------------------------

    @staticmethod
    def _truncate_batch_excerpt(text: str, cap: int = BATCH_ITEM_MAX_CHARS) -> str:
        text = (text or "").strip()
        if cap <= 0 or len(text) <= cap:
            return text
        head = text[:cap]
        cut = max(head.rfind("\n\n"), head.rfind(". "), head.rfind("。"))
        if cut >= cap - 400:
            head = head[: cut + 1]
        return head.rstrip() + " ..."

    def _digest_batch_chunk(
        self, indexed_items: list[tuple[int, BatchItem]], *, _depth: int = 0
    ) -> dict[int, PostDigest]:
        if self._rate_limit_exhausted:
            return {
                idx: PostDigest(self.RATE_LIMITED, self.RATE_LIMITED, mode="batch_summary")
                for idx, _ in indexed_items
            }

        blocks: list[str] = []
        for pos, (_, item) in enumerate(indexed_items, 1):
            excerpt = self._truncate_batch_excerpt(item.content)
            meta_lines = [f"[{pos}]", f"標題: {item.title}"]
            if item.published:
                meta_lines.append(f"日期: {item.published}")
            if item.url:
                meta_lines.append(f"連結: {item.url}")
            meta_lines.append("內容:")
            meta_lines.append(excerpt or item.title)
            blocks.append("\n".join(meta_lines))
        user_payload = "\n\n---\n\n".join(blocks)

        count = len(indexed_items)
        prompt = (
            f"你是理論計算機科學與技術期刊編輯。使用者提供 {count} 篇來自聚合源的文章（編號 [1] 到 [{count}]）。\n"
            f"請一次為全部 {count} 篇產出 {self.target_language} 批次精要摘要：\n"
            "1. batch_overview：150 字內概括本批文章的主要焦點。\n"
            f"2. items：必須剛好包含編號 1 到 {count} 的每一篇（不可遺漏、不可合併編號），每筆含：\n"
            "   - index：對應輸入的整數編號（1 到 "
            f"{count}）。\n"
            "   - title_zh：簡潔精準的繁體中文標題（保留 ECCC 編號如 TR26-373、會議名稱與重要專有名詞）。\n"
            "   - category：簡短類別標籤（如「論文」「研討會」「徵稿」「職缺」「部落格」「公告」）。\n"
            "   - summary：2–4 句繁體中文精要摘要（約 60–180 字），涵蓋核心問題、方法／結果或重要時間地點，"
            "保留數學符號、LaTeX 與術語，不加主觀評論。\n"
            "必須輸出嚴格符合格式的 JSON 物件。"
        )

        try:
            content, finish_reason = self._chat_with_format_fallback(
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": user_payload},
                ],
                formats=(self._batch_response_format(), {"type": "json_object"}, None),
            )
            if finish_reason == "length":
                raise OutputTruncatedError(
                    f"Model stopped at max_tokens={self.max_tokens}"
                )
            if finish_reason == "content_filter" or not content:
                raise ContentFilterTriggeredError(
                    f"Model returned finish_reason={finish_reason!r}"
                )
            parsed_map, missing = self._parse_batch_response(content, indexed_items)
            if missing and len(missing) < len(indexed_items) and _depth == 0:
                logger.info(
                    "Batch digest missed {}/{} item(s); retrying missing subset only.",
                    len(missing),
                    len(indexed_items),
                )
                retry_map = self._digest_batch_chunk(missing, _depth=1)
                parsed_map.update(retry_map)
            for idx, _ in indexed_items:
                parsed_map.setdefault(
                    idx,
                    PostDigest(self.INVALID_RESPONSE, self.INVALID_RESPONSE, mode="batch_summary"),
                )
            return parsed_map
        except ContentFilterTriggeredError:
            if len(indexed_items) > 1:
                mid = len(indexed_items) // 2
                left = self._digest_batch_chunk(indexed_items[:mid], _depth=_depth + 1)
                right = self._digest_batch_chunk(indexed_items[mid:], _depth=_depth + 1)
                left.update(right)
                return left
            idx = indexed_items[0][0]
            return {idx: PostDigest(self.FILTERED, self.FILTERED, mode="batch_summary")}
        except OutputTruncatedError:
            if len(indexed_items) > 1:
                mid = len(indexed_items) // 2
                left = self._digest_batch_chunk(indexed_items[:mid], _depth=_depth + 1)
                right = self._digest_batch_chunk(indexed_items[mid:], _depth=_depth + 1)
                left.update(right)
                return left
            idx = indexed_items[0][0]
            return {idx: PostDigest(self.TRUNCATED, self.TRUNCATED, mode="batch_summary")}
        except RateLimitExhaustedError:
            logger.warning(
                "Batch digest skipped because provider rate limit was exhausted; "
                "further requests this run will be skipped too."
            )
            self._rate_limit_exhausted = True
            return {
                idx: PostDigest(self.RATE_LIMITED, self.RATE_LIMITED, mode="batch_summary")
                for idx, _ in indexed_items
            }
        except Exception as exc:
            logger.exception("Batch digest request failed")
            marker = f"[Translation error: {exc}]"
            return {
                idx: PostDigest(marker, marker, mode="batch_summary")
                for idx, _ in indexed_items
            }

    def _digest_chunk(self, chunk: str, *, _depth: int = 0) -> tuple[str, str]:
        prompt = (
            f"你是專業技術編輯。請對使用者提供的內容做兩件事：\n"
            f"1. translation：將內容完整翻譯成 {self.target_language}。"
            "這是全文翻譯，不是摘要，不可省略段落或關鍵資訊；"
            "請保留原始段落結構、數學符號、LaTeX、URL、Markdown 與程式碼區塊。\n"
            f"2. summary：以 {self.target_language} 寫出不超過 "
            f"{self.SUMMARY_MAX_CHARS} 字的摘要，保留核心概念、關鍵步驟與主要結論，"
            "不加主觀評論，維持數學符號、LaTeX、URL、程式碼區塊原樣。\n"
            '必須輸出 JSON 物件，格式為 {"summary": "...", "translation": "..."}。'
        )
        try:
            content, finish_reason = self._chat_with_format_fallback(
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": chunk},
                ],
                formats=(self._response_format(), {"type": "json_object"}, None),
            )
            if finish_reason == "length":
                raise OutputTruncatedError(
                    f"Model stopped at max_tokens={self.max_tokens}"
                )
            if finish_reason == "content_filter" or not content:
                raise ContentFilterTriggeredError(
                    f"Model returned finish_reason={finish_reason!r}"
                )
            return self._parse_digest(content, source=chunk)
        except ContentFilterTriggeredError as exc:
            return self._split_and_retry(chunk, _depth, str(exc), self.FILTERED)
        except OutputTruncatedError as exc:
            return self._split_and_retry(chunk, _depth, str(exc), self.TRUNCATED)
        except RateLimitExhaustedError:
            logger.warning(
                "Digest skipped because provider rate limit was exhausted; "
                "further requests this run will be skipped too."
            )
            self._rate_limit_exhausted = True
            return self.RATE_LIMITED, self.RATE_LIMITED
        except Exception as exc:
            logger.exception("Digest request failed")
            marker = f"[Translation error: {exc}]"
            return marker, marker

    # ------------------------------------------------------------------
    # Provider calls: retry policy + response-format fallback
    # ------------------------------------------------------------------

    def _chat_completion_content(
        self,
        *,
        messages: list[dict[str, str]],
        response_format: dict[str, Any] | None = None,
    ) -> tuple[str, str | None]:
        kwargs: dict[str, Any] = {"model": self.model, "messages": messages}
        if response_format is not None:
            kwargs["response_format"] = response_format
        if self.max_tokens:
            kwargs["max_tokens"] = self.max_tokens
        if self.reasoning_effort is not None:
            kwargs["reasoning_effort"] = self.reasoning_effort

        def request_once() -> tuple[str, str | None]:
            with self._request_semaphore:
                response = self.client.chat.completions.create(**kwargs)
            self._count_usage(response)
            choice = response.choices[0]
            return (choice.message.content or "").strip(), choice.finish_reason

        return self._with_provider_retries(request_once)

    def _count_usage(self, response: Any) -> None:
        usage = getattr(response, "usage", None)
        with self._lock:
            self.usage.responses += 1
            if usage is None:  # optional in the API; some compatible servers omit it
                return
            self.usage.prompt_tokens += usage.prompt_tokens or 0
            self.usage.completion_tokens += usage.completion_tokens or 0
            completion_details = getattr(usage, "completion_tokens_details", None)
            self.usage.reasoning_tokens += (
                getattr(completion_details, "reasoning_tokens", None) or 0
            )
            prompt_details = getattr(usage, "prompt_tokens_details", None)
            self.usage.cached_tokens += getattr(prompt_details, "cached_tokens", None) or 0

    def _with_provider_retries(self, operation):
        rate_attempts = 0
        failures = 0
        failing_since = 0.0
        with self._lock:  # a success after this is a request served while ours was not
            successes_then = self._successes
        while True:
            try:
                result = operation()
            except Exception as exc:
                if self._is_rate_limit_error(exc):
                    if rate_attempts >= self.rate_limit_retries:
                        raise RateLimitExhaustedError(
                            "Provider rate limit remained active after "
                            f"{rate_attempts + 1} request attempt(s): {exc}"
                        ) from exc
                    sleep_for = self._retry_after_seconds(exc, rate_attempts)
                    rate_attempts += 1
                    reason = "rate limited"
                elif self._is_unavailable_error(exc):
                    if failures == 0:
                        failing_since = time.monotonic()
                    failures += 1
                    # A 401 is worth repeating only as a sign of an outage.
                    free = 0 if getattr(exc, "status_code", None) == 401 else self.transient_retries
                    if not self._may_ask_again(failures, free, failing_since, successes_then):
                        raise
                    sleep_for = min(
                        self.transient_base_sleep * 2 ** (failures - 1),
                        self.OUTAGE_POLL_SECONDS,
                    )
                    reason = "transient error"
                else:
                    raise
                logger.warning(
                    "Provider call failed ({}), retrying in {:.1f}s.", reason, sleep_for
                )
                time.sleep(sleep_for)
            else:
                with self._lock:
                    self._successes += 1
                    self._outage_spent = False
                return result

    def _may_ask_again(
        self, failures: int, free: int, failing_since: float, successes_then: int
    ) -> bool:
        """Whether a request the provider failed to serve is worth repeating.

        A request gets ``free`` repeats (``transient_retries``; none after a
        401). Past those it is given up, unless no request of any worker has
        succeeded since this one was first sent: then the provider is down for
        everyone, failing the whole batch would hold every post for a day,
        and the request is repeated instead, inside one window of
        ``outage_budget`` seconds per run that opens at the first failure of
        the first request to wait this way. Once a request is turned away at
        the end of the window, requests fail on their first error until one
        succeeds again; after that they get their free repeats again, but
        the window does not reopen.

        So a run spends at most ``outage_budget`` plus one request's
        duration per worker more than plain retries would: a request that
        hangs is limited by the client's own timeout, and the window is
        counted from when its first failure came back.
        """
        with self._lock:  # one decision against one state; a success may land any time
            if self._outage_spent:
                return False
            if failures <= free:
                return True
            if self._successes != successes_then:
                return False  # others got through meanwhile: the trouble is this request
            if self._outage_ends is None:
                self._outage_ends = failing_since + self.outage_budget
            if time.monotonic() < self._outage_ends:
                return True
            self._outage_spent = True
        logger.warning(
            "Provider still unavailable at the end of this run's {:.0f}s outage "
            "window; requests now fail on their first error until one succeeds.",
            self.outage_budget,
        )
        return False

    def _is_unavailable_error(self, exc: Exception) -> bool:
        # 401 belongs here because of gateways that pool accounts: one with
        # no usable account at the moment answers every request with it.
        return self._is_transient_error(exc) or getattr(exc, "status_code", None) == 401

    def _is_rate_limit_error(self, exc: Exception) -> bool:
        status_code = getattr(exc, "status_code", None)
        if status_code == 429:
            return True
        response = getattr(exc, "response", None)
        if getattr(response, "status_code", None) == 429:
            return True
        text = str(exc).lower()
        return "too many requests" in text or "rate limit" in text

    def _is_transient_error(self, exc: Exception) -> bool:
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int) and 500 <= status_code < 600:
            return True
        response = getattr(exc, "response", None)
        response_status = getattr(response, "status_code", None)
        if isinstance(response_status, int) and 500 <= response_status < 600:
            return True
        text = str(exc).lower()
        return any(
            token in text
            for token in (
                "connection error",
                "timed out",
                "timeout",
                "temporarily unavailable",
                "server error",
                "bad gateway",
                "service unavailable",
                "overloaded",
            )
        )

    def _retry_after_seconds(self, exc: Exception, attempt: int) -> float:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        retry_after = None
        if headers is not None:
            retry_after = headers.get("retry-after") or headers.get("Retry-After")
        if retry_after:
            try:
                return max(1.0, float(retry_after))
            except ValueError:
                pass
        return self.rate_limit_base_sleep * (attempt + 1)

    def _is_content_filter_error(self, exc: Exception) -> bool:
        if not isinstance(exc, BadRequestError):
            return False
        try:
            data = exc.response.json() if exc.response else None
        except Exception:
            data = None

        if isinstance(data, dict):
            error = data.get("error") or {}
            code = (error.get("code") or "").lower()
            inner = error.get("innererror") or {}
            inner_code = (inner.get("code") or "").lower()
            if "content_filter" in code or "responsibleaipolicyviolation" in inner_code:
                return True
        return "content_filter" in str(exc).lower()

    def _is_response_format_error(self, exc: Exception) -> bool:
        if not isinstance(exc, BadRequestError):
            return False
        try:
            data = exc.response.json() if exc.response else None
        except Exception:
            data = None

        texts: list[str] = [str(exc)]
        if isinstance(data, dict):
            error = data.get("error") or {}
            texts.append(str(error.get("code") or ""))
            texts.append(str(error.get("message") or ""))
            texts.append(str(error.get("type") or ""))
            param = str(error.get("param") or "").lower()
            if param:
                return param == "response_format" or param.startswith("response_format.")

        haystack = " ".join(texts).lower()
        return "response_format" in haystack or "json_schema" in haystack

    def _chat_with_format_fallback(
        self,
        *,
        messages: list[dict[str, str]],
        formats: tuple[dict[str, Any] | None, ...],
    ):
        """Call the model, degrading the response format on unsupported errors.

        Content-filter rejections are converted to ContentFilterTriggeredError
        so callers apply their chunk-splitting recovery.
        """
        last_exc: Exception | None = None
        for index, response_format in enumerate(formats):
            try:
                return self._chat_completion_content(
                    messages=messages, response_format=response_format
                )
            except BadRequestError as exc:
                if self._is_content_filter_error(exc):
                    raise ContentFilterTriggeredError(str(exc)) from exc
                if self._is_response_format_error(exc) and index + 1 < len(formats):
                    logger.warning(
                        "Model {} rejected response_format {!r}; falling back.",
                        self.model,
                        response_format,
                    )
                    last_exc = exc
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------
    # Response parsing
    # ------------------------------------------------------------------

    def _parse_digest(self, raw: str, source: str | None = None) -> tuple[str, str]:
        raw = (raw or "").strip()
        if not raw:
            return self.INVALID_RESPONSE, self.INVALID_RESPONSE

        parsed: Any = None
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = self._extract_object_json(raw)

        summary = translation = ""
        if isinstance(parsed, dict):
            summary = parsed.get("summary") or ""
            translation = parsed.get("translation") or ""
            if not isinstance(summary, str):
                summary = ""
            if not isinstance(translation, str):
                translation = ""

        if not summary and not translation:
            logger.warning("Structured digest response parsing failed: {}", raw[:160])
            return self.INVALID_RESPONSE, self.INVALID_RESPONSE

        if summary and not looks_like_target_language(summary, self.target_language):
            summary = self.INVALID_RESPONSE
        if (
            translation
            and not looks_like_target_language(translation, self.target_language)
            and (source is None or has_translatable_prose(source))
        ):
            translation = self.INVALID_RESPONSE
        summary = self._clamp_summary(summary)
        return summary, translation

    def _clamp_summary(self, summary: str) -> str:
        summary = (summary or "").strip()
        if len(summary) > self.SUMMARY_MAX_CHARS:
            summary = summary[: self.SUMMARY_MAX_CHARS].rstrip()
        return summary

    def _extract_object_json(self, raw: str):
        match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if not match:
            return None
        try:
            return json.loads(match.group(0))
        except Exception:
            return None

    def _first_chars(self, text: str, limit: int) -> str:
        text = (text or "").strip()
        if not text or text.startswith("[Translation"):
            return ""
        flattened = " ".join(
            line.strip() for line in text.splitlines() if line.strip()
        ).strip()
        if not flattened or not looks_like_target_language(
            flattened, self.target_language
        ):
            return ""
        return self._clamp_summary(
            flattened[:limit].rstrip() + ("..." if len(flattened) > limit else "")
        )

    def _response_format(self) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "post_digest",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "translation": {"type": "string"},
                    },
                    "required": ["summary", "translation"],
                    "additionalProperties": False,
                },
            },
        }

    def _deep_summary_response_format(self) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "post_deep_summary",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "core_thesis": {"type": "string"},
                        "key_points": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "technical_details": {"type": "string"},
                        "takeaways": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": [
                        "summary",
                        "core_thesis",
                        "key_points",
                        "technical_details",
                        "takeaways",
                    ],
                    "additionalProperties": False,
                },
            },
        }

    def _section_notes_response_format(self) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "section_notes",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "section_notes": {"type": "string"},
                    },
                    "required": ["section_notes"],
                    "additionalProperties": False,
                },
            },
        }

    def _batch_response_format(self) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "batch_post_digest",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "batch_overview": {"type": "string"},
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "index": {"type": "integer"},
                                    "title_zh": {"type": "string"},
                                    "category": {"type": "string"},
                                    "summary": {"type": "string"},
                                },
                                "required": ["index", "title_zh", "category", "summary"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["batch_overview", "items"],
                    "additionalProperties": False,
                },
            },
        }

    def _parse_json_object(self, raw: str) -> dict[str, Any] | None:
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = self._extract_object_json(raw)
        return parsed if isinstance(parsed, dict) else None

    def _parse_section_notes(self, raw: str, source: str | None = None) -> str:
        parsed = self._parse_json_object(raw)
        notes = ""
        if parsed is not None:
            raw_notes = parsed.get("section_notes") or parsed.get("notes") or parsed.get("summary") or ""
            if isinstance(raw_notes, list):
                notes = "\n".join(str(x).strip() for x in raw_notes if str(x).strip())
            elif isinstance(raw_notes, str):
                notes = raw_notes.strip()
        if not notes:
            logger.warning("Structured section notes parsing failed: {}", (raw or "")[:160])
            return self.INVALID_RESPONSE
        if (
            not looks_like_target_language(notes, self.target_language)
            and (source is None or has_translatable_prose(source))
        ):
            return self.INVALID_RESPONSE
        return notes

    def _format_deep_summary(self, parsed: dict[str, Any]) -> str:
        sections: list[str] = []
        core = parsed.get("core_thesis")
        if isinstance(core, str) and core.strip():
            sections.append(f"【核心論點】\n{core.strip()}")

        raw_points = parsed.get("key_points")
        if isinstance(raw_points, list):
            points = [str(p).strip().lstrip("•-* ") for p in raw_points if str(p).strip()]
            if points:
                sections.append("【關鍵要點】\n" + "\n".join(f"• {p}" for p in points))
        elif isinstance(raw_points, str) and raw_points.strip():
            sections.append(f"【關鍵要點】\n{raw_points.strip()}")

        details = parsed.get("technical_details")
        if isinstance(details, str) and details.strip():
            sections.append(f"【技術細節與證據】\n{details.strip()}")

        raw_takeaways = parsed.get("takeaways")
        if isinstance(raw_takeaways, list):
            takeaways = [str(t).strip().lstrip("•-* ") for t in raw_takeaways if str(t).strip()]
            if takeaways:
                sections.append("【結論與啟示】\n" + "\n".join(f"• {t}" for t in takeaways))
        elif isinstance(raw_takeaways, str) and raw_takeaways.strip():
            sections.append(f"【結論與啟示】\n{raw_takeaways.strip()}")

        if not sections:
            fallback = parsed.get("deep_summary") or parsed.get("translation") or ""
            if isinstance(fallback, str) and fallback.strip():
                return fallback.strip()
        return "\n\n".join(sections).strip()

    def _parse_deep_summary(self, raw: str, source: str | None = None) -> tuple[str, str]:
        parsed = self._parse_json_object(raw)
        if parsed is None:
            logger.warning("Structured deep summary parsing failed: {}", (raw or "")[:160])
            return self.INVALID_RESPONSE, self.INVALID_RESPONSE

        summary = parsed.get("summary") or ""
        if not isinstance(summary, str):
            summary = ""
        deep_summary = self._format_deep_summary(parsed)

        if not summary and not deep_summary:
            logger.warning("Structured deep summary missing fields: {}", (raw or "")[:160])
            return self.INVALID_RESPONSE, self.INVALID_RESPONSE

        if summary and not looks_like_target_language(summary, self.target_language):
            summary = ""
        if (
            deep_summary
            and not looks_like_target_language(deep_summary, self.target_language)
            and (source is None or has_translatable_prose(source))
        ):
            deep_summary = self.INVALID_RESPONSE
        if not deep_summary:
            deep_summary = self.INVALID_RESPONSE
        if not summary:
            salvaged = self._first_chars(deep_summary, self.SUMMARY_MAX_CHARS)
            summary = salvaged or self.INVALID_RESPONSE
        else:
            summary = self._clamp_summary(summary)
        return summary, deep_summary

    def _parse_batch_response(
        self, raw: str, indexed_items: list[tuple[int, BatchItem]]
    ) -> tuple[dict[int, PostDigest], list[tuple[int, BatchItem]]]:
        parsed = self._parse_json_object(raw)
        if parsed is None or not isinstance(parsed.get("items"), list):
            logger.warning("Batch digest response parsing failed: {}", (raw or "")[:160])
            return {}, list(indexed_items)

        by_pos: dict[int, dict[str, Any]] = {}
        for entry in parsed["items"]:
            if not isinstance(entry, dict):
                continue
            raw_idx = entry.get("index")
            try:
                pos = int(raw_idx)
            except (TypeError, ValueError):
                continue
            if 1 <= pos <= len(indexed_items) and pos not in by_pos:
                by_pos[pos] = entry

        resolved: dict[int, PostDigest] = {}
        missing: list[tuple[int, BatchItem]] = []
        for pos, (orig_idx, item) in enumerate(indexed_items, 1):
            entry = by_pos.get(pos)
            if entry is None:
                missing.append((orig_idx, item))
                continue
            summary = entry.get("summary") if isinstance(entry.get("summary"), str) else ""
            title_zh = entry.get("title_zh") if isinstance(entry.get("title_zh"), str) else ""
            category = entry.get("category") if isinstance(entry.get("category"), str) else ""
            summary = summary.strip()
            title_zh = title_zh.strip()
            category = category.strip()
            source_sample = f"{item.title}\n{item.content}"
            if not summary or (
                not looks_like_target_language(summary, self.target_language)
                and has_translatable_prose(source_sample)
            ):
                missing.append((orig_idx, item))
                continue
            if category and title_zh:
                formatted = f"【{category}】{title_zh}\n{summary}"
            elif title_zh:
                formatted = f"{title_zh}\n{summary}"
            elif category:
                formatted = f"【{category}】\n{summary}"
            else:
                formatted = summary
            resolved[orig_idx] = PostDigest(
                summary=self._clamp_summary(summary),
                translation=formatted,
                mode="batch_summary",
            )
        return resolved, missing

    # ------------------------------------------------------------------
    # Chunking + content-filter recovery
    # ------------------------------------------------------------------

    def _chunk_text(self, text: str, max_chars: int | None = None) -> list[str]:
        limit = self.chunk_chars if max_chars is None else int(max_chars)
        if limit <= 0 or len(text) <= limit:
            return [text]

        chunks: list[str] = []
        current: list[str] = []
        current_len = 0

        def flush_current():
            nonlocal current, current_len
            if current:
                chunks.append("\n\n".join(current).strip())
            current = []
            current_len = 0

        for paragraph in text.split("\n\n"):
            para = paragraph.strip()
            if not para:
                continue
            para_len = len(para)
            if para_len > limit:
                flush_current()
                chunks.extend(self._split_long_text(para, max_chars=limit))
                continue

            if current_len == 0:
                current = [para]
                current_len = para_len
                continue

            projected_len = current_len + 2 + para_len  # account for double newline
            if projected_len <= limit:
                current.append(para)
                current_len = projected_len
            else:
                flush_current()
                current = [para]
                current_len = para_len

        flush_current()
        return chunks

    def _split_long_text(self, text: str, max_chars: int | None = None) -> list[str]:
        limit = self.chunk_chars if max_chars is None else int(max_chars)
        if limit <= 0:
            return [text]
        pieces: list[str] = []
        start = 0
        length = len(text)
        while start < length:
            end = min(start + limit, length)
            if end < length:
                # Backtrack to the nearest space to avoid breaking tokens.
                space = text.rfind(" ", start, end)
                if space > start + 20:
                    end = space
            pieces.append(text[start:end].strip())
            start = end
        return [piece for piece in pieces if piece]

    def _split_and_retry(
        self, chunk: str, depth: int, reason: str, fallback: str
    ) -> tuple[str, str]:
        """Halve a chunk the model could not finish and digest each half.

        Used for content-filter blocks and max_tokens truncation; ``fallback``
        is the marker returned once the chunk can no longer be split.
        """
        can_retry = depth < self._max_filter_depth and len(chunk) > 200
        parts: list[str] = []
        if can_retry:
            parts = self._split_for_filter(chunk)
            can_retry = len(parts) > 1

        log_fn = logger.info if can_retry else logger.warning
        log_fn(
            "Digest chunk could not be completed (depth={}, chars={}): {}",
            depth,
            len(chunk),
            reason[:180],
        )

        if not can_retry:
            return fallback, fallback

        summary = translation = ""
        for index, part in enumerate(parts):
            part_summary, part_translation = self._digest_chunk(part, _depth=depth + 1)
            if index == 0:
                summary = part_summary
            translation = (
                f"{translation}\n\n{part_translation}".strip()
                if translation or part_translation
                else part_translation
            )
        return summary or fallback, translation or fallback

    def _split_for_filter(self, text: str) -> list[str]:
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        if len(paragraphs) > 1:
            mid = len(paragraphs) // 2
            first = "\n\n".join(paragraphs[:mid]).strip()
            second = "\n\n".join(paragraphs[mid:]).strip()
            return [part for part in (first, second) if part]

        midpoint = max(len(text) // 2, 1)
        split_at = text.rfind(" ", 0, midpoint)
        if split_at <= 0:
            split_at = midpoint
        first = text[:split_at].strip()
        second = text[split_at:].strip()
        return [part for part in (first, second) if part]
