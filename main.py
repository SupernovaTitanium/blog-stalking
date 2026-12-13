"""Blog Pusher: fetch new posts from a feed catalog, digest them with an
OpenAI-compatible LLM (summary + full translation in one request per
article), and email the result as an HTML newsletter."""

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from dotenv import load_dotenv
from loguru import logger

from construct_email import Mailer, render_email
from feeds import FeedConfig, FeedPost, fetch_recent_posts, load_feed_configs_from_file
from run_state import (
    DEFAULT_STATE_FILE,
    PENDING_DIGESTS_FILE,
    STATE_GRACE_MINUTES,
    RunState,
    append_pending_digest,
    effective_cutoff,
    load_pending_digests,
    load_run_state,
    replace_pending_digests,
    save_run_state,
)
from translation import (
    DEFAULT_BATCH_SIZE,
    LONG_ARTICLE_SECTION_CHARS,
    LONG_ARTICLE_THRESHOLD_CHARS,
    REASONING_EFFORTS,
    BatchItem,
    PostDigest,
    Translator,
)

load_dotenv(override=True)
os.environ["TOKENIZERS_PARALLELISM"] = "false"

parser = argparse.ArgumentParser(
    description="Send translated blog updates via email"
)

_DISABLED_TOKENS = ("", "none", "off", "disabled")


def _add_argument(*args, env: str | None = None, **kwargs):
    """Add a CLI flag whose default comes from an environment variable.

    The env name defaults to the flag's dest upper-cased (``--window_hours``
    reads ``WINDOW_HOURS``); pass ``env=`` when the deployed variable name
    differs (e.g. ``--openai_api_base`` reads ``OPENAI_API_BASE``).
    """
    dest = kwargs.get("dest") or args[-1].lstrip("-").replace("-", "_")
    env_name = env or dest.upper()
    env_value = os.getenv(env_name)
    if env_value not in (None, ""):
        arg_type = kwargs.get("type")
        action = kwargs.get("action")
        if action in (argparse.BooleanOptionalAction, "store_true"):
            env_value = env_value.lower() in {"1", "true", "yes", "on"}
        elif arg_type:
            env_value = arg_type(env_value)
        kwargs["default"] = env_value
    if kwargs.get("action") == "store_true":
        kwargs.pop("type", None)
    parser.add_argument(*args, **kwargs)


