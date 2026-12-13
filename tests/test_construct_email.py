from __future__ import annotations

import smtplib
import ssl
import unittest
from datetime import datetime, timedelta, timezone
from email import message_from_string
from email.header import decode_header, make_header
from unittest.mock import patch

from construct_email import (
    Mailer,
    _format_datetime,
    _render_summary_text,
    _render_translation,
    render_email,
    sanitize_post_html,
)
from feeds import FeedPost


def _post(summary: str) -> FeedPost:
    return FeedPost(
        id="1",
        url="https://example.com/post",
        title="Example",
        published=datetime(2026, 1, 1, tzinfo=timezone.utc),
        content_html="<p>Body</p>",
        content_text="Body",
        source="Example",
        feed_url="https://example.com/feed.xml",
        summary=summary,
    )


class DatetimeFormattingTest(unittest.TestCase):
    def test_published_time_is_pinned_to_utc3(self) -> None:
        # Machine-local timezones (Actions=UTC, a dev box=anything) must not
        # leak into the digest; always render Saudi Arabia Standard Time.
        utc_time = datetime(2026, 9, 1, 19, 52, tzinfo=timezone.utc)

        self.assertEqual(_format_datetime(utc_time), "2026-09-01 22:52 UTC+3")

    def test_non_utc_input_still_lands_on_utc3(self) -> None:
        plus8 = datetime(2026, 9, 2, 3, 52, tzinfo=timezone(timedelta(hours=8)))

        self.assertEqual(_format_datetime(plus8), "2026-09-01 22:52 UTC+3")


class EmailMathRenderingTest(unittest.TestCase):
    def test_summary_renders_inline_and_display_math_without_delimiters(self) -> None:
        rendered = _render_summary_text(
            _post("核心結論是 $E=mc^2$，且\\[a_i = b_i + c_i\\]")
        )

        self.assertIn('class="math-inline"', rendered)
        self.assertIn('class="math-display"', rendered)
        self.assertIn("E=mc<sup>2</sup>", rendered)
        self.assertIn("a<sub>i</sub> = b<sub>i</sub> + c<sub>i</sub>", rendered)
        self.assertNotIn("$E=mc^2$", rendered)
        self.assertNotIn("\\[a_i = b_i + c_i\\]", rendered)

    def test_summary_renders_common_latex_commands(self) -> None:
        rendered = _render_summary_text(
            _post(r"界線為 $\alpha \le \frac{x_i}{2}$")
        )

        self.assertIn("α", rendered)
        self.assertIn("≤", rendered)
        self.assertIn('class="math-frac"', rendered)
        self.assertIn("x<sub>i</sub>", rendered)

    def test_summary_does_not_truncate_long_math_text(self) -> None:
        formula = "x_" + "1234567890" * 30

        rendered = _render_summary_text(_post(f"長公式 ${formula}$"))

        self.assertIn("x<sub>1</sub>", rendered)
        self.assertIn(formula[-80:], rendered)
        self.assertNotIn("...", rendered)

    def test_translation_preserves_multiline_display_math(self) -> None:
        rendered = _render_translation("推導如下：\n$$\na^2 + b^2 = c^2\n$$")

        self.assertIn("推導如下：<br/>", rendered)
        self.assertIn('class="math-display"', rendered)
        self.assertIn("a<sup>2</sup> + b<sup>2</sup> = c<sup>2</sup>", rendered)

    def test_math_body_is_escaped(self) -> None:
        rendered = _render_summary_text(_post("安全測試 $x < y & z$"))

        # < and > are escaped; a stray & (alignment marker) becomes a space,
        # never a raw ampersand.
        self.assertIn("x &lt; y", rendered)
        self.assertIn("&nbsp; z", rendered)
        self.assertNotIn("x < y & z", rendered)


