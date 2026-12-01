from __future__ import annotations

import io
import json
import os
import struct
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from PIL import Image

import daily_risk
import generate_daily_short
import generate_media
import youtube_upload


ET = ZoneInfo("America/New_York")


def _sample_payload(market_date: str = "2026-11-27", qqq_date: str | None = None) -> dict:
    qqq_d = qqq_date or market_date
    return {
        "market_date": market_date,
        "generated_at": "2026-11-28T03:43:35+00:00",
        "volatility": {
            "vix": {
                "label": "VIX",
                "market": "标普500",
                "source_symbol": "^VIX",
                "value": 23.81,
                "percentile_1y": 88.19,
                "percentile_3y": 91.55,
                "percentile_5y": 81.64,
                "date": market_date,
                "source": "Yahoo Finance",
                "signal": "偏买",
                "explanation": "VIX位于过去3年高位，恐慌偏高，反向信号偏买",
            },
            "vxn": {
                "label": "VXN",
                "market": "纳斯达克100",
                "source_symbol": "^VXN",
                "value": 33.34,
                "percentile_1y": 96.41,
                "percentile_3y": 97.35,
                "percentile_5y": 91.39,
                "date": market_date,
                "source": "Yahoo Finance",
                "signal": "偏买",
                "explanation": "VXN位于过去3年高位，恐慌偏高，反向信号偏买",
            },
        },
        "macro": {
            "equity_put_call": {
                "value": 0.58,
                "date": market_date,
                "source": "Cboe",
                "signal": "中立",
                "explanation": "Put/Call处于中性区间",
            },
            "fear_greed": {
                "value": 24.89,
                "rating": "extreme fear",
                "date": market_date,
                "source": "CNN Fear & Greed",
                "signal": "偏买",
                "explanation": "处于极度恐惧区间，反向信号偏买",
            },
            "aaii_sentiment": {
                "bullish": 37.1,
                "neutral": 17.5,
                "bearish": 45.4,
                "bull_bear_spread": -8.3,
                "date": "2026-11-25",
                "frequency": "weekly",
                "source": "AAII Sentiment Survey",
                "source_url": daily_risk.AAII_URL,
                "signal": "中立",
                "explanation": "AAII Bull-Bear Spread未进入极端区间",
            },
            "gold_copper_ratio": {
                "value": 655.0308,
                "date": market_date,
                "source": "Yahoo Finance GC=F / HG=F",
                "percentile_1y": 24.7,
                "percentile_3y": 54.37,
                "percentile_5y": 72.58,
                "signal": "中立",
                "explanation": "黄金/铜比位于过去3年中性区间",
                "note": "绝对值受期货报价单位影响，综合判断只使用历史百分位。",
            },
            "treasury_10y": {
                "value": 4.936,
                "unit": "percent",
                "date": market_date,
                "source": "Yahoo Finance ^TNX",
                "percentile_1y": 82.07,
                "percentile_3y": 94.03,
                "percentile_5y": 96.25,
                "signal": "偏卖",
                "explanation": "10年美债收益率位于过去3年高位，对估值偏不利",
            },
        },
        "valuation": {
            "nasdaq100": {
                "market": "纳斯达克100",
                "trailing_pe": 25.4879,
                "forward_pe": 16.8198,
                "source_symbol": "QQQ",
                "is_etf_proxy": True,
                "pe_coverage": 0.9925,
                "forward_pe_coverage": 0.9925,
                "pe_date": qqq_d,
                "forward_pe_date": qqq_d,
                "date": qqq_d,
                "source": "weekly-etf-report / ETF_PE_history.xlsx",
                "source_commit": "a" * 40,
                "signal": "偏买",
                "explanation": "纳斯达克100 Forward PE偏低，估值相对便宜",
            }
        },
        "overall_signal": {
            "result": "偏买",
            "score": 3,
            "buy_count": 4,
            "neutral_count": 3,
            "sell_count": 1,
            "available_count": 8,
            "missing_count": 0,
        },
    }


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