def _register_arguments() -> argparse.Namespace:
    _add_argument(
        "--feed_url",
        type=str,
        default="",
        help="Optional single feed URL to include in addition to the feed list.",
    )
    _add_argument(
        "--feed_list",
        type=str,
        default="feeds/blogs.json",
        help="Path to a JSON file containing additional feed entries.",
    )
    _add_argument(
        "--window_hours",
        type=int,
        default=24,
        help="Lookback window in hours for new posts.",
    )
    _add_argument(
        "--max_post_num",
        type=int,
        default=-1,
        help="Maximum number of posts per digest; -1 keeps everything within the window.",
    )
    _add_argument(
        "--max_posts_per_feed",
        type=int,
        default=-1,
        help="Maximum number of posts to keep per feed; -1 keeps everything within the window.",
    )
    _add_argument(
        "--fetch_workers",
        type=int,
        default=8,
        help="Number of feeds fetched concurrently.",
    )
    _add_argument(
        "--state_file",
        type=str,
        default=DEFAULT_STATE_FILE,
        help="Path for run-state persistence (window end + delivered posts); 'none' disables.",
    )
    _add_argument(
        "--state_max_backtrack_hours",
        type=int,
        default=72,
        help="Cap on how far back a resumed window may reach after a long outage.",
    )
    _add_argument(
        "--send_empty",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Send an email even when no new posts are found.",
    )
    _add_argument(
        "--target_language",
        type=str,
        default="Chinese (Traditional)",
        help="Language for the summary and full translation.",
    )
    _add_argument(
        "--translation_max_chars",
        type=int,
        default=-1,
        help="Cap characters per article sent for translation; -1 translates everything.",
    )
    _add_argument(
        "--translation_chunk_chars",
        type=int,
        default=-1,
        help="Split articles into requests at this size; -1 sends the whole article in one request.",
    )
    _add_argument(
        "--translation_workers",
        type=int,
        default=4,
        help="Number of articles digested concurrently.",
    )
    _add_argument(
        "--long_article_chars",
        type=int,
        default=LONG_ARTICLE_THRESHOLD_CHARS,
        help="Character threshold for structured deep summary instead of full translation (<=0 disables).",
    )
    _add_argument(
        "--long_section_chars",
        type=int,
        default=LONG_ARTICLE_SECTION_CHARS,
        help="Section size for parallel map-reduce summarization of extra-long articles.",
    )
    _add_argument(
        "--email_max_posts",
        type=int,
        default=5,
        help="Maximum posts per digest email before splitting into parts.",
    )
    _add_argument(
        "--email_max_bytes",
        type=int,
        default=90000,
        help="Approximate HTML size cap per digest email (Gmail clips at ~102KB).",
    )
    _add_argument(
        "--email_html_dir",
        type=str,
        default="artifacts",
        help="Directory for rendered digest HTML copies ('none' disables).",
    )
    _add_argument("--openai_api_key", type=str, help="OpenAI-compatible API key.")
    _add_argument(
        "--openai_api_base",
        env="OPENAI_API_BASE",
        type=str,
        default="",
        help="Base URL for OpenAI-compatible endpoints.",
    )
    _add_argument(
        "--openai_model",
        type=str,
        help="Chat model name (e.g. gpt-4o-mini, glm-5.3).",
    )
    _add_argument(
        "--openai_max_tokens",
        type=int,
        default=16384,
        help="Output cap for LLM requests (0 = unset). Aggregators like "
        "OpenRouter price against the model max when unset, which can "
        "trigger 402 on limited-credit keys.",
    )
    _add_argument(
        "--openai_reasoning_effort",
        type=str,
        choices=REASONING_EFFORTS,
        default=None,
        help="Optional reasoning effort; omit to use the provider default. "
        "Supported values depend on the model and endpoint.",
    )
    _add_argument("--smtp_server", type=str, help="SMTP server hostname.")
    _add_argument(
        "--smtp_port",
        type=int,
        default=587,
        help="SMTP server port; 587 for Gmail with STARTTLS.",
    )
    _add_argument("--sender", type=str, help="SMTP sender address.")
    _add_argument("--sender_password", type=str, help="SMTP app password.")
    _add_argument("--receiver", type=str, help="Recipient email address.")
    _add_argument(
        "--email_subject_prefix",
        type=str,
        default="Blog Pusher Digest",
        help="Subject prefix for outgoing email.",
    )
    _add_argument(
        "--failure_log",
        type=str,
        default="",
        help="Optional path to write feed fetch failures (useful for test runs).",
    )
    parser.add_argument(
        "--dry-run",
        "--dry_run",
        dest="dry_run",
        action="store_true",
        help="Fetch, digest, and render without sending email or writing state.",
    )
    parser.add_argument("--debug", action="store_true", help="Enable verbose logging.")
    args = parser.parse_args()
    # argparse does not validate choices for environment-backed defaults.
    if (
        args.openai_reasoning_effort is not None
        and args.openai_reasoning_effort not in REASONING_EFFORTS
    ):
        parser.error(
            "invalid OPENAI_REASONING_EFFORT: "
            f"{args.openai_reasoning_effort!r} (choose from {', '.join(REASONING_EFFORTS)})"
        )

    # The runner sends stdout to the log file, for which Python picks the ANSI
    # code page (cp950 here): records holding other characters were dropped
    # ("--- Logging error ---") and the rest written in a second encoding
    # next to the runner's own UTF-8 lines.
    reconfigure = getattr(sys.stdout, "reconfigure", None)  # absent on a StringIO
    if reconfigure is not None:
        reconfigure(encoding="utf-8", errors="backslashreplace")
    logger.remove()
    logger.add(sys.stdout, level="DEBUG" if args.debug else "INFO")
    return args