class EmailLayoutRenderingTest(unittest.TestCase):
    def test_post_body_uses_block_layout_for_print_pagination(self) -> None:
        rendered = render_email([_post("摘要")], "Chinese (Traditional)")

        self.assertIn('<div class="post"', rendered)
        self.assertIn('class="post-content"', rendered)
        self.assertNotIn('<table class="post"', rendered)

    def test_rendered_email_constrains_wide_content(self) -> None:
        rendered = render_email([_post("摘要")], "Chinese (Traditional)")

        self.assertIn(".post img, .summary-section img", rendered)
        self.assertIn("max-width: 100% !important", rendered)
        self.assertIn("max-height: 48vh", rendered)
        self.assertIn("overflow-wrap: anywhere", rendered)
        self.assertIn("table-layout: fixed", rendered)
        self.assertIn("@media print", rendered)


class MathFontCommandTest(unittest.TestCase):
    def _summary(self, formula: str) -> str:
        return _render_summary_text(_post(formula))

    def test_renders_double_struck_script_and_bold(self) -> None:
        rendered = self._summary(r"設 $\mathbb{R}$、$\mathcal{F}$、$\mathbf{v}$、$\mathbb{Z}/n\mathbb{Z}$")

        self.assertIn("ℝ", rendered)
        self.assertIn("ℱ", rendered)  # script F has a reserved hole → U+2131
        self.assertIn("𝐯", rendered)
        self.assertIn("ℤ/nℤ", rendered)
        self.assertNotIn("mathbb", rendered)
        self.assertNotIn("mathcal", rendered)

    def test_script_letters_without_holes_get_unicode_glyphs(self) -> None:
        rendered = self._summary(r"$\mathcal{S} + \mathcal{L}$")

        self.assertIn("𝒮", rendered)
        self.assertIn("ℒ", rendered)

    def test_upright_text_commands_emit_plain_text(self) -> None:
        rendered = self._summary(
            r"若 $\text{if }x > 0$ 且 $\mathrm{d}x$ 且 $\operatorname*{argmax}_x$"
        )

        self.assertIn("if x &gt; 0", rendered)
        self.assertIn("dx", rendered)
        self.assertIn("argmax<sub>x</sub>", rendered)

    def test_italic_h_uses_planck_constant_glyph(self) -> None:
        rendered = self._summary(r"$\mathit{h}$")

        self.assertIn("ℎ", rendered)

    def test_renders_accents_as_combining_marks(self) -> None:
        rendered = self._summary(r"$\hat{x} + \vec{v} + \bar{y}$")

        # Explicit combining sequences (avoid precomposed look-alikes).
        self.assertIn("x\u0302", rendered)
        self.assertIn("v\u20d7", rendered)
        self.assertIn("y\u0304", rendered)

    def test_renders_sqrt_with_overline(self) -> None:
        rendered = self._summary(r"$\sqrt{x+1}$ 且 $\sqrt[3]{2}$")

        self.assertIn("√<span style=\"text-decoration:overline;\">x+1</span>", rendered)
        self.assertIn("<sup>3</sup>√", rendered)

    def test_renders_binom_as_stacked_parens(self) -> None:
        rendered = self._summary(r"$\binom{n}{k}$")

        self.assertIn("<span", rendered)
        self.assertIn(">n</span>", rendered)
        self.assertIn(">k</span>", rendered)
        self.assertNotIn("binom", rendered)

    def test_renders_matrix_environments_with_delimiters(self) -> None:
        rendered = self._summary(
            r"$\begin{pmatrix} a & b \\ c & d \end{pmatrix}$ 且 $\begin{cases} x \\ y \end{cases}$"
        )

        self.assertIn("(", rendered)
        self.assertIn(")", rendered)
        self.assertIn("<br/>", rendered)
        self.assertIn("{", rendered)
        self.assertNotIn("begin{pmatrix}", rendered)
        self.assertNotIn("end{cases}", rendered)

    def test_strips_alignment_markers_in_align_env(self) -> None:
        rendered = self._summary(r"$$\begin{aligned} f(x) &= x^2 \\ g(x) &= x^3 \end{aligned}$$")

        self.assertIn("<br/>", rendered)
        self.assertNotIn("&amp;", rendered.replace("&nbsp;", "").replace("&gt;", "").replace("&lt;", ""))
        self.assertNotIn("aligned", rendered)

    def test_strips_labels_tags_and_displaystyle(self) -> None:
        rendered = self._summary(r"$$\label{eq:1}\tag{2}\displaystyle x + 1$$")

        self.assertNotIn("label", rendered)
        self.assertNotIn("tag", rendered)
        self.assertNotIn("displaystyle", rendered)
        self.assertIn("x + 1", rendered)

    def test_renders_norms_and_angle_brackets(self) -> None:
        rendered = self._summary(r"$\|x\|$ 且 $\langle f,g\rangle$ 且 $a \le b \mid c$")

        self.assertIn("‖x‖", rendered)
        self.assertIn("⟨", rendered)
        self.assertIn("⟩", rendered)
        self.assertIn("≤", rendered)
        self.assertIn("∣", rendered)

    def test_renders_limit_and_sum_with_subscripts(self) -> None:
        rendered = self._summary(r"$\lim_{n\to\infty} \sum_{i=1}^{n} a_i$")

        self.assertIn("lim<sub>n→∞</sub>", rendered)
        self.assertIn("∑<sub>i=1</sub><sup>n</sup>", rendered)

    def test_unknown_commands_still_render_as_text(self) -> None:
        rendered = self._summary(r"$\foo{x}$")

        self.assertIn("\\foo", rendered)
        self.assertIn("x", rendered)

    def test_nested_fraction_inside_font_group_survives(self) -> None:
        rendered = self._summary(r"$\boldsymbol{\alpha} + \mathbf{\frac{a}{b}}$")

        self.assertIn("α", rendered)
        self.assertIn("math-frac", rendered)


