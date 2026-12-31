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
               "LLM_MODEL": "gemini-helium", "LLM_REASONING_EFFORT": "medium"}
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

    def test_free_first_then_paid_only_when_needed(self):
        from requests import HTTPError, Timeout
        cfg = {"LLM_FREE_API_KEY": "private-free", "LLM_API_KEY": "private-paid",
               "LLM_BASE_URL": gemini_copy.BASE, "LLM_MODEL": "gemini-helium"}
        data = [{"id": "private-id", "question": "private-question"}]
        expected = {"private-id": "一条合格的中文文案"}
        ok = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"titles": expected})}}]}
        bad = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"titles": {"wrong": "private-invalid"}})}}]}
        cases = [
            ("free success", {}, [ok], ["free"], expected),
            ("429", {}, [HTTPError("429 private-error"), ok], ["free", "paid"], expected),
            ("timeout", {}, [Timeout("private-error"), ok], ["free", "paid"], expected),
            ("schema", {}, [bad, ok], ["free", "paid"], expected),
            ("truncated", {}, [{"choices": [{"finish_reason": "length"}]}, ok], ["free", "paid"], expected),
            ("both unavailable", {}, [Timeout(), HTTPError()], ["free", "paid"], {}),
            ("both invalid", {}, [bad, bad], ["free", "paid"], {}),
            ("no free", {"LLM_FREE_API_KEY": " "}, [ok], ["paid"], expected),
            ("free only", {"LLM_API_KEY": ""}, [ok], ["free"], expected),
            ("no paid fallback", {"LLM_API_KEY": " "}, [bad], ["free"], {}),
            ("no keys", {"LLM_FREE_API_KEY": " ", "LLM_API_KEY": ""}, [], [], {}),
            ("shared credential", {"LLM_FREE_API_KEY": " private-paid "}, [], [], {}),
            ("wrong origin", {"LLM_BASE_URL": "https://example.org"}, [], [], {}),
            ("wrong model", {"LLM_MODEL": "gemini-not-helium"}, [], [], {}),
            ("paid cannot escalate", {"LLM_REASONING_EFFORT": "xhigh"}, [], [], {}),
        ]
        for label, env, responses, tiers, wanted in cases:
            with self.subTest(label=label), patch.dict(os.environ, cfg | env, clear=True), \
                    patch.object(gemini_copy.http_utils, "post_json", side_effect=responses) as post:
                log = io.StringIO()
                with redirect_stderr(log):
                    self.assertEqual(gemini_copy.request_copy("private-prompt", data, "titles"), wanted)
                self.assertNotIn("private-", log.getvalue())
                self.assertEqual(len(post.call_args_list), len(tiers))
                for call, tier in zip(post.call_args_list, tiers):
                    args = call.kwargs
                    self.assertEqual(call.args, (gemini_copy.BASE + "/chat/completions",))
                    self.assertEqual(args["headers"], {"Authorization": "Bearer private-" + tier})
                    self.assertEqual(args["max_attempts"], 1)
                    self.assertIs(args["allow_redirects"], False)
                    body = args["json_body"]
                    self.assertEqual(body["model"], "gemini-helium")
                    self.assertEqual((body["reasoning_effort"], body["max_tokens"], args["timeout"]),
                                     ("xhigh", 16384, 120.0) if tier == "free" else ("medium", 4096, 30.0))

    def test_zero_width_bidi_and_control_chars_are_not_display_copy(self):
        self.assertTrue(gemini_copy.plain_zh("可读中文标题", low=4, high=56))
        for ch in ("\u200b", "\u202e", "\ufeff", "\x00", "\u0085"):
            self.assertFalse(gemini_copy.plain_zh("可读" + ch + "中文标题", low=4, high=56))

    def test_metadata_control_chars_are_cleaned_before_upload(self):
        self.assertEqual(youtube_metadata.normalize("比较 < 50", "甲\r\n乙\t丙"), ("比较 ＜ 50", "甲\n乙\t丙"))
        for code in ("\x00", "\x1b", "\x7f"):
            self.assertEqual(youtube_metadata.normalize("标题" + code + "文字", "描述" + code + "文字"),
                             ("标题文字", "描述文字"))
        self.assertEqual(youtube_metadata.normalize("多行\n 标题\t空格", "甲\r乙\t丙"),
                         ("多行 标题 空格", "甲\n乙\t丙"))
        with self.assertRaisesRegex(ValueError, "empty"):
            youtube_metadata.normalize("\x00\r\n\t\x7f", "描述")

    def test_copy_credentials_only_reach_approved_workflows(self):
        root = Path(__file__).resolve().parents[2] / ".github" / "workflows"
        owners = {p.stem for p in root.glob("*.yml") if "secrets.LLM_API_KEY" in p.read_text() or "secrets.OPENAI_API_KEY" in p.read_text()}
        self.assertEqual(owners, {"daily-book", "tech-pol-odds"})
        free_owners = {p.stem for p in root.glob("*.yml") if "secrets.LLM_FREE_API_KEY" in p.read_text()}
        self.assertEqual(free_owners, owners)


if __name__ == "__main__":
    unittest.main()