class DailyRiskTests(unittest.TestCase):
    def test_completed_bar_filtering_drops_premarket_and_future_bars(self) -> None:
        series = pd.Series(
            [18.1, 19.2, 20.3],
            index=pd.to_datetime(["2026-11-27", "2026-11-30", "2026-12-01"]),
        )
        # Reproduces 2026-12-01 05:25 ET delayed cron / 07:43 ET morning recovery:
        # ^VIX already prints a 2026-12-01 pre-market bar, which must be dropped.
        premarket = datetime(2026, 12, 1, 5, 25, tzinfo=ET)
        filtered = daily_risk.filter_completed_bars(series, now=premarket)
        self.assertEqual(filtered.index[-1].date(), date(2026, 11, 30))

        # Intraday at 11:30 ET must also stay on prior completed session.
        intraday = datetime(2026, 12, 1, 11, 30, tzinfo=ET)
        filtered_midday = daily_risk.filter_completed_bars(series, now=intraday)
        self.assertEqual(filtered_midday.index[-1].date(), date(2026, 11, 30))

        # Post-close at 17:00 ET keeps 2026-12-01, drops any future 2026-12-02 bar.
        series_future = pd.concat(
            [series, pd.Series([21.0], index=pd.to_datetime(["2026-12-02"]))]
        )
        post_close = datetime(2026, 12, 1, 17, 0, tzinfo=ET)
        filtered_close = daily_risk.filter_completed_bars(series_future, now=post_close)
        self.assertEqual(filtered_close.index[-1].date(), date(2026, 12, 1))

        # Sunday evening Globex futures printing Monday date must be dropped.
        sunday_evening = datetime(2026, 11, 29, 19, 0, tzinfo=ET)
        filtered_sunday = daily_risk.filter_completed_bars(series, now=sunday_evening)
        self.assertEqual(filtered_sunday.index[-1].date(), date(2026, 11, 27))

    def test_close_series_retries_transient_empty_yahoo_response(self) -> None:
        empty_df = pd.DataFrame()
        valid_df = pd.DataFrame(
            {"Close": [20.1, 21.5]},
            index=pd.to_datetime(["2026-11-30", "2026-12-01"]),
        )
        ticker_mock = mock.Mock()
        ticker_mock.history.side_effect = [empty_df, valid_df]
        premarket = datetime(2026, 12, 1, 7, 43, tzinfo=ET)

        with mock.patch.object(daily_risk.yf, "Ticker", return_value=ticker_mock):
            with mock.patch.object(daily_risk.time, "sleep"):
                series = daily_risk.close_series("^VIX", now=premarket, attempts=3, retry_seconds=0)

        self.assertEqual(ticker_mock.history.call_count, 2)
        self.assertEqual(series.index[-1].date(), date(2026, 11, 30))
        self.assertAlmostEqual(float(series.iloc[-1]), 20.1)

    def test_fetch_put_call_skips_weekends_and_anchors_to_eastern(self) -> None:
        visited: list[str] = []

        def fake_get(url: str, headers=None):
            visited.append(url)
            resp = mock.Mock()
            if "dt=2026-11-27" in url:
                resp.text = "<td>EQUITY PUT/CALL RATIO</td><td>0.63</td>"
            else:
                resp.text = "No stats"
            return resp

        # Monday 07:43 ET -> cutoff is Sunday 2026-11-29; should skip Sun & Sat and hit Friday 2026-11-27 first.
        monday_morning = datetime(2026, 11, 30, 7, 43, tzinfo=ET)
        with mock.patch.object(daily_risk, "get", side_effect=fake_get):
            result = daily_risk.fetch_put_call(now=monday_morning)

        self.assertEqual(result["date"], "2026-11-27")
        self.assertEqual(result["value"], 0.63)
        self.assertEqual(len(visited), 1)
        self.assertIn("dt=2026-11-27", visited[0])

    def test_fetch_fear_greed_converts_utc_timestamp_to_eastern_date(self) -> None:
        # 2026-11-28 00:30 UTC is still 2026-11-27 19:30 EST.
        ts_ms = int(datetime(2026, 11, 28, 0, 30, tzinfo=timezone.utc).timestamp() * 1000)
        resp = mock.Mock()
        resp.json.return_value = {
            "fear_and_greed": {
                "timestamp": ts_ms,
                "score": 21.4,
                "rating": "extreme fear",
            }
        }
        with mock.patch.object(daily_risk, "get", return_value=resp):
            result = daily_risk.fetch_fear_greed()
        self.assertEqual(result["date"], "2026-11-27")
        self.assertEqual(result["signal"], "偏买")

    def test_parse_aaii_and_eastern_age_check(self) -> None:
        sample_html = (
            "<html><body>This week's results Week ending November 25, 2026 "
            "Bullish 37.1% Neutral 17.5% Bearish 45.4% Cast your vote</body></html>"
        )
        resp = mock.Mock(text=sample_html)
        now_et = datetime(2026, 11, 27, 22, 30, tzinfo=ET)
        with mock.patch.object(daily_risk, "get", return_value=resp):
            result = daily_risk.fetch_aaii(now=now_et)
        self.assertEqual(result["date"], "2026-11-25")
        self.assertEqual(result["bull_bear_spread"], -8.3)
        self.assertEqual(result["signal"], "中立")

    def test_latest_pe_source_uses_github_token_when_present(self) -> None:
        sha = "1" * 40
        resp = mock.Mock()
        resp.json.return_value = [{"sha": sha}]
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_test_token"}, clear=False):
            with mock.patch.object(daily_risk, "get", return_value=resp) as mocked_get:
                url, resolved = daily_risk._latest_pe_source()
        self.assertEqual(resolved, sha)
        self.assertIn(f"/{sha}/", url)
        passed_headers = mocked_get.call_args.kwargs["headers"]
        self.assertEqual(passed_headers["Authorization"], "Bearer ghs_test_token")

    def test_fetch_qqq_pe_retries_and_uses_env_config(self) -> None:
        calls = {"count": 0}
        good_payload = _sample_payload("2026-11-30")["valuation"]

        def flaky_once(market_date=None):
            calls["count"] += 1
            if calls["count"] < 2:
                raise RuntimeError("stale")
            return good_payload

        with mock.patch.dict(
            os.environ,
            {"QQQ_PE_ATTEMPTS": "3", "QQQ_PE_RETRY_SECONDS": "0"},
            clear=False,
        ):
            with mock.patch.object(daily_risk, "_fetch_qqq_pe_once", side_effect=flaky_once):
                result = daily_risk.fetch_qqq_pe(market_date="2026-11-30")

        self.assertEqual(calls["count"], 2)
        self.assertEqual(result["nasdaq100"]["date"], "2026-11-30")

    def test_validate_publish_quality_allows_morning_recovery_and_blocks_missing(self) -> None:
        # Next-morning recovery on 2026-12-01 07:43 ET for 2026-11-30 market close,
        # while upstream ETF_PE_history.xlsx stamped 2026-12-01 during its morning recovery.
        data = _sample_payload(market_date="2026-11-30", qqq_date="2026-12-01")
        data["macro"]["aaii_sentiment"]["date"] = "2026-11-25"
        now_et = datetime(2026, 12, 1, 7, 43, tzinfo=ET)
        gate = daily_risk.validate_publish_quality(
            "2026-11-30", data["volatility"], data["macro"], data["valuation"], now=now_et
        )
        self.assertEqual(gate["status"], "pass")
        self.assertEqual(gate["source_age_days_vs_market_date"]["QQQ Forward PE"], -1)

        # Missing required indicator must fail closed.
        broken = _sample_payload(market_date="2026-11-30")
        broken["valuation"]["nasdaq100"]["forward_pe"] = None
        with self.assertRaisesRegex(RuntimeError, "QQQ Forward PE"):
            daily_risk.validate_publish_quality(
                "2026-11-30", broken["volatility"], broken["macro"], broken["valuation"], now=now_et
            )

        # Low coverage must fail closed.
        low_cov = _sample_payload(market_date="2026-11-30")
        low_cov["valuation"]["nasdaq100"]["forward_pe_coverage"] = 0.25
        with self.assertRaisesRegex(RuntimeError, "coverage"):
            daily_risk.validate_publish_quality(
                "2026-11-30", low_cov["volatility"], low_cov["macro"], low_cov["valuation"], now=now_et
            )

    def test_overall_signal_aggregation(self) -> None:
        data = _sample_payload()
        summary = daily_risk.overall(data["volatility"], data["macro"], data["valuation"])
        self.assertEqual(summary["result"], "偏买")
        self.assertEqual(summary["score"], 3)
        self.assertEqual(summary["buy_count"], 4)
        self.assertEqual(summary["neutral_count"], 3)
        self.assertEqual(summary["sell_count"], 1)