class SanitizedMathIntegrationTest(unittest.TestCase):
    def test_math_markup_survives_post_sanitization(self) -> None:
        post = _post(r"結論 $E=mc^2$ 且 $\mathbb{R}^n$")
        post.content_html = "<p>body</p>"

        rendered = render_email([post], "Chinese (Traditional)")

        self.assertIn("<sup>2</sup>", rendered)
        self.assertIn("ℝ<sup>n</sup>", rendered)

    def test_sanitize_strips_styles_and_scripts_from_feed_html(self) -> None:
        # Feed-supplied HTML loses style attributes (our math markup only
        # ever appears in the summary/translation sections, which are never
        # sanitized) but keeps text and basic structure.
        cleaned = sanitize_post_html(
            '<p>√<span style="text-decoration:overline;">x</span>'
            "<script>bad()</script></p>"
        )

        self.assertIn("√", cleaned)
        self.assertIn("<span>x</span>", cleaned)
        self.assertNotIn("bad()", cleaned)
        self.assertNotIn("overline", cleaned)


class EmailSanitizationTest(unittest.TestCase):
    def test_strips_scripts_and_event_handlers_from_post_html(self) -> None:
        malicious = (
            "<p>ok</p>"
            "<script>alert(1)</script>"
            '<img src="https://evil.example/x.png" onerror="alert(2)">'
            '<a href="javascript:alert(3)">click</a>'
        )
        post = _post("摘要")
        post.content_html = malicious

        rendered = render_email([post], "Chinese (Traditional)")

        self.assertNotIn("<script", rendered)
        self.assertNotIn("onerror", rendered)
        self.assertNotIn("javascript:", rendered)
        self.assertIn("<p>ok</p>", rendered)

    def test_keeps_safe_markup_and_adds_link_rel(self) -> None:
        post = _post("摘要")
        post.content_html = (
            '<p>hi <a href="https://example.com/a">link</a></p><pre><code>x=1</code></pre>'
        )

        rendered = render_email([post], "Chinese (Traditional)")

        self.assertIn('href="https://example.com/a"', rendered)
        self.assertIn('rel="noopener noreferrer"', rendered)
        self.assertIn("<pre><code>x=1</code></pre>", rendered)

    def test_escapes_quote_in_post_url(self) -> None:
        post = _post("摘要")
        post.url = 'https://example.com/a"onmouseover="alert(1)'

        rendered = render_email([post], "Chinese (Traditional)")

        self.assertNotIn('a"onmouseover', rendered)


class EmailPinnedOrderingTest(unittest.TestCase):
    def test_pinned_posts_sort_to_front(self) -> None:
        pinned = _post("置頂摘要")
        pinned.pinned = True
        pinned.title = "Pinned post"
        regular = _post("普通摘要")
        regular.title = "Regular post"

        rendered = render_email([regular, pinned], "Chinese (Traditional)")

        self.assertLess(
            rendered.index("Pinned post</a>"), rendered.index("Regular post</a>")
        )


