from __future__ import annotations

import io
import json
import math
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

import daily_risk
import generate_daily_short
import generate_media
import youtube_upload


ET = ZoneInfo("America/New_York")


def _sample_payload(market_date: str = "2026-11-27", qqq_date: str | None = None) -> dict:
    qqq_d = qqq_date or market_date
    data = {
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
        "trend": {
            "symbol": "QQQ", "source": "Yahoo Finance", "date": market_date,
            "close": 640.0, "sma200": 686.0, "gap_pct": -6.71, "change_1d_pct": 1.2,
            "drawdown_pct": -15.8, "below": True, "previous_below": True,
            "chart": {
                "dates": [d.date().isoformat() for d in pd.bdate_range(end=market_date, periods=252)],
                "close": [round(600 + i * 0.4 - (i > 200) * (i - 200), 2) for i in range(252)],
                "sma200": [round(590 + i * 0.35, 2) for i in range(252)],
            },
        },
        "risk_record": None,
    }
    data["valuation"]["nasdaq100"].update(scored=False, suspect=False, history_percentile=8.0, previous={"value": 16.58, "signal": "偏买"})
    data["valuation"]["etfs"] = [
        {"etf": etf, "name": daily_risk.ETF_NAMES[etf], "forward_pe": pe}
        for etf, pe in (("MAGS", 21.9), ("QQQ", 16.8198), ("OEF", 16.1), ("XLK", 14.4), ("SPMO", 12.6), ("SOXX", 11.9))
    ]
    data["volatility"]["vix"]["previous"] = {"value": 25.1, "percentile_3y": 93.0, "signal": "偏买"}
    data["volatility"]["vxn"]["previous"] = {"value": 34.0, "percentile_3y": 97.6, "signal": "偏买"}
    return _with_signals(data)


