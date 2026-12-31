from __future__ import annotations

import subprocess
import io
import json
import math
import os
import struct
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import pandas as pd
from googleapiclient.errors import HttpError

CHANNEL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(CHANNEL_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import daily_risk
import generate_daily_short
import generate_media
from shared import video_utils, youtube_upload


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
    def test_strict_vix_cutoff_retries_for_real_close_not_cash_close(self):
        day = date(2026, 12, 22)
        clock = datetime(2026, 12, 22, 17, 15, tzinfo=ET)
        ticker = mock.Mock()
        old = pd.DataFrame({"Close": [17.25]}, index=pd.to_datetime(["2026-12-21"]))
        updated = pd.DataFrame({"Close": [17.25, 18.75]}, index=pd.to_datetime(["2026-12-21", "2026-12-22"]))
        ticker.history.side_effect = [old, updated]
        ticker.get_history_metadata.return_value = {
            "regularMarketTime": clock.replace(hour=16, minute=0).timestamp(),
            "regularMarketPrice": 99.0, "marketState": "CLOSED",
        }
        with mock.patch.object(daily_risk.yf, "Ticker", return_value=ticker), mock.patch.object(daily_risk.time, "sleep") as pause:
            result = daily_risk._fetch_vol_entry("^VIX", "VIX", "US", [], now=clock, session_day=day)
            self.assertEqual((result["date"], result["value"]), (day.isoformat(), 18.75))
            pause.assert_called_once()
            ticker.history.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "not available yet"):
                daily_risk.close_series("^VIX", now=clock.replace(hour=16, minute=5), session_day=day, attempts=1)
            ticker.history.assert_not_called()
        for stamp, state, expected in [(clock.replace(hour=16), "CLOSED", 99.0),
                                       (clock.replace(hour=16), "REGULAR", None),
                                       (clock.replace(hour=16, minute=14), "CLOSED", None),
                                       (clock.replace(hour=18), "CLOSED", None)]:
            ticker.get_history_metadata.return_value.update(regularMarketTime=stamp.timestamp(), marketState=state)
            self.assertEqual(daily_risk._closing_quote(ticker, day, vix=True, now=clock), expected)

    def test_recovery_dates_are_source_specific_and_not_later_than_run(self):
        market = "2026-11-30"
        now = datetime(2026, 12, 1, 7, 43, tzinfo=ET)
        def gate(d):
            return daily_risk.validate_publish_quality(market, d["volatility"], d["macro"], d["valuation"], d["trend"], now=now)
        d = _sample_payload(market_date=market, qqq_date="2026-12-01")
        for key in ("fear_greed", "aaii_sentiment"):
            d["macro"][key]["date"] = "2026-12-01"
        for key in ("Fear & Greed", "AAII", "QQQ Forward PE"):
            self.assertEqual(gate(d)["source_age_days_vs_market_date"][key], -1)
        d["volatility"]["vxn"]["date"] = "2026-12-01"
        with self.assertRaisesRegex(RuntimeError, "VXN"): gate(d)
        d["volatility"]["vxn"]["date"] = market
        d["macro"]["fear_greed"]["date"] = "2026-12-02"
        self.assertNotIn("Fear & Greed", gate(d)["source_age_days_vs_market_date"])
        d["valuation"]["nasdaq100"]["forward_pe_date"] = "2026-12-02"
        with self.assertRaisesRegex(RuntimeError, "Forward PE"): gate(d)

    def test_cnn_requires_a_real_publication_timestamp(self):
        for stamp in (None, "invalid"):
            resp = mock.Mock()
            resp.json.return_value = {"fear_and_greed": {"score": 24.0, "timestamp": stamp}}
            with mock.patch.object(daily_risk, "get", return_value=resp), self.assertRaisesRegex(ValueError, "source timestamp"):
                daily_risk.fetch_fear_greed()

    def test_stale_vix_stops_before_delivery(self):
        with (
            mock.patch.object(daily_risk, "latest_completed_bar_cutoff", return_value=date(2026, 12, 30)),
            mock.patch.object(daily_risk, "_fetch_vol_entry", return_value={"date": "2026-12-29", "value": 19}),
            mock.patch.object(daily_risk, "ThreadPoolExecutor") as pool,
        ):
            self.assertEqual(daily_risk.main(), 1)
            pool.assert_not_called()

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

    def test_midday_stale_quote_is_not_an_ordinary_close(self):
        day = date(2026, 12, 22)
        ticker = mock.Mock()
        ticker.history.return_value = pd.DataFrame(
            {"Close": [500.0, float("nan")]}, index=pd.to_datetime(["2026-12-21", "2026-12-22"])
        )
        ticker.get_history_metadata.return_value = {
            "regularMarketTime": datetime(2026, 12, 22, 13, tzinfo=ET).timestamp(),
            "regularMarketPrice": 400.0, "marketState": "CLOSED",
            "currentTradingPeriod": {"regular": {"end": datetime(2026, 12, 22, 16, tzinfo=ET).timestamp()}},
        }
        with mock.patch.object(daily_risk.yf, "Ticker", return_value=ticker):
            with self.assertRaisesRegex(RuntimeError, "not available yet"):
                daily_risk.close_series("QQQ", now=datetime(2026, 12, 22, 17, tzinfo=ET),
                                        session_day=day, attempts=1)
        self.assertIsNone(daily_risk._closing_quote(ticker, day))
        self.assertEqual(daily_risk.latest_completed_bar_cutoff(datetime(2026, 12, 24, 13, 10, tzinfo=ET)),
                         date(2026, 12, 24))
        self.assertEqual(daily_risk.latest_completed_bar_cutoff(datetime(2026, 12, 22, 13, 10, tzinfo=ET)),
                         date(2026, 12, 21))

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

    def test_etf_valuations_skips_nonpositive_pe_and_pe_jumped_guards_zero_median(self) -> None:
        self.assertFalse(daily_risk._pe_jumped(pd.Series([0.0, 0.0, 0.0, 0.0, 15.0])))
        self.assertFalse(daily_risk._pe_jumped(pd.Series([-5.0, -3.0, -1.0, 15.0])))

        day = pd.Timestamp("2026-11-27")
        df = pd.DataFrame(
            [
                {"Date": day, "ETF": "MAGS", "Forward PE": 22.5, "Forward PE coverage": 0.99},
                {"Date": day, "ETF": "QQQ", "Forward PE": 0.0, "Forward PE coverage": 0.99},
                {"Date": day, "ETF": "SOXX", "Forward PE": -4.2, "Forward PE coverage": 0.99},
                {"Date": day, "ETF": "XLK", "Forward PE": 18.1, "Forward PE coverage": 0.99},
            ]
        )
        ranked = daily_risk._etf_valuations(df, day)
        self.assertEqual([x["etf"] for x in ranked], ["MAGS", "XLK"])

    def test_closing_quote_accepts_early_close_and_155959_and_rejects_intraday(self) -> None:
        ticker = mock.Mock()
        early_day = date(2026, 12, 24)
        early_1300 = datetime(2026, 12, 24, 13, 0, tzinfo=ET).timestamp()
        ticker.get_history_metadata.return_value = {
            "regularMarketTime": early_1300,
            "regularMarketPrice": 669.19,
            "marketState": "POST",
        }
        self.assertEqual(daily_risk._closing_quote(ticker, early_day), 669.19)

        ticker.get_history_metadata.return_value = {
            "regularMarketTime": early_1300,
            "regularMarketPrice": 669.19,
            "marketState": "CLOSED",
        }
        self.assertEqual(daily_risk._closing_quote(ticker, early_day), 669.19)

        # Early close supported via currentTradingPeriod even without marketState.
        ticker.get_history_metadata.return_value = {
            "regularMarketTime": early_1300,
            "regularMarketPrice": 669.19,
            "currentTradingPeriod": {"regular": {"end": early_1300}},
        }
        self.assertEqual(daily_risk._closing_quote(ticker, early_day), 669.19)

        # Regular auction timestamp at 15:59:59 ET is accepted once not REGULAR.
        normal_day = date(2026, 12, 22)
        at_155959 = datetime(2026, 12, 22, 15, 59, 59, tzinfo=ET).timestamp()
        ticker.get_history_metadata.return_value = {
            "regularMarketTime": at_155959,
            "regularMarketPrice": 670.5,
        }
        self.assertEqual(daily_risk._closing_quote(ticker, normal_day), 670.5)

        # Intraday REGULAR market state must never be treated as an official close.
        ticker.get_history_metadata.return_value = {
            "regularMarketTime": at_155959,
            "regularMarketPrice": 670.5,
            "marketState": "REGULAR",
        }
        self.assertIsNone(daily_risk._closing_quote(ticker, normal_day))

        ticker.get_history_metadata.return_value = {
            "regularMarketTime": early_1300,
            "regularMarketPrice": 669.19,
            "marketState": "REGULAR",
        }
        self.assertIsNone(daily_risk._closing_quote(ticker, early_day))

    def test_validate_publish_quality_degrades_stale_optional_metrics_and_blocks_under_minimum(self) -> None:
        now_et = datetime(2026, 12, 1, 7, 43, tzinfo=ET)
        data = _sample_payload(market_date="2026-11-30")
        data["macro"]["fear_greed"]["date"] = "2026-11-20"
        data["macro"]["aaii_sentiment"]["date"] = "2026-11-10"
        errors: list[str] = []

        gate = daily_risk.validate_publish_quality(
            "2026-11-30",
            data["volatility"],
            data["macro"],
            data["valuation"],
            data["trend"],
            now=now_et,
            errors=errors,
        )
        self.assertEqual(gate["status"], "pass")
        self.assertEqual(gate["available_count"], 7)
        self.assertEqual(set(gate["degraded_indicators"]), {"Fear & Greed", "AAII"})
        self.assertIsNone(data["macro"]["fear_greed"]["value"])
        self.assertIsNone(data["macro"]["aaii_sentiment"]["bull_bear_spread"])
        self.assertEqual(len(errors), 2)
        # Degraded optional indicators remain safe for downstream signal/card builders.
        _with_signals(data)
        states = {item["key"]: item["state"] for item in data["indicators"]}
        self.assertEqual(states["fear_greed"], "缺数据")
        self.assertEqual(states["aaii_sentiment"], "缺数据")

        # If all 4 optional indicators are stale, remaining valid count is 5 (< 6) -> fail closed.
        too_few = _sample_payload(market_date="2026-11-30")
        too_few["macro"]["equity_put_call"]["date"] = "2026-11-20"
        too_few["macro"]["fear_greed"]["date"] = "2026-11-20"
        too_few["macro"]["gold_copper_ratio"]["date"] = "2026-11-20"
        too_few["macro"]["aaii_sentiment"]["date"] = "2026-11-10"
        with self.assertRaisesRegex(RuntimeError, "Only 5/9 indicators are valid"):
            daily_risk.validate_publish_quality(
                "2026-11-30",
                too_few["volatility"],
                too_few["macro"],
                too_few["valuation"],
                too_few["trend"],
                now=now_et,
                errors=[],
            )

        # Required indicator staleness still fails closed.
        stale_required = _sample_payload(market_date="2026-11-30")
        stale_required["macro"]["treasury_10y"]["date"] = "2026-11-20"
        with self.assertRaisesRegex(RuntimeError, "10Y Treasury is stale"):
            daily_risk.validate_publish_quality(
                "2026-11-30",
                stale_required["volatility"],
                stale_required["macro"],
                stale_required["valuation"],
                stale_required["trend"],
                now=now_et,
                errors=[],
            )

    def test_fetch_fear_greed_accepts_zero_previous_close_and_ad_hoc_closures(self) -> None:
        resp = mock.Mock()
        resp.json.return_value = {
            "fear_and_greed": {
                "timestamp": "2026-11-27T21:00:00Z",
                "score": 12.5,
                "previous_close": 0.0,
                "rating": "extreme fear",
            }
        }
        with mock.patch.object(daily_risk, "get", return_value=resp):
            result = daily_risk.fetch_fear_greed()
        self.assertEqual(result["previous"], {"value": 0.0, "signal": "偏买"})
        self.assertIn(date(2025, 1, 9), daily_risk._NyseCalendar.AD_HOC_CLOSURES)
        self.assertFalse(daily_risk.is_session(date(2025, 1, 9)))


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

    def test_trend_handles_missing_previous_below_without_false_cross(self) -> None:
        base = _sample_payload()["trend"]
        below_case = {**base, "below": True, "previous_below": None}
        above_case = {**base, "below": False, "previous_below": None}
        self.assertEqual(generate_media._trend(below_case)["title"], "QQQ还在200日线下")
        self.assertEqual(generate_media._trend(above_case)["title"], "QQQ守在200日线上")

    def test_indicator_aaii_does_not_emit_plus_zero(self) -> None:
        tiny_pct = {
            "key": "aaii_sentiment", "name": "散户多空差", "value": 0.04,
            "digits": 1, "unit": "%", "state": "中性", "signal": "中立",
            "previous": None, "weekly": True,
        }
        tiny_int = {**tiny_pct, "value": 0.2, "digits": 0, "unit": ""}
        positive = {**tiny_pct, "value": 12.4, "digits": 0, "unit": ""}
        self.assertEqual(generate_media._indicator(tiny_pct)["value"], "0.0%")
        self.assertEqual(generate_media._indicator(tiny_int)["value"], "0")
        self.assertEqual(generate_media._indicator(positive)["value"], "+12")

    def test_build_title_description_truncates_overlong_title_to_100_chars(self) -> None:
        data = _sample_payload("2026-11-30")
        data["highlight"] = {"title": "超长标题" * 20, "detail": "超长详情" * 20}
        title, _desc, content = generate_daily_short.build_title_description(data)
        self.assertLessEqual(len(title), 100)
        self.assertIn("#Shorts", title)
        self.assertIn("…", title)
        with tempfile.TemporaryDirectory() as tmp:
            meta_path = Path(tmp) / "title_description.txt"
            meta_path.write_text(content, encoding="utf-8")
            parsed_title, _parsed_desc = youtube_upload.parse_metadata(meta_path)
        self.assertEqual(parsed_title, title)

    def test_render_template_handles_extreme_bars_and_flat_or_single_point_trend(self) -> None:
        self.assertFalse(hasattr(generate_media, "vol_signal"))
        self.assertFalse(hasattr(generate_media, "risk_signal"))
        self.assertTrue(video_utils.DEFAULT_MUSIC_FILE.is_file())
        self.assertTrue(video_utils.DEFAULT_FONT_FILE.is_file())

        extreme_bars = _sample_payload()
        extreme_bars["valuation"]["etfs"] = [
            {"etf": "MAGS", "name": "科技七巨头", "forward_pe": 100.0},
            {"etf": "SOXX", "name": "半导体", "forward_pe": 0.2},
        ]
        extreme_bars["trend"]["chart"] = {
            "dates": ["2026-11-27"] * 5,
            "close": [500.0] * 5,
            "sma200": [500.0] * 5,
        }

        zero_bars_single_point = _sample_payload()
        zero_bars_single_point["risk_record"] = {
            "since": 2002,
            "horizon": 60,
            "drop_pct": -10.0,
            "levels": [{"level": lv, "sessions": 900, "drop_probability": 0.0} for lv in ("低", "中", "高")],
        }
        zero_bars_single_point["trend"]["chart"] = {
            "dates": ["2026-11-27"],
            "close": [500.0],
            "sma200": [500.0],
        }

        for case in (extreme_bars, zero_bars_single_point):
            with tempfile.TemporaryDirectory() as tmp:
                cards = generate_media.render(case, Path(tmp))
                generate_daily_short.validate_cards(cards)

    def test_pr3_styles_override_and_snapshot_fallback(self) -> None:
        # Friday payload with 5-day snapshot history AND first-run (no snapshots)
        friday = _sample_payload("2026-12-18")  # Friday
        friday_with_snaps = _sample_payload("2026-12-18")
        friday_with_snaps["snapshot_context"] = daily_risk.build_snapshot_context(
            friday_with_snaps,
            {
                "2026-12-14": {"risk_level": "低", "risk_score": 26, "opportunity_level": "低"},
                "2026-12-15": {"risk_level": "低", "risk_score": 32, "opportunity_level": "中"},
                "2026-12-16": {"risk_level": "中", "risk_score": 54, "opportunity_level": "中"},
                "2026-12-17": {"risk_level": "中", "risk_score": 68, "opportunity_level": "中"},
            },
        )
        # Verify default weekday auto-selection on Tuesday (movers) & Wednesday (pulse) when risk unchanged
        tue = _sample_payload("2026-12-15")
        tue["signals"]["risk"]["previous_level"] = tue["signals"]["risk"]["level"]
        tue["signals"]["risk"]["changed"] = False
        self.assertEqual(generate_media.view_model(tue)["style"], "movers")
        wed = _sample_payload("2026-12-16")
        wed["signals"]["risk"]["previous_level"] = wed["signals"]["risk"]["level"]
        wed["signals"]["risk"]["changed"] = False
        self.assertEqual(generate_media.view_model(wed)["style"], "pulse")
        # Risk level change auto-triggers radar even on Tuesday
        tue_changed = _sample_payload("2026-12-15")
        tue_changed["signals"]["risk"]["previous_level"] = "低"
        self.assertEqual(generate_media.view_model(tue_changed)["style"], "radar")

        for payload in (friday, friday_with_snaps):
            for ov, expected in (("1", "radar"), ("2", "movers"), ("3", "pulse")):
                with mock.patch.dict(os.environ, {"STYLE_OVERRIDE": ov}):
                    vm = generate_media.view_model(payload)
                    self.assertEqual(vm["style"], expected)
                    if payload is friday_with_snaps and expected == "pulse":
                        self.assertTrue(vm["sentiment"]["is_friday_review"])
                        self.assertEqual(len(vm["sentiment"]["trend"]), 5)
                    with tempfile.TemporaryDirectory() as tmp:
                        cards = generate_media.render(payload, Path(tmp))
                        generate_daily_short.validate_cards(cards)
        self.assertEqual(len(friday_with_snaps["snapshot_context"]["recent_risk_trend"]), 5)