def _validate_config(args: argparse.Namespace) -> None:
    required_fields = {
        "openai_api_key": args.openai_api_key,
        "openai_model": args.openai_model,
    }
    if not getattr(args, "dry_run", False):
        required_fields.update(
            {
                "smtp_server": args.smtp_server,
                "smtp_port": args.smtp_port,
                "sender": args.sender,
                "sender_password": args.sender_password,
                "receiver": args.receiver,
            }
        )
    missing = [name for name, value in required_fields.items() if not value]
    if missing:
        raise ValueError(
            f"Missing required configuration: {', '.join(missing)}. "
            "Use CLI flags or environment variables (OPENAI_API_KEY, OPENAI_MODEL, "
            "OPENAI_API_BASE, SMTP_SERVER, ...)."
        )


def _load_feed_configs(args: argparse.Namespace) -> list[FeedConfig]:
    feed_configs: list[FeedConfig] = []
    seen_urls: set[str] = set()

    def append_config(config: FeedConfig | None):
        if not config or not config.url:
            return
        if config.url in seen_urls:
            return
        seen_urls.add(config.url)
        feed_configs.append(config)

    if args.feed_list:
        try:
            for cfg in load_feed_configs_from_file(args.feed_list):
                append_config(cfg)
        except Exception as exc:
            raise RuntimeError(f"Failed to load feed list from {args.feed_list}") from exc

    if args.feed_url:
        append_config(FeedConfig(url=args.feed_url))

    if not feed_configs:
        raise ValueError("No feed URLs loaded. Provide a feed list or set FEED_URL.")
    return feed_configs


_TRACKING_QUERY_PARAMS = ("utm_", "ref", "fbclid", "gclid")


def _post_key(post: FeedPost) -> str:
    """Identity for dedup and the persistent seen-list.

    The normalized article URL deduplicates the same story arriving through
    two feeds (e.g. an author's blog and their Mastodon cross-post); feeds
    that only differ by tracking parameters collapse to one key as well.
    """
    url = (post.url or "").strip()
    if not url:
        return f"{post.source}:{post.id}"
    parsed = urlparse(url)
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parsed.query or "", keep_blank_values=True)
            if not any(key.lower().startswith(prefix) for prefix in _TRACKING_QUERY_PARAMS)
        ]
    )
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    return urlunparse(
        (parsed.scheme.lower(), netloc, parsed.path.rstrip("/") or "/", "", query, "")
    )


def _split_posts_for_email(
    posts: list[FeedPost],
    *,
    max_posts: int,
    max_bytes: int,
) -> list[list[FeedPost]]:
    """Group posts into digest emails that stay under Gmail's clipping size.

    Each email carries its own quick-summary section plus post bodies, so
    batches are self-contained. Batch-summarized aggregator posts from the
    same source stay together as a single merged email block (counting as
    one unit toward ``max_posts``). Size is estimated from the rendered
    content pieces; a single oversized unit still gets its own email.
    """
    if max_posts <= 0:
        max_posts = len(posts) or 1
    if max_bytes <= 0:
        max_bytes = 10**9
    if not posts:
        # send_empty still delivers one "no new posts" email.
        return [[]]

    def estimate_post(post: FeedPost) -> int:
        # UTF-8 bytes, not characters: CJK text is ~3 bytes per character.
        mode = getattr(post, "digest_mode", "full")
        if mode in ("deep_summary", "batch_summary"):
            # Long deep-summary cards and batch-summary items omit raw original_html.
            overhead = 1536 if mode == "deep_summary" else 640
            return (
                len((post.translation or "").encode("utf-8"))
                + len((post.summary or "").encode("utf-8"))
                + len((post.title or "").encode("utf-8"))
                + len((post.url or "").encode("utf-8"))
                + overhead
            )
        return (
            len((post.content_html or "").encode("utf-8"))
            + len((post.translation or "").encode("utf-8"))
            + len((post.summary or "").encode("utf-8"))
            + len((post.title or "").encode("utf-8"))
            + 2048  # templates, badges, anchors, metadata
        )

    # Collapse batch_summary posts of the same source into one merged unit so
    # they render together in a single email block.
    grouped_batch: dict[str, list[FeedPost]] = {}
    units: list[list[FeedPost]] = []
    for post in posts:
        if getattr(post, "digest_mode", "full") == "batch_summary":
            key = post.source_name or post.source or post.feed_url or "Batch"
            if key not in grouped_batch:
                grouped_batch[key] = []
                units.append(grouped_batch[key])
            grouped_batch[key].append(post)
        else:
            units.append([post])

    batches: list[list[FeedPost]] = []
    current: list[FeedPost] = []
    current_units = 0
    current_size = 0
    for unit in units:
        size = sum(estimate_post(p) for p in unit)
        if current and (current_units >= max_posts or current_size + size > max_bytes):
            batches.append(current)
            current = []
            current_units = 0
            current_size = 0
        current.extend(unit)
        current_units += 1
        current_size += size
    if current:
        batches.append(current)
    return batches