class MailerTest(unittest.TestCase):
    def setUp(self) -> None:
        sessions: list = []
        self.sessions = sessions
        born_broken: set[int] = set()  # positions of sessions that never work
        self.born_broken = born_broken

        class FakeSMTP:
            def __init__(self, host, port, timeout=None) -> None:
                self.subjects: list[str] = []
                self.broken = len(sessions) in born_broken
                self.loses_replies = False  # accepts a message, then drops the line
                self.logins = 0
                self.closed = False
                sessions.append(self)

            def starttls(self) -> None:
                pass

            def login(self, user, password) -> None:
                self.logins += 1

            def noop(self):
                if self.broken:
                    raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
                return 250, b"OK"

            def sendmail(self, sender, receivers, message) -> None:
                if self.broken:
                    raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
                subject = message_from_string(message)["Subject"]
                self.subjects.append(str(make_header(decode_header(subject))))
                if self.loses_replies:
                    raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

            def quit(self) -> None:
                if self.broken:
                    raise smtplib.SMTPServerDisconnected("please run connect() first")
                self.closed = True

            def close(self) -> None:
                self.closed = True

        self.fake_smtp = FakeSMTP
        patcher = patch("construct_email.smtplib.SMTP", FakeSMTP)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mailer(self) -> Mailer:
        return Mailer(
            sender="a@example.com",
            receiver="b@example.com",
            password="unit-test-dummy",
            smtp_server="smtp.example.com",
            smtp_port=587,
        )

    def test_one_session_carries_every_message(self) -> None:
        with self._mailer() as mailer:
            for part in ("1", "2", "3"):
                mailer.send("<p>body</p>", part)

        (session,) = self.sessions
        self.assertEqual(session.subjects, ["1", "2", "3"])
        self.assertEqual(session.logins, 1)
        self.assertTrue(session.closed)

    def test_message_goes_out_on_a_new_session_when_the_old_one_died(self) -> None:
        with self._mailer() as mailer:
            mailer.send("<p>body</p>", "1")
            self.sessions[0].broken = True
            mailer.send("<p>body</p>", "2")
            mailer.send("<p>body</p>", "3")

        first, second = self.sessions
        self.assertEqual(first.subjects, ["1"])
        self.assertTrue(first.closed)
        self.assertEqual(second.subjects, ["2", "3"])

    def test_session_given_up_for_smtps_is_closed(self) -> None:
        unsupported = smtplib.SMTPNotSupportedError("STARTTLS extension not supported")
        with patch.object(self.fake_smtp, "starttls", side_effect=unsupported), patch(
            "construct_email.smtplib.SMTP_SSL", self.fake_smtp
        ):
            with self._mailer() as mailer:
                mailer.send("<p>body</p>", "1")

        plain, over_tls = self.sessions
        self.assertTrue(plain.closed)
        self.assertEqual((plain.logins, plain.subjects), (0, []))
        self.assertEqual(over_tls.subjects, ["1"])

    def test_session_that_fails_to_open_is_tried_once_more(self) -> None:
        # 2026-10-28: a failed handshake cost one part of seventeen.
        handshake = [ssl.SSLError("EOF occurred in violation of protocol"), None]
        with patch.object(self.fake_smtp, "starttls", side_effect=handshake), patch(
            "construct_email.smtplib.SMTP_SSL",
            side_effect=ssl.SSLError("[SSL: WRONG_VERSION_NUMBER] wrong version number"),
        ), patch("construct_email.time.sleep") as sleep:
            with self._mailer() as mailer:
                mailer.send("<p>body</p>", "1")

        failed, opened = self.sessions
        self.assertTrue(failed.closed)
        self.assertEqual(opened.subjects, ["1"])
        sleep.assert_called_once()

    def test_rejected_login_is_not_tried_again(self) -> None:
        rejected = smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")
        with patch.object(self.fake_smtp, "login", side_effect=rejected), patch(
            "construct_email.time.sleep"
        ) as sleep:
            with self._mailer() as mailer:
                with self.assertRaises(smtplib.SMTPAuthenticationError):
                    mailer.send("<p>body</p>", "1")

        (session,) = self.sessions
        self.assertTrue(session.closed)
        sleep.assert_not_called()

    def test_message_whose_acknowledgement_was_lost_is_not_sent_twice(self) -> None:
        with self._mailer() as mailer:
            mailer.send("<p>body</p>", "1")
            self.sessions[0].loses_replies = True
            with self.assertRaises(smtplib.SMTPServerDisconnected):
                mailer.send("<p>body</p>", "2")
            mailer.send("<p>body</p>", "3")

        delivered = [subject for session in self.sessions for subject in session.subjects]
        self.assertEqual(delivered, ["1", "2", "3"])
        self.assertEqual(len(self.sessions), 2)

    def test_failure_on_a_new_session_is_raised_and_the_next_message_reconnects(self) -> None:
        self.born_broken.add(0)

        with self._mailer() as mailer:
            with self.assertRaises(smtplib.SMTPServerDisconnected):
                mailer.send("<p>body</p>", "1")
            mailer.send("<p>body</p>", "2")

        first, second = self.sessions
        self.assertTrue(first.closed)
        self.assertEqual(second.subjects, ["2"])