class MediaAndShortTests(unittest.TestCase):
    def test_percentile_formatting_and_caches(self) -> None:
        self.assertEqual(generate_media.pct(0.0), "P0")
        self.assertEqual(generate_media.pct(100.0), "P100")
        self.assertEqual(generate_media.pct(1.19), "P1.2")
        self.assertEqual(generate_media.pct(98.76), "P98.8")
        self.assertEqual(generate_media.pct(50.4), "P50")
        self.assertEqual(generate_media.pct(None), "P--")
        self.assertIs(generate_media.ft(24, True), generate_media.ft(24, True))
        self.assertIsNot(generate_media.bg(), generate_media.bg())

    def test_render_four_cards_and_validate_layout(self) -> None:
        data = _sample_payload()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            cards = [out_dir / name for name in generate_daily_short.EXPECTED_CARD_NAMES]
            generate_media.render_volatility(data, cards[0])
            generate_media.render_sentiment(data, cards[1])
            generate_media.render_macro(data, cards[2])
            generate_media.render_summary(data, cards[3])
            generate_daily_short.validate_cards(cards)
            for card in cards:
                with Image.open(card) as im:
                    self.assertEqual(im.size, (1080, 1920))
                    self.assertEqual(im.mode, "RGB")

    def test_build_title_description_roundtrips_with_youtube_parser(self) -> None:
        data = _sample_payload("2026-11-30")
        title, _desc, content = generate_daily_short.build_title_description(data)
        with tempfile.TemporaryDirectory() as tmp:
            meta_path = Path(tmp) / "title_description.txt"
            meta_path.write_text(content, encoding="utf-8")
            parsed_title, parsed_desc = youtube_upload.parse_metadata(meta_path)
        self.assertEqual(parsed_title, title)
        self.assertIn("#Shorts", parsed_title)
        self.assertIn("#Shorts", parsed_desc)

    def test_assert_faststart_parses_top_level_mp4_boxes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.mp4"
            good.write_bytes(
                _mp4_box(b"ftyp", b"isom")
                + _mp4_box(b"moov", b"header")
                + _mp4_box(b"mdat", b"video-bytes")
            )
            generate_daily_short.assert_faststart(good)

            # Even if mdat payload contains literal b"moov", top-level order is mdat -> moov and must fail.
            bad = Path(tmp) / "bad.mp4"
            bad.write_bytes(
                _mp4_box(b"ftyp", b"isom")
                + _mp4_box(b"mdat", b"fake-moov-inside-mdat")
                + _mp4_box(b"moov", b"real-moov-at-end")
            )
            with self.assertRaisesRegex(RuntimeError, "faststart"):
                generate_daily_short.assert_faststart(bad)