def _truncate_for_translation(text: str, cap: int) -> str:
    """Cap how much of an article is sent for full-text translation.

    Cuts at the last paragraph/sentence boundary near the cap so the model
    isn't handed a dangling fragment. The email still shows the complete
    original text; only the translation is partial.
    """
    if cap <= 0 or len(text) <= cap:
        return text
    head = text[:cap]
    cut = max(head.rfind("\n\n"), head.rfind(". "), head.rfind("。"))
    if cut >= cap - 400:
        head = head[: cut + 1]
    return head.rstrip()


def _fetch_all_posts(
    feed_configs: list[FeedConfig],
    *,
    cutoff,
    window_hours: int,
    per_feed_limit: int | None,
    workers: int,
    seen_keys: set[str],
) -> tuple[dict[str, FeedPost], list[tuple[str, str]]]:
    """Fetch every feed; ``seen_keys`` are the posts earlier runs delivered.

    Those are still returned (the caller reports and drops them), but their
    article pages are not fetched.
    """
    posts_by_id: dict[str, FeedPost] = {}
    by_author: dict[str, bool] = {}
    failed_feeds: list[tuple[str, str]] = []

    def host(url: str | None) -> str:
        netloc = urlparse(url or "").netloc.lower()
        return netloc[4:] if netloc.startswith("www.") else netloc

    def _fetch_one(config: FeedConfig) -> tuple[FeedConfig, list[FeedPost], str | None]:
        try:
            fetched = fetch_recent_posts(
                config.url,
                window_hours,
                per_feed_limit,
                site_url=config.site,
                parser=config.parser,
                cutoff=cutoff,
                needs_content=lambda post: _post_key(post) not in seen_keys,
            )
            return config, fetched, None
        except Exception as exc:
            reason = " ".join(f"{type(exc).__name__}: {exc}".split())
            return config, [], reason

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(feed_configs)))) as pool:
        futures = [pool.submit(_fetch_one, config) for config in feed_configs]
        for future in as_completed(futures):
            config, fetched, reason = future.result()
            if reason is not None:
                logger.warning(f"Skipping feed {config.url}: {reason}")
                failed_feeds.append((config.url, reason))
                continue
            for post in fetched:
                # A post that an aggregator (theory.report) carries too keeps
                # the copy from its author's own feed, whichever finished first.
                key = _post_key(post)
                from_author = host(post.url) in (host(config.url), host(config.site))
                if key not in posts_by_id or (from_author and not by_author[key]):
                    posts_by_id[key] = post
                    by_author[key] = from_author
    return posts_by_id, failed_feeds


def _write_failure_log(path: Path, failed_feeds: list[tuple[str, str]]) -> None:
    if not failed_feeds or not path:
        return
    logger.warning(f"Skipped {len(failed_feeds)} feed(s) due to errors:")
    for url, reason in failed_feeds:
        logger.warning(f"  {url} -> {reason}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(f"{url}\t{reason}" for url, reason in failed_feeds),
        encoding="utf-8",
    )
    logger.info(f"Fetch failure log written to {path}")