class YouTubeUploadTests(unittest.TestCase):
    def test_parse_metadata_validates_length_after_appending_shorts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "title_description.txt"
            # 95 chars + " #Shorts" (8 chars) = 103 > 100 -> must fail.
            meta.write_text(f"TITLE\n{'A' * 95}\n\nDESCRIPTION\nBody", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "too long"):
                youtube_upload.parse_metadata(meta)

    def test_git_fetch_retries_transient_503(self):
        sync = youtube_upload.state_sync
        bad = subprocess.CompletedProcess([], 1, "", "HTTP 503")
        good = subprocess.CompletedProcess([], 0, "", "")
        with (mock.patch.object(sync, "_run_git", side_effect=[bad, good]) as run,
              mock.patch.object(sync.time, "sleep") as sleep):
            sync._fetch_branch_with_retry(Path("."), "upload-state")
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once()

    def test_update_upload_state_entry_reconciles_409_conflict(self):
        sync = youtube_upload.state_sync
        real_git = sync._run_git
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "--bare", tmp], check=True, capture_output=True)
            failed = False

            def race(args, *a, **kwargs):
                nonlocal failed
                if args[0] == "push" and not failed:
                    failed = True
                    sync.update_json_file("state/market-risk.json", lambda _: {
                        "uploads": {"other": {"status": "confirmed"}}}, "other", remote_url=tmp)
                    return subprocess.CompletedProcess(args, 1, "", "HTTP 409")
                return real_git(args, *a, **kwargs)

            with (mock.patch.object(sync, "resolve_remote_and_auth", return_value=(tmp, None)),
                  mock.patch.object(sync, "_run_git", side_effect=race),
                  mock.patch.object(sync, "time") as clock):
                state, sha = youtube_upload.update_upload_state_entry(
                    "finance:2026-11-30", {"status": "confirmed", "video_id": "abc123"}, "Confirm")
            clock.sleep.assert_called_once()
            self.assertTrue(sha)
            self.assertIn("other", state["uploads"])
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

    def test_load_upload_state_falls_back_to_legacy_for_market_risk_only(self) -> None:
        legacy_payload = {
            "version": 1,
            "uploads": {"finance:2026-12-23": {"status": "confirmed", "video_id": "old123"}},
        }
        sync = youtube_upload.state_sync
        with mock.patch.object(sync, "read_json_file", return_value=(legacy_payload, None)) as read:
            state, sha = youtube_upload.load_upload_state("market-risk")
            read.assert_called_once_with("state/market-risk.json", branch=youtube_upload.UPLOAD_STATE_BRANCH,
                                         fallback_rel_path="upload_state.json")
        self.assertIsNone(sha)
        self.assertEqual(state, legacy_payload)
        with mock.patch.object(sync, "read_json_file", return_value=(None, None)) as read:
            self.assertEqual(youtube_upload.load_upload_state("crypto-pulse"), ({"version": 1, "uploads": {}}, None))
            self.assertIsNone(read.call_args.kwargs["fallback_rel_path"])

    def test_check_upload_ledger_matches_legacy_finance_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "latest_data.json"
            data_path.write_text(json.dumps({"market_date": "2026-12-23"}), encoding="utf-8")
            legacy_state = {
                "version": 1,
                "uploads": {"finance:2026-12-23": {"status": "confirmed", "video_id": "legacyvid"}},
            }
            with mock.patch.object(youtube_upload, "load_upload_state", return_value=(legacy_state, None)):
                summary = youtube_upload.check_upload_ledger(
                    data_path, channel="market-risk", channel_key="market-risk"
                )
        self.assertEqual(summary["status"], "confirmed")
        self.assertEqual(summary["video_id"], "legacyvid")

    def test_ensure_upload_state_branch_creates_minimal_orphan_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "--bare", tmp], check=True, capture_output=True)
            youtube_upload.state_sync.update_json_file(
                "state/market-risk.json", lambda _: {"uploads": {}}, "init", remote_url=tmp)
            def git(*args):
                return subprocess.check_output(["git", "-C", tmp, *args], text=True).strip()
            self.assertEqual(git("log", "-1", "--format=%P", "upload-state"), "")
            self.assertEqual(git("ls-tree", "-r", "--name-only", "upload-state"), "state/market-risk.json")

    @mock.patch.object(youtube_upload, "verify_expected_channel", return_value="UC_TEST")
    def _run_main_with_upload_error(self, exc: BaseException, verify):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "latest_data.json"
            data_path.write_text(json.dumps(_sample_payload("2026-11-30")), encoding="utf-8")
            media_dir = root / "media"
            media_dir.mkdir()
            (media_dir / "Market Risk Monitor 2026-11-30.mp4").write_bytes(b"fake")
            (media_dir / "title_description.txt").write_text(
                "TITLE\nTest Title #Shorts\n\nDESCRIPTION\nBody #Shorts",
                encoding="utf-8",
            )
            saved_states: list[dict] = []

            def fake_save(path, updater, message, **kwargs):
                state = updater(saved_states[-1] if saved_states else None)
                saved_states.append(json.loads(json.dumps(state)))
                return state, f"sha-{len(saved_states)}"

            with mock.patch.object(youtube_upload, "inspect_short_format"):
                with mock.patch.object(youtube_upload, "build_youtube_client", return_value=mock.Mock()):
                    with mock.patch.object(
                        youtube_upload,
                        "load_upload_state",
                        return_value=({"version": 1, "uploads": {}}, None),
                    ):
                        with mock.patch.object(youtube_upload.state_sync, "update_json_file", side_effect=fake_save):
                            with mock.patch.object(youtube_upload, "upload_video", side_effect=exc):
                                with self.assertRaises(type(exc)):
                                    youtube_upload.main(
                                        [
                                            "--channel",
                                            "market-risk",
                                            "--data-path",
                                            str(data_path),
                                            "--media-dir",
                                            str(media_dir),
                                        ]
                                    )
            return saved_states

    def test_upload_rejection_rolls_back_pending_for_400_and_403_quota_but_keeps_for_5xx_and_timeout(self) -> None:
        err_400 = HttpError(mock.Mock(status=400, reason="Bad Request"), b'{"error":{"errors":[{"reason":"badRequest"}]}}')
        states_400 = self._run_main_with_upload_error(err_400)
        self.assertEqual(len(states_400), 2)
        self.assertEqual(states_400[0]["uploads"]["finance:2026-11-30"]["status"], "pending")
        self.assertNotIn("finance:2026-11-30", states_400[1]["uploads"])

        err_403 = HttpError(
            mock.Mock(status=403, reason="Forbidden"),
            b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}',
        )
        states_403 = self._run_main_with_upload_error(err_403)
        self.assertEqual(len(states_403), 2)
        self.assertNotIn("finance:2026-11-30", states_403[1]["uploads"])

        err_503 = HttpError(mock.Mock(status=503, reason="Service Unavailable"), b"{}")
        states_503 = self._run_main_with_upload_error(err_503)
        self.assertEqual(len(states_503), 1)
        self.assertEqual(states_503[0]["uploads"]["finance:2026-11-30"]["status"], "pending")

        states_timeout = self._run_main_with_upload_error(TimeoutError("network timeout"))
        self.assertEqual(len(states_timeout), 1)
        self.assertEqual(states_timeout[0]["uploads"]["finance:2026-11-30"]["status"], "pending")

    def test_ambiguous_403_never_releases_pending(self) -> None:
        for content in (
            b"{}",
            b"<html>Forbidden</html>",
            b'{"error":{"errors":[{"reason":"unknown"}]}}',
            b'{"error":{"errors":[{"reason":"quotaExceeded"},{"reason":"unknown"}]}}',
        ):
            with self.subTest(content=content):
                err = HttpError(mock.Mock(status=403, reason="Forbidden"), content)
                states = self._run_main_with_upload_error(err)
                self.assertEqual(len(states), 1)
                self.assertEqual(states[0]["uploads"]["finance:2026-11-30"]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