def _with_signals(data: dict) -> dict:
    parts = data["volatility"], data["macro"], data["valuation"]
    data["signals"] = daily_risk.build_signals(*parts, data["trend"])
    data["indicators"] = daily_risk.build_indicators(*parts)
    data["highlight"] = daily_risk.build_highlight(data["signals"], data["indicators"], data["trend"])
    return data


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
            elif "dt=2026-11-25" in url:
                resp.text = "<td>EQUITY PUT/CALL RATIO</td><td>0.54</td>"
            else:
                resp.text = "No stats"
            return resp

        # Monday 07:43 ET -> cutoff is Sunday 2026-11-29; should skip Sun & Sat and hit Friday 2026-11-27 first.
        monday_morning = datetime(2026, 11, 30, 7, 43, tzinfo=ET)
        with mock.patch.object(daily_risk, "get", side_effect=fake_get):
            result = daily_risk.fetch_put_call(now=monday_morning)

        self.assertEqual(result["date"], "2026-11-27")
        self.assertEqual(result["value"], 0.63)
        # The comparison goes to Wednesday 11-25: Thursday was Thanksgiving.
        self.assertEqual(result["previous"], {"value": 0.54, "signal": "偏卖"})
        self.assertEqual(len(visited), 2)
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
            "2026-11-30", data["volatility"], data["macro"], data["valuation"], data["trend"], now=now_et
        )
        self.assertEqual(gate["status"], "pass")
        self.assertEqual(gate["source_age_days_vs_market_date"]["QQQ Forward PE"], -1)

        # Missing required indicator must fail closed.
        broken = _sample_payload(market_date="2026-11-30")
        broken["valuation"]["nasdaq100"]["forward_pe"] = None
        with self.assertRaisesRegex(RuntimeError, "QQQ Forward PE"):
            daily_risk.validate_publish_quality(
                "2026-11-30", broken["volatility"], broken["macro"], broken["valuation"], broken["trend"], now=now_et
            )

        # Low coverage must fail closed.
        low_cov = _sample_payload(market_date="2026-11-30")
        low_cov["valuation"]["nasdaq100"]["forward_pe_coverage"] = 0.25
        with self.assertRaisesRegex(RuntimeError, "coverage"):
            daily_risk.validate_publish_quality(
                "2026-11-30", low_cov["volatility"], low_cov["macro"], low_cov["valuation"], low_cov["trend"], now=now_et
            )

        # The risk light needs that session's QQQ close, not yesterday's.
        stale = _sample_payload(market_date="2026-11-30")
        stale["trend"]["date"] = "2026-11-27"
        with self.assertRaisesRegex(RuntimeError, "200-day trend is stale"):
            daily_risk.validate_publish_quality(
                "2026-11-30", stale["volatility"], stale["macro"], stale["valuation"], stale["trend"], now=now_et
            )

    def test_holiday_bars_do_not_create_a_market_date(self) -> None:
        # Yahoo printed a ^VIX bar on Thanksgiving 2026-11-26 while cash equities were closed.
        series = pd.Series([25.0, 26.8, 24.0], index=pd.to_datetime(["2026-11-25", "2026-11-26", "2026-11-27"]))
        holiday = daily_risk.filter_completed_bars(series, now=datetime(2026, 11, 26, 17, 0, tzinfo=ET))
        self.assertEqual(holiday.index[-1].date(), date(2026, 11, 25))
        after = daily_risk.filter_completed_bars(series, now=datetime(2026, 11, 27, 17, 0, tzinfo=ET))
        self.assertEqual([d.day for d in after.index], [25, 27])
        for closed in (date(2026, 4, 3), date(2026, 6, 19), date(2026, 7, 3), date(2026, 12, 25), date(2027, 7, 5)):
            self.assertFalse(daily_risk.is_session(closed), closed)
        # 2028-01-01 is a Saturday: NYSE does not observe it on Friday.
        self.assertTrue(daily_risk.is_session(date(2027, 12, 31)))
        self.assertTrue(daily_risk.is_last_session_of_week(date(2026, 12, 24)))
        self.assertFalse(daily_risk.is_last_session_of_week(date(2026, 12, 23)))

    def test_close_series_uses_official_quote_when_daily_bar_is_blank(self) -> None:
        ticker = mock.Mock()
        ticker.history.return_value = pd.DataFrame(
            {"Close": [677.99, float("nan")]}, index=pd.to_datetime(["2026-12-21", "2026-12-22"])
        )
        closed = datetime(2026, 12, 22, 16, 0, tzinfo=ET).timestamp()
        now, day = datetime(2026, 12, 22, 17, 0, tzinfo=ET), date(2026, 12, 22)
        with mock.patch.object(daily_risk.yf, "Ticker", return_value=ticker):
            ticker.get_history_metadata.return_value = {"regularMarketTime": closed, "regularMarketPrice": 669.19}
            series = daily_risk.close_series("QQQ", now=now, session_day=day, retry_seconds=0)
            self.assertEqual((series.index[-1].date(), float(series.iloc[-1])), (day, 669.19))
            # An intraday or older quote is not a close.
            ticker.get_history_metadata.return_value["regularMarketTime"] = closed - 3600
            with self.assertRaisesRegex(RuntimeError, "not available yet"):
                daily_risk.close_series("QQQ", now=now, session_day=day, retry_seconds=0)

    def test_coverage_tolerates_rounded_weights(self) -> None:
        self.assertEqual(daily_risk._coverage(1.0019), 1.0)
        self.assertEqual(daily_risk._coverage(96.6), 0.966)
        self.assertIsNone(daily_risk._coverage(1.2))

    def test_forward_pe_glitch_is_flagged_and_etfs_ranked(self) -> None:
        dates = pd.bdate_range("2026-11-10", periods=8)
        rows = [
            {"Date": d, "ETF": etf, "PE Ratio": 26.0, "Forward PE": pe, "PE coverage": 1.0019, "Forward PE coverage": 1.0019}
            for etf, base, last in (("QQQ", 17.0, 13.3), ("MAGS", 21.0, 21.5), ("SOXX", 12.0, 12.1))
            for d, pe in zip(dates, [base] * 7 + [last])
        ]
        with mock.patch.object(daily_risk, "_latest_pe_source", return_value=("url", "a" * 40)):
            with mock.patch.object(daily_risk, "get", return_value=mock.Mock(content=b"")):
                with mock.patch.object(daily_risk.pd, "read_excel", return_value=pd.DataFrame(rows)):
                    result = daily_risk._fetch_qqq_pe_once()
        qqq = result["nasdaq100"]
        self.assertTrue(qqq["suspect"])
        self.assertFalse(qqq["scored"])
        self.assertEqual([x["etf"] for x in result["etfs"]], ["MAGS", "SOXX"])

    def test_risk_level_counts_trend_and_vix(self) -> None:
        self.assertEqual(daily_risk.risk_signal(40, False)[0], "低")
        self.assertEqual(daily_risk.risk_signal(80, False)[0], "中")
        self.assertEqual(daily_risk.risk_signal(40, True)[0], "中")
        self.assertEqual(daily_risk.risk_signal(75, True)[0], "高")

    def test_opportunity_merges_volatility_and_holds_back_forward_pe(self) -> None:
        data = _sample_payload()
        opportunity = data["signals"]["opportunity"]
        # VIX+VXN count once, Fear & Greed adds one, 10Y takes one away; PE history is still too short.
        self.assertEqual((opportunity["score"], opportunity["level"]), (1, "中"))
        self.assertNotIn("forward_pe", opportunity["votes"])
        self.assertEqual(data["signals"]["risk"]["level"], "高")

        data["valuation"]["nasdaq100"]["scored"] = True
        opportunity = _with_signals(data)["signals"]["opportunity"]
        self.assertEqual((opportunity["score"], opportunity["level"]), (2, "高"))

    def test_highlight_prefers_a_risk_change_over_extremes(self) -> None:
        data = _sample_payload()
        self.assertEqual(data["highlight"]["title"], "10年美债 4.94%")
        data["trend"]["previous_below"] = False
        self.assertEqual(_with_signals(data)["highlight"]["title"], "风险升到“高”")

    def test_risk_record_measures_later_drawdowns(self) -> None:
        days = pd.bdate_range("2015-01-01", periods=2600)
        qqq = pd.Series([100 + 20 * math.sin(i / 90) for i in range(2600)], index=days)
        vix = pd.Series([20 - 8 * math.sin(i / 90) + (i % 7) for i in range(2600)], index=days)
        record = daily_risk.risk_record(qqq, vix)
        self.assertEqual([x["level"] for x in record["levels"]], ["低", "中", "高"])
        self.assertTrue(all(0 <= x["drop_probability"] <= 100 for x in record["levels"]))