def _attach_metadata(posts: list[FeedPost], metadata_by_url: dict[str, FeedConfig]) -> None:
    def _derive_site_from_url(url: str | None) -> str | None:
        if not url:
            return None
        return urlparse(url).netloc or None

    for post in posts:
        meta = metadata_by_url.get(post.feed_url)
        site_hint = _derive_site_from_url(
            meta.site if meta else None
        ) or _derive_site_from_url(post.feed_url or post.url)
        post.source_name = (meta.name if meta else None) or post.source
        post.source_owner = meta.owner if meta else None
        post.source_category = meta.category if meta else None
        post.source_site = (meta.site or site_hint) if meta else site_hint
        post.source_description = meta.description if meta else None
        post.source_tags = meta.tags if meta and meta.tags else None
        post.source_accent = meta.accent_color if meta else None
        post.pinned = bool(meta.pinned) if meta else False
        batch_size = meta.batch_size if meta else None
        if batch_size is None:
            feed_host = (urlparse(post.feed_url or "").netloc or "").lower()
            if feed_host.startswith("www."):
                feed_host = feed_host[4:]
            if (
                feed_host == "theory.report"
                or (post.source_name or "").strip() == "Theory of Computing Report"
            ):
                batch_size = DEFAULT_BATCH_SIZE
        post.batch_size = batch_size


def _post_digest_mode(post: FeedPost, args: argparse.Namespace) -> str:
    """Uniform routing with no whitelist: batch source -> batch_summary, >=8k -> deep_summary, <8k -> full."""
    batch_size = getattr(post, "batch_size", None)
    if batch_size and batch_size > 1:
        return "batch_summary"
    threshold = getattr(args, "long_article_chars", LONG_ARTICLE_THRESHOLD_CHARS)
    text = post.content_text or ""
    if getattr(args, "translation_max_chars", -1) > 0:
        text = _truncate_for_translation(text, args.translation_max_chars)
    if threshold > 0 and len(text) >= threshold:
        return "deep_summary"
    return "full"


def _digest_key(post: FeedPost, args: argparse.Namespace) -> str:
    """Identity of a digest: a hash of the text the LLM is sent and how it is asked.

    Every setting that can change the answer is part of it, so a digest
    obtained under other settings (say, a max_tokens that truncated it) is
    asked for again rather than reused.
    """
    mode = _post_digest_mode(post, args)
    text = post.content_text
    if args.translation_max_chars > 0:
        text = _truncate_for_translation(text, args.translation_max_chars)
    long_article_chars = getattr(args, "long_article_chars", LONG_ARTICLE_THRESHOLD_CHARS)
    long_section_chars = getattr(args, "long_section_chars", LONG_ARTICLE_SECTION_CHARS)
    payload: list[object] = [
        mode,
        args.openai_model,
        args.target_language,
        args.openai_reasoning_effort,
        args.openai_max_tokens,
        args.translation_chunk_chars,
        long_article_chars,
        long_section_chars,
        text,
    ]
    if mode == "batch_summary":
        payload.append(post.title)
        payload.append(post.url)
    request = json.dumps(payload, ensure_ascii=False)
    return hashlib.sha256(request.encode("utf-8")).hexdigest()


