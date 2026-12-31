"""Offline copy guard regressions. Never make a live or paid request."""
from __future__ import annotations

from contextlib import redirect_stderr
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from shared import gemini_copy, youtube_metadata


class CopyGuardTests(unittest.TestCase):
    def test_gemini_config_schema_and_error_logs_are_fixed(self):
        cfg = {"LLM_API_KEY": "private-test-key", "LLM_BASE_URL": gemini_copy.BASE,
               "LLM_MODEL": "gemini-example", "LLM_REASONING_EFFORT": "medium"}
        data = [{"id": "private-test-id", "question": "private-question"}]
        def check(env, items, response, reason, should_call):
            log = io.StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stderr(log), patch.object(
                    gemini_copy.http_utils, "post_json", return_value=response) as post:
                self.assertEqual(gemini_copy.request_copy("private-prompt", items, "titles"), {})
                self.assertEqual(post.called, should_call)
            output = log.getvalue()
            if reason:
                self.assertIn("(" + reason + ")", output)
            else:
                self.assertEqual(output, "")
            self.assertNotIn("private-", output)
        check({}, data, {}, "", False)
        check(dict(cfg, LLM_MODEL="gemini-汉"), data, {}, "invalid_config", False)
        check(cfg, [], {}, "input_limits", False)
        check(cfg, data * 2, {}, "invalid_items", False)
        check(cfg, [{"id": "x", "question": "x"*10001}], {}, "input_limits", False)
        check(cfg, data, {"choices":[{"finish_reason": "length"}]}, "incomplete_response", True)
        check(cfg, data, {"choices":[{"message":{"content":json.dumps({"titles":{"wrong": "private-fake"}})}}]}, "response_schema", True)
        check(cfg, data, {"choices":[None]}, "response_schema", True)
        log = io.StringIO()
        with patch.dict(os.environ, cfg, clear=True), redirect_stderr(log), patch.object(
                gemini_copy.http_utils, "post_json", side_effect=RuntimeError("private-provider-error")):
            self.assertEqual(gemini_copy.request_copy("private-prompt", data, "titles"), {})
        self.assertIn("(provider_error)", log.getvalue())
        self.assertNotIn("private-", log.getvalue())

    def test_zero_width_bidi_and_control_chars_are_not_display_copy(self):
        self.assertTrue(gemini_copy.plain_zh("可读中文标题", low=4, high=56))
        for ch in ("\u200b", "\u202e", "\ufeff", "\x00", "\u0085"):
            self.assertFalse(gemini_copy.plain_zh("可读" + ch + "中文标题", low=4, high=56))

    def test_metadata_control_chars_block_before_upload(self):
        self.assertEqual(youtube_metadata.normalize("比较 < 50", "甲\r\n乙\t丙"), ("比较 ＜ 50", "甲\n乙\t丙"))
        for code in ("\x00", "\x1b", "\x7f"):
            with self.assertRaisesRegex(ValueError, "control characters"):
                youtube_metadata.normalize("标题" + code + "文字", "描述")
            with self.assertRaisesRegex(ValueError, "control characters"):
                youtube_metadata.normalize("标题", "描述" + code + "文字")
        with self.assertRaisesRegex(ValueError, "control characters"):
            youtube_metadata.normalize("多行\n标题", "描述")

    def test_paid_copy_credentials_only_reach_approved_workflows(self):
        root = Path(__file__).resolve().parents[2] / ".github" / "workflows"
        owners = {p.stem for p in root.glob("*.yml") if "secrets.LLM_API_KEY" in p.read_text() or "secrets.OPENAI_API_KEY" in p.read_text()}
        self.assertEqual(owners, {"daily-book", "tech-pol-odds"})


if __name__ == "__main__":
    unittest.main()