class MediaAndShortTests(unittest.TestCase):
    def test_number_and_date_wording(self) -> None:
        self.assertEqual(generate_media.number(-0.4, 0), "0")
        self.assertEqual(generate_media.number(None), "--")
        self.assertEqual(generate_media.date_label("2026-12-22"), "12月22日 周二")

    def test_render_cards_for_every_risk_level(self) -> None:
        """Real browser render; generate_media raises on overflow, overlap or a missing font."""
        high = _sample_payload()
        low = _sample_payload()
        low["volatility"]["vix"].update(percentile_3y=8.0, signal="偏卖")
        low["trend"].update(below=False, previous_below=True, gap_pct=12.34, drawdown_pct=0.0, close=1234.56)
        low["macro"]["fear_greed"].update(value=None, signal="中立")
        low["macro"]["aaii_sentiment"].update(bull_bear_spread=28.4, signal="偏卖")
        low["macro"]["gold_copper_ratio"].update(value=1032.4, previous={"value": 1010.2, "percentile_3y": 80.0, "signal": "偏买"})
        low["risk_record"] = {
            "since": 2002, "horizon": 60, "drop_pct": -10.0,
            "levels": [{"level": x, "sessions": 900, "drop_probability": p} for x, p in (("低", 12.9), ("中", 21.1), ("高", 34.9))],
        }
        _with_signals(low)
        self.assertEqual((high["signals"]["risk"]["level"], low["signals"]["risk"]["level"]), ("高", "低"))
        for data in (high, low):
            with tempfile.TemporaryDirectory() as tmp:
                cards = generate_media.render(data, Path(tmp))
                generate_daily_short.validate_cards(cards)

    def test_layout_check_blocks_overflowing_text(self) -> None:
        data = _sample_payload()
        data["indicators"][0]["state"] = "这是一个长到放不下的状态说明文字"
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "layout check failed"):
                generate_media.render(data, Path(tmp))

    def test_build_title_description_roundtrips_with_youtube_parser(self) -> None:
        data = _sample_payload("2026-11-30")
        title, _desc, content = generate_daily_short.build_title_description(data)
        with tempfile.TemporaryDirectory() as tmp:
            meta_path = Path(tmp) / "title_description.txt"
            meta_path.write_text(content, encoding="utf-8")
            parsed_title, parsed_desc = youtube_upload.parse_metadata(meta_path)
        self.assertEqual(parsed_title, title)
        self.assertIn("#Shorts", parsed_title)
        self.assertIn("美股风险高、机会中", parsed_title)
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