def _translate_posts(
    posts: list[FeedPost], args: argparse.Namespace, pending_path: Path | None = None
) -> list[FeedPost]:
    """Digest posts in place and return those whose digest failed (retryable).

    With ``pending_path``, every digest is written there the moment it
    arrives, and digests found there are used instead of being requested
    again: what was paid for outlives a run that dies before delivering it.
    """
    if not posts:
        return []
    modes = [_post_digest_mode(post, args) for post in posts]
    for post, mode in zip(posts, modes, strict=True):
        post.digest_mode = mode
    keys = [_digest_key(post, args) for post in posts]
    pending: dict[str, tuple[str, str]] = {}
    if pending_path is not None:
        pending = load_pending_digests(pending_path)
        # Rewritten before anything is appended: a line a killed run left
        # half-written would otherwise swallow the first new one.
        replace_pending_digests(pending_path, pending)
    todo = [index for index, key in enumerate(keys) if key not in pending]
    if len(todo) < len(posts):
        logger.info(
            "Reusing {} digest(s) an earlier run produced but did not deliver.",
            len(posts) - len(todo),
        )

    regular_todo = [idx for idx in todo if modes[idx] != "batch_summary"]
    batch_groups: dict[tuple[str, int], list[int]] = {}
    for idx in todo:
        if modes[idx] == "batch_summary":
            post = posts[idx]
            group_key = (
                post.feed_url or post.source_name or post.source or "batch",
                int(post.batch_size or DEFAULT_BATCH_SIZE),
            )
            batch_groups.setdefault(group_key, []).append(idx)

    short_count = sum(1 for idx in regular_todo if modes[idx] == "full")
    long_count = sum(1 for idx in regular_todo if modes[idx] == "deep_summary")
    batch_count = sum(len(idxs) for idxs in batch_groups.values())
    logger.info(
        "Digesting {} post(s) with model {} using {} worker(s) "
        "(short full={}, long deep_summary={}, batch_summary={}).",
        len(todo),
        args.openai_model,
        max(1, args.translation_workers),
        short_count,
        long_count,
        batch_count,
    )

    long_article_chars = getattr(args, "long_article_chars", LONG_ARTICLE_THRESHOLD_CHARS)
    long_section_chars = getattr(args, "long_section_chars", LONG_ARTICLE_SECTION_CHARS)
    translator = Translator(
        api_key=args.openai_api_key,
        base_url=args.openai_api_base or None,
        model=args.openai_model,
        target_language=args.target_language,
        max_tokens=args.openai_max_tokens if args.openai_max_tokens > 0 else None,
        reasoning_effort=args.openai_reasoning_effort,
        chunk_chars=args.translation_chunk_chars,
        workers=args.translation_workers,
        long_article_chars=long_article_chars,
        long_section_chars=long_section_chars,
    )
    writing = threading.Lock()

    def persist_digest(post_index: int, digest: PostDigest) -> None:
        if pending_path is not None and not digest.failed:
            with writing:
                append_pending_digest(
                    pending_path, keys[post_index], digest.summary, digest.translation
                )

    fresh: dict[int, PostDigest] = {}
    if regular_todo:
        texts = [posts[index].content_text for index in regular_todo]
        if args.translation_max_chars > 0:
            texts = [
                _truncate_for_translation(text, args.translation_max_chars)
                for text in texts
            ]
        fresh.update(
            zip(
                regular_todo,
                translator.digest_texts(
                    texts,
                    on_digest=lambda pos, dig: persist_digest(regular_todo[pos], dig),
                ),
                strict=True,
            )
        )

    for (_, batch_size), indices in batch_groups.items():
        batch_items = [
            BatchItem(
                title=posts[idx].title,
                url=posts[idx].url,
                content=(
                    _truncate_for_translation(
                        posts[idx].content_text, args.translation_max_chars
                    )
                    if args.translation_max_chars > 0
                    else posts[idx].content_text
                ),
                published=posts[idx].published.strftime("%Y-%m-%d")
                if isinstance(posts[idx].published, dt.datetime)
                else "",
            )
            for idx in indices
        ]
        batch_digests = translator.digest_batch(
            batch_items,
            batch_size=batch_size,
            on_digest=lambda pos, dig, idxs=indices: persist_digest(idxs[pos], dig),
        )
        fresh.update(zip(indices, batch_digests, strict=True))

    usage = translator.usage
    logger.info(
        "LLM usage: {} response(s), {} prompt + {} completion token(s) "
        "({} reasoning, {} cached).",
        usage.responses,
        usage.prompt_tokens,
        usage.completion_tokens,
        usage.reasoning_tokens,
        usage.cached_tokens,
    )
    failed: list[FeedPost] = []
    for index, post in enumerate(posts):
        digest = fresh.get(index) or PostDigest(*pending[keys[index]], mode=modes[index])
        post.summary = digest.summary
        post.translation = digest.translation
        post.digest_mode = digest.mode
        if digest.failed:
            failed.append(post)
            logger.warning(f"Digest failed for {post.url}: {digest.translation[:160]}")
    return failed