class LongArticleAndBatchEmailRenderingTest(unittest.TestCase):
    def test_deep_summary_post_renders_structured_summary_and_prominent_link(self) -> None:
        post = _post("長文核心概覽")
        post.title = "Deep Dive on Transformers"
        post.url = "https://example.com/deep-dive"
        post.content_html = "<p>RAW_ORIGINAL_HTML_SHOULD_NOT_APPEAR</p>"
        post.content_text = "x" * 12500
        post.digest_mode = "deep_summary"
        post.translation = (
            "【核心論點】\n提出新的注意力機制 $O(n)$。\n\n"
            "【關鍵要點】\n• 第一個重點\n• 第二個重點\n\n"
            "【結論與啟示】\n• 顯著降低記憶體占用"
        )

        rendered = render_email([post], "Chinese (Traditional)")

        self.assertIn("post-deep-summary", rendered)
        self.assertIn("結構化深度精要摘要", rendered)
        self.assertIn("長文精要", rendered)
        self.assertIn("約 12,500 字元", rendered)
        self.assertIn("【核心論點】", rendered)
        self.assertIn("<li", rendered)
        self.assertIn('class="math-inline"', rendered)
        self.assertIn("閱讀完整原文", rendered)
        self.assertIn('href="https://example.com/deep-dive"', rendered)
        self.assertNotIn("RAW_ORIGINAL_HTML_SHOULD_NOT_APPEAR", rendered)

    def test_batch_summary_posts_merge_into_single_email_block(self) -> None:
        posts: list[FeedPost] = []
        for i in range(1, 5):
            p = _post(f"第 {i} 篇摘要")
            p.id = f"tr-{i}"
            p.url = f"https://eccc.weizmann.ac.il/report/2026/37{i}"
            p.title = f"TR26-37{i} | Paper {i}"
            p.source = "Theory of Computing Report"
            p.source_name = "Theory of Computing Report"
            p.feed_url = "https://theory.report/rss20.xml"
            p.digest_mode = "batch_summary"
            p.translation = f"【論文】中文標題 {i}\n這是第 {i} 篇論文的精要摘要。"
            posts.append(p)
        short = _post("短文摘要")
        short.title = "Short Note"
        short.translation = "短文全文翻譯"

        rendered = render_email([short, *posts], "Chinese (Traditional)")

        self.assertEqual(rendered.count('class="post batch-digest"'), 1)
        self.assertIn("共 4 篇", rendered)
        self.assertIn("Short Note", rendered)
        self.assertIn("短文全文翻譯", rendered)
        for i in range(1, 5):
            self.assertIn(f"https://eccc.weizmann.ac.il/report/2026/37{i}", rendered)
            self.assertIn(f"TR26-37{i} | Paper {i}", rendered)
            self.assertIn(f"中文標題 {i}", rendered)
            self.assertIn(f"這是第 {i} 篇論文的精要摘要。", rendered)


if __name__ == "__main__":
    unittest.main()
