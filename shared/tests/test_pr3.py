"""Unit tests for PR 3 shared helpers and cross-channel invariants."""
from __future__ import annotations

import os
from pathlib import Path
import unittest
from unittest.mock import patch

from shared import history_store, video_utils

REPO_ROOT = Path(__file__).resolve().parents[2]
CHANNELS_DIR = REPO_ROOT / "channels"
HTML_CHANNELS = (
    "market-risk",
    "tech-pol-odds",
    "anime-atlas",
    "global-cities",
    "space-archive",
    "world-anomalies",
    "daily-book",
    "health-planet",
)


class Pr3SharedContractTests(unittest.TestCase):
    def test_resolve_style_handles_numeric_slug_invalid_and_env(self) -> None:
        styles = ("radar", "movers", "pulse")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STYLE_OVERRIDE", None)
            self.assertEqual(video_utils.resolve_style(styles, 0), ("radar", 1))
            self.assertEqual(video_utils.resolve_style(styles, "pulse"), ("pulse", 3))
            self.assertEqual(video_utils.resolve_style(styles, 2, override="1"), ("radar", 1))
            self.assertEqual(video_utils.resolve_style(styles, 0, override="MOVERS"), ("movers", 2))
            # Invalid override falls back safely to default
            self.assertEqual(video_utils.resolve_style(styles, 1, override="99"), ("movers", 2))
            self.assertEqual(video_utils.resolve_style(styles, 1, override="unknown"), ("movers", 2))

        with patch.dict(os.environ, {"STYLE_OVERRIDE": "3"}, clear=False):
            self.assertEqual(video_utils.resolve_style(styles, 0), ("pulse", 3))
        with patch.dict(os.environ, {"STYLE_OVERRIDE": "radar"}, clear=False):
            self.assertEqual(video_utils.resolve_style(styles, 2), ("radar", 1))

    def test_load_recent_snapshots_safe_degrades_offline_to_empty_dict(self) -> None:
        with patch.object(
            history_store.SnapshotStore, "load", side_effect=RuntimeError("no git remote")
        ):
            self.assertEqual(
                history_store.load_recent_snapshots_safe("market-risk", allow_remote=True),
                {},
            )

        with patch.object(
            history_store.SnapshotStore,
            "load",
            return_value={"snapshots": {"2026-12-29": {"score": 42}}},
        ):
            self.assertEqual(
                history_store.load_recent_snapshots_safe("market-risk", allow_remote=True),
                {"2026-12-29": {"score": 42}},
            )

        # Missing local path returns {} cleanly
        self.assertEqual(
            history_store.load_recent_snapshots_safe("market-risk", local_path="/tmp/nonexistent-pr3-snap.json"),
            {},
        )

    def test_single_html_template_per_html_channel(self) -> None:
        for slug in HTML_CHANNELS:
            templates_dir = CHANNELS_DIR / slug / "templates"
            html_files = sorted(p.name for p in templates_dir.glob("*.html"))
            self.assertEqual(
                html_files,
                ["short.html"],
                f"Channel {slug} must keep a single templates/short.html; found {html_files}",
            )


if __name__ == "__main__":
    unittest.main()