def _deliver_digest_emails(
    posts: list[FeedPost],
    args: argparse.Namespace,
    on_part_sent: Callable[[list[FeedPost]], None] | None = None,
) -> tuple[list[FeedPost], list[str]]:
    """Render, archive, and send the digest, split into size-capped parts.

    Returns (posts that were actually emailed, one failure text per part that
    could not be sent) so the caller records only delivered posts.
    ``on_part_sent`` gets the posts emailed so far after every part, for a
    caller that wants them on record before the next part is attempted.
    """
    batches = _split_posts_for_email(
        posts, max_posts=args.email_max_posts, max_bytes=args.email_max_bytes
    )
    date_str = dt.datetime.now().strftime("%Y-%m-%d")
    html_dir: Path | None = None
    if (args.email_html_dir or "").strip().lower() not in _DISABLED_TOKENS:
        html_dir = Path(args.email_html_dir).expanduser()
        if not html_dir.is_absolute():
            html_dir = Path(__file__).resolve().parent / html_dir

    sent: list[FeedPost] = []
    failures: list[str] = []
    total = len(batches)
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        for part, batch in enumerate(batches, 1):
            try:
                html = render_email(batch, args.target_language)
                html_bytes = len(html.encode("utf-8"))
                if html_dir is not None:
                    html_dir.mkdir(parents=True, exist_ok=True)
                    suffix = f"-{part:02d}" if total > 1 else ""
                    html_path = html_dir / f"dryrun-digest-{date_str}{suffix}.html"
                    html_path.write_text(html, encoding="utf-8")
                    logger.info(f"Dry-run digest HTML saved to {html_path}")
                logger.info(
                    f"Dry-run: skipping email send ({part}/{total}, {len(batch)} post(s), {html_bytes} bytes)."
                )
            except Exception as exc:
                failures.append(f"email part {part}/{total}: {type(exc).__name__}: {exc}")
                logger.error(f"Dry-run render {part}/{total} failed: {type(exc).__name__}: {exc}")
                continue
            sent.extend(batch)
        if not failures:
            logger.success(
                f"Dry-run completed ({total} email part(s) rendered, {len(posts)} post(s), 0 sent)."
            )
        return sent, failures

    with Mailer(
        sender=args.sender,
        receiver=args.receiver,
        password=args.sender_password,
        smtp_server=args.smtp_server,
        smtp_port=args.smtp_port,
    ) as mailer:
        for part, batch in enumerate(batches, 1):
            subject = f"{args.email_subject_prefix} {date_str}"
            if total > 1:
                subject = f"{args.email_subject_prefix} {date_str} ({part}/{total})"
            # One part failing at any step must not take the record of the
            # parts already sent down with it: they would be sent again.
            try:
                html = render_email(batch, args.target_language)
                if html_dir is not None:
                    html_dir.mkdir(parents=True, exist_ok=True)
                    suffix = f"-{part:02d}" if total > 1 else ""
                    html_path = html_dir / f"digest-{date_str}{suffix}.html"
                    html_path.write_text(html, encoding="utf-8")
                    logger.info(f"Rendered digest HTML saved to {html_path}")
                logger.info(f"Sending email ({part}/{total}, {len(batch)} post(s))...")
                mailer.send(html, subject)
            except Exception as exc:
                failures.append(f"email part {part}/{total}: {type(exc).__name__}: {exc}")
                logger.error(f"Email {part}/{total} failed: {type(exc).__name__}: {exc}")
                continue
            sent.extend(batch)
            if on_part_sent is not None:
                on_part_sent(sent)
    if not failures:
        logger.success(f"Digest sent successfully ({total} email(s), {len(posts)} post(s)).")
    return sent, failures