class YouTubeUploadTests(unittest.TestCase):
    def test_parse_metadata_validates_length_after_appending_shorts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            # 95 chars + " #Shorts" (8 chars) = 103 > 100 -> must fail.
            meta.write_text(f"TITLE\n{'A' * 95}\n\nDESCRIPTION\nBody", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "too long"):
                youtube_upload.parse_metadata(meta)

    def test_github_api_retries_transient_503(self) -> None:
        bad = mock.Mock(status_code=503, content=b"")
        good = mock.Mock(status_code=200, content=b'{"ok": true}')
        good.json.return_value = {"ok": True}
        with mock.patch.dict(
            os.environ,
            {"GITHUB_TOKEN": "tok", "GITHUB_REPOSITORY": "owner/repo"},
            clear=False,
        ):
            with mock.patch.object(youtube_upload.requests, "request", side_effect=[bad, good]) as req:
                with mock.patch.object(youtube_upload.time, "sleep"):
                    res = youtube_upload._github_api("GET", "contents/upload_state.json")
        self.assertEqual(res, {"ok": True})
        self.assertEqual(req.call_count, 2)

    def test_update_upload_state_entry_reconciles_409_conflict(self) -> None:
        conflict_resp = mock.Mock(status_code=409)
        conflict_err = requests.HTTPError("409 Conflict", response=conflict_resp)
        fresh_state = {"version": 1, "uploads": {"other:2026-11-29": {"status": "confirmed"}}}

        with mock.patch.object(
            youtube_upload, "save_upload_state", side_effect=[conflict_err, "new-sha-2"]
        ) as save_mock:
            with mock.patch.object(
                youtube_upload, "load_upload_state", return_value=(fresh_state, "fresh-sha")
            ):
                state, sha = youtube_upload.update_upload_state_entry(
                    {"version": 1, "uploads": {}},
                    "stale-sha",
                    "finance:2026-11-30",
                    {"status": "confirmed", "video_id": "abc123"},
                    "Confirm",
                )
        self.assertEqual(sha, "new-sha-2")
        self.assertEqual(save_mock.call_count, 2)
        self.assertIn("other:2026-11-29", state["uploads"])
        self.assertEqual(state["uploads"]["finance:2026-11-30"]["video_id"], "abc123")

    def test_check_upload_ledger_handles_new_confirmed_and_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "latest_data.json"
            data_path.write_text(json.dumps({"market_date": "2026-11-30"}), encoding="utf-8")

            with mock.patch.object(
                youtube_upload, "load_upload_state", return_value=({"version": 1, "uploads": {}}, None)
            ):
                summary = youtube_upload.check_upload_ledger(data_path)
            self.assertEqual(summary["status"], "new")

            confirmed_state = {
                "version": 1,
                "uploads": {"finance:2026-11-30": {"status": "confirmed", "video_id": "vid123"}},
            }
            with mock.patch.object(
                youtube_upload, "load_upload_state", return_value=(confirmed_state, "sha")
            ):
                summary = youtube_upload.check_upload_ledger(data_path)
            self.assertEqual(summary["status"], "confirmed")
            self.assertEqual(summary["video_id"], "vid123")

            pending_state = {
                "version": 1,
                "uploads": {"finance:2026-11-30": {"status": "pending", "run_id": "999"}},
            }
            with mock.patch.object(
                youtube_upload, "load_upload_state", return_value=(pending_state, "sha")
            ):
                with self.assertRaisesRegex(RuntimeError, "pending"):
                    youtube_upload.check_upload_ledger(data_path)


if __name__ == "__main__":
    unittest.main()
