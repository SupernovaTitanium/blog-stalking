from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from run_state import (
    RunState,
    append_pending_digest,
    effective_cutoff,
    load_pending_digests,
    load_run_state,
    replace_pending_digests,
    save_run_state,
)


class PendingDigestsTest(unittest.TestCase):
    def test_round_trip_survives_a_run_killed_mid_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "pending_digests.jsonl"
            self.assertEqual(load_pending_digests(path), {})
            append_pending_digest(path, "h1", "摘要", "翻譯")
            append_pending_digest(path, "h2", "s2", "t2")
            with path.open("a", encoding="utf-8") as handle:
                handle.write('{"text": "h3", "summ')

            self.assertEqual(
                load_pending_digests(path), {"h1": ("摘要", "翻譯"), "h2": ("s2", "t2")}
            )

    def test_line_torn_inside_a_character_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending_digests.jsonl"
            append_pending_digest(path, "h1", "摘要", "翻譯")
            with path.open("ab") as handle:
                handle.write('{"text": "h2", "summary": "摘'.encode("utf-8")[:-1])

            self.assertEqual(load_pending_digests(path), {"h1": ("摘要", "翻譯")})

    def test_replace_keeps_what_is_left_and_nothing_leaves_no_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending_digests.jsonl"
            append_pending_digest(path, "h1", "s1", "t1")

            replace_pending_digests(path, {"h2": ("s2", "t2")})
            self.assertEqual(load_pending_digests(path), {"h2": ("s2", "t2")})
            replace_pending_digests(path, {})

            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_state_is_replaced_whole(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "last_run.json"
            for day in (1, 2):
                save_run_state(
                    path,
                    window_end=datetime(2026, 9, day, tzinfo=timezone.utc),
                    post_keys=[f"k{day}"],
                )

            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["last_run.json"])
            self.assertEqual(load_run_state(path).seen_posts, ["k2"])


class RunStateRoundTripTest(unittest.TestCase):
    def test_save_and_load_preserves_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "last_run.json"
            window_end = datetime(2026, 9, 1, 22, 0, tzinfo=timezone.utc)
            save_run_state(
                path,
                window_end=window_end,
                post_keys=["source:a", "source:b"],
                previous=None,
            )

            loaded = load_run_state(path)

        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.window_end, window_end)
        self.assertEqual(loaded.seen_posts, ["source:a", "source:b"])

    def test_load_returns_none_for_missing_or_corrupt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(load_run_state(Path(tmp) / "absent.json"))
            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{not json", encoding="utf-8")
            self.assertIsNone(load_run_state(corrupt))

    def test_save_merges_and_caps_seen_posts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            previous = RunState(
                window_end=datetime(2026, 9, 1, tzinfo=timezone.utc),
                seen_posts=[f"old:{i}" for i in range(999)],
            )
            save_run_state(
                path,
                window_end=datetime(2026, 9, 2, tzinfo=timezone.utc),
                post_keys=["new:1", "new:2"],
                previous=previous,
            )

            loaded = load_run_state(path)

        self.assertEqual(len(loaded.seen_posts), 1000)
        self.assertEqual(loaded.seen_posts[-2:], ["new:1", "new:2"])


class EffectiveCutoffTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 9, 2, 22, 0, tzinfo=timezone.utc)

    def test_uses_rolling_window_without_state(self) -> None:
        cutoff = effective_cutoff(now=self.now, window_hours=24, state=None)
        self.assertEqual(cutoff, self.now - timedelta(hours=24))

    def test_narrows_window_after_recent_run(self) -> None:
        # Last run 2h ago: everything it covered is inside the plain window,
        # so the cutoff stays at the window (re-delivery is blocked by
        # seen_posts, not by narrowing).
        state = RunState(window_end=self.now - timedelta(hours=2))
        cutoff = effective_cutoff(now=self.now, window_hours=24, state=state)
        self.assertEqual(cutoff, self.now - timedelta(hours=24))

    def test_extends_window_when_today_runs_late(self) -> None:
        # Yesterday's run was punctual (fetched at 22:00); today's run is
        # delayed to 23:30, so the plain window would only start at 23:30 and
        # skip posts published shortly after 22:00. The cutoff reaches back
        # to the recorded window end minus grace.
        now = datetime(2026, 9, 2, 23, 30, tzinfo=timezone.utc)
        window_end = datetime(2026, 9, 1, 22, 0, tzinfo=timezone.utc)
        state = RunState(window_end=window_end)
        cutoff = effective_cutoff(now=now, window_hours=24, state=state)
        self.assertEqual(cutoff, window_end - timedelta(minutes=10))

    def test_clamps_very_old_state_to_backtrack_cap(self) -> None:
        state = RunState(window_end=self.now - timedelta(days=30))
        cutoff = effective_cutoff(
            now=self.now, window_hours=24, state=state, max_backtrack_hours=72
        )
        self.assertEqual(cutoff, self.now - timedelta(hours=72))


if __name__ == "__main__":
    unittest.main()