def main() -> None:
    args = _register_arguments()
    _validate_config(args)

    limit = None if args.max_post_num == -1 else args.max_post_num
    per_feed_limit = None if args.max_posts_per_feed <= 0 else args.max_posts_per_feed
    feed_configs = _load_feed_configs(args)
    metadata_by_url = {cfg.url: cfg for cfg in feed_configs}

    state_path: Path | None = None
    if (args.state_file or "").strip().lower() not in _DISABLED_TOKENS:
        state_path = Path(args.state_file).expanduser()
        if not state_path.is_absolute():
            state_path = Path(__file__).resolve().parent / state_path
    state: RunState | None = load_run_state(state_path) if state_path else None
    if state is None and state_path is not None and state_path.exists():
        logger.warning(
            f"Run state at {state_path} is unreadable; starting over without the "
            "list of delivered posts, so the last day's posts are sent again."
        )
    dry_run = bool(getattr(args, "dry_run", False))
    pending_path = (
        state_path.with_name(PENDING_DIGESTS_FILE)
        if (state_path and not dry_run)
        else None
    )

    run_started_at = dt.datetime.now(dt.timezone.utc)
    cutoff = effective_cutoff(
        now=run_started_at,
        window_hours=args.window_hours,
        state=state,
        max_backtrack_hours=args.state_max_backtrack_hours,
    )
    if state is not None and state.window_end is not None:
        logger.info(
            f"Resuming after last successful run at "
            f"{state.window_end:%Y-%m-%d %H:%M} UTC (cutoff {cutoff:%Y-%m-%d %H:%M} UTC, "
            f"{len(state.seen_posts)} previously delivered post(s))."
        )

    seen_keys = set(state.seen_posts) if state is not None else set()
    logger.info(
        f"Fetching posts from {len(feed_configs)} feed(s) "
        f"with {max(1, min(args.fetch_workers, len(feed_configs)))} worker(s)..."
    )
    posts_by_id, failed_feeds = _fetch_all_posts(
        feed_configs,
        cutoff=cutoff,
        window_hours=args.window_hours,
        per_feed_limit=per_feed_limit,
        workers=args.fetch_workers,
        seen_keys=seen_keys,
    )
    _write_failure_log(
        Path(args.failure_log).expanduser() if args.failure_log else None, failed_feeds
    )

    posts = sorted(posts_by_id.values(), key=lambda p: p.published)
    _attach_metadata(posts, metadata_by_url)

    if seen_keys:
        fresh_posts = [p for p in posts if _post_key(p) not in seen_keys]
        if len(fresh_posts) < len(posts):
            logger.info(
                f"Skipping {len(posts) - len(fresh_posts)} post(s) already delivered by an earlier run."
            )
        posts = fresh_posts

    capped_out = 0
    if limit is not None and limit > 0 and len(posts) > limit:
        capped_out = len(posts) - limit
        posts = posts[-limit:]

    def _persist_run_state(
        delivered: list[FeedPost], *, incomplete: bool, final: bool = True
    ) -> None:
        """Record delivered posts; hold the window when anything was left behind.

        An incomplete run (failed feed, failed digest/email, posts cut by
        --max_post_num) must not advance ``window_end``: the next run reaches
        back to this run's cutoff and ``seen_posts`` suppresses what was
        already delivered. The same record is written after every email part
        (``final=False``), so a run killed between two parts resumes with
        the rest instead of sending the whole digest again.
        """
        if state_path is None or dry_run:
            if final and dry_run:
                logger.info("Dry-run: skipping run state persistence.")
            return
        window_end = (
            cutoff + dt.timedelta(minutes=STATE_GRACE_MINUTES)
            if incomplete
            else run_started_at
        )
        save_run_state(
            state_path,
            window_end=window_end,
            post_keys=[_post_key(p) for p in delivered],
            previous=state,
        )
        if final:
            logger.info(f"Run state saved to {state_path} (window held: {incomplete})")

    feeds_incomplete = bool(failed_feeds) or capped_out > 0

    if not posts and not args.send_empty:
        logger.info("No new posts found in the requested window.")
        _persist_run_state([], incomplete=feeds_incomplete)
        return

    failed_posts = _translate_posts(posts, args, pending_path)
    failed_ids = {id(p) for p in failed_posts}
    deliverable = [p for p in posts if id(p) not in failed_ids]

    sent: list[FeedPost] = []
    problems: list[str] = []
    if deliverable or not posts:
        sent, email_failures = _deliver_digest_emails(
            deliverable,
            args,
            on_part_sent=lambda so_far: _persist_run_state(
                so_far, incomplete=True, final=False
            ),
        )
        problems.extend(email_failures)
    if failed_posts:
        problems.append(
            f"{len(failed_posts)} post(s) not translated and held back for retry: "
            + ", ".join(p.url for p in failed_posts)
        )

    _persist_run_state(sent, incomplete=feeds_incomplete or bool(problems))
    if pending_path is not None:
        sent_ids = {id(p) for p in sent}
        replace_pending_digests(
            pending_path,
            {
                _digest_key(p, args): (p.summary, p.translation)
                for p in deliverable
                if id(p) not in sent_ids
            },
        )
    if problems:
        raise RuntimeError("Digest run incomplete: " + "; ".join(problems))


if __name__ == "__main__":
    main()
