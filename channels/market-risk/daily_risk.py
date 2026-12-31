from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO
import html, json, math, os, re, sys, threading, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from pandas.tseries.holiday import (
    AbstractHolidayCalendar, GoodFriday, Holiday, USLaborDay, USMartinLutherKingJr,
    USMemorialDay, USPresidentsDay, USThanksgivingDay, nearest_workday, sunday_to_monday,
)
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import yfinance as yf

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import history_store

VOL = {"vix": ("^VIX", "VIX", "标普500"), "vxn": ("^VXN", "VXN", "纳斯达克100")}
HEADERS = {"User-Agent": "Mozilla/5.0 Chrome/124 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"}
PE_REPO = "pianissix7mo/weekly-etf-report"
PE_PATH = "etf_analyst_target_outputs/ETF_PE_history.xlsx"
PE_COMMITS_API = f"https://api.github.com/repos/{PE_REPO}/commits"
AAII_URL = "https://www.aaii.com/sentimentsurvey"
MARKET_TZ = ZoneInfo("America/New_York")

MIN_QQQ_PE_COVERAGE = 0.50
MIN_AVAILABLE_INDICATORS = 6
QQQ_PE_ATTEMPTS = 6
QQQ_PE_RETRY_SECONDS = 60

# Risk light: how rough the ride is likely to be. Backtested 2002-2026 on QQQ, the
# chance of a >=10% drawdown within 60 sessions was 13% / 21% / 35% for 0 / 1 / 2 points.
RISK_LEVELS = ("低", "中", "高")
TREND_DAYS = 200
VIX_STRESS_PERCENTILE = 75
RECORD_HORIZON = 60
RECORD_DROP_PCT = -10.0

# Forward PE only votes once there is a year of history to rank it against, and never
# on a reading that jumps away from its own recent median (upstream data glitch).
MIN_PE_HISTORY = 252
MAX_PE_JUMP = 0.12
ETF_NAMES = {"MAGS": "科技七巨头", "QQQ": "纳指100", "OEF": "标普100", "XLK": "科技板块", "SPMO": "动量股", "SOXX": "半导体"}

# Plain-language state per indicator, keyed by its contrarian signal.
STATES = {
    "vix": {"偏买": "恐慌", "偏卖": "平静"},
    "vxn": {"偏买": "恐慌", "偏卖": "平静"},
    "equity_put_call": {"偏买": "避险", "偏卖": "乐观"},
    "fear_greed": {"偏买": "恐惧", "偏卖": "贪婪"},
    "aaii_sentiment": {"偏买": "悲观", "偏卖": "乐观"},
    "gold_copper_ratio": {"偏买": "避险", "偏卖": "进取"},
    "treasury_10y": {"偏买": "低位", "偏卖": "高位"},
    "forward_pe": {"偏买": "便宜", "偏卖": "偏贵"},
}


def make_session():
    s = requests.Session()
    retry = Retry(total=4, read=4, connect=4, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"])
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("http://", adapter); s.mount("https://", adapter); s.headers.update(HEADERS)
    return s


_SESSION_LOCAL = threading.local()
SESSION = make_session()


def _session():
    if threading.current_thread() is threading.main_thread():
        return SESSION
    session = getattr(_SESSION_LOCAL, "session", None)
    if session is None:
        session = make_session()
        _SESSION_LOCAL.session = session
    return session


def get(url, headers=None):
    r = _session().get(url, headers=headers, timeout=40); r.raise_for_status(); return r


def _github_api_headers():
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def market_now(now=None):
    if now is None:
        return datetime.now(MARKET_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=MARKET_TZ)
    return now.astimezone(MARKET_TZ)


class _NyseCalendar(AbstractHolidayCalendar):
    # One-off NYSE closures (e.g., national days of mourning or emergency closures).
    AD_HOC_CLOSURES = frozenset({
        date(2025, 1, 9),  # National Day of Mourning for President Jimmy Carter
    })
    rules = [
        Holiday("New Year", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr, USPresidentsDay, GoodFriday, USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, start_date="2022-06-19", observance=nearest_workday),
        Holiday("Independence Day", month=7, day=4, observance=nearest_workday),
        USLaborDay, USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ]


@lru_cache(maxsize=None)
def _nyse_holidays(year):
    days = _NyseCalendar().holidays(f"{year}-01-01", f"{year}-12-31")
    ad_hoc = {d for d in _NyseCalendar.AD_HOC_CLOSURES if d.year == year}
    return frozenset(d.date() for d in days) | ad_hoc


def is_session(day):
    """Regular NYSE session. ^VIX and futures also print bars on some US holidays."""
    return day.weekday() < 5 and day not in _nyse_holidays(day.year)


def session_on_or_before(day):
    while not is_session(day):
        day -= timedelta(days=1)
    return day


def is_last_session_of_week(day):
    nxt = day + timedelta(days=1)
    while not is_session(nxt):
        nxt += timedelta(days=1)
    return nxt.isocalendar()[:2] != day.isocalendar()[:2]


def _session_close_hour(day):
    """NYSE regular cash session close, including scheduled 13:00 half-days."""
    thanksgiving = USThanksgivingDay.dates(pd.Timestamp(day.year, 11, 1), pd.Timestamp(day.year, 11, 30))[0].date()
    half_day = day in {date(day.year, 7, 3), date(day.year, 12, 24), thanksgiving + timedelta(days=1)}
    return 13 if is_session(day) and half_day else 16


def latest_completed_bar_cutoff(now=None):
    """Latest completed US cash session, excluding intraday and future bars."""
    dt = market_now(now)
    if is_session(dt.date()) and dt.hour < _session_close_hour(dt.date()):
        return session_on_or_before(dt.date() - timedelta(days=1))
    return session_on_or_before(dt.date())


def filter_completed_bars(series, now=None):
    cutoff = latest_completed_bar_cutoff(now)
    return series[[d <= cutoff and is_session(d) for d in series.index.date]]


def num(value, *, allow_zero=False):
    try:
        value = float(value)
        if not pd.notna(value) or not math.isfinite(value):
            return None
        if value > 0 or (allow_zero and value == 0):
            return round(value, 4)
        return None
    except (TypeError, ValueError):
        return None


CLOSED_MARKET_STATES = frozenset({"POST", "POSTPOST", "CLOSED"})


def _closing_quote(ticker, session_day, *, vix=False, now=None):
    """Official close from quote metadata, for when Yahoo's daily bar is still blank."""
    meta = ticker.get_history_metadata() or {}
    stamp, price = meta.get("regularMarketTime"), num(meta.get("regularMarketPrice"))
    if isinstance(stamp, datetime):
        stamp = stamp.timestamp()
    if price is None or not isinstance(stamp, (int, float)):
        return None
    at = datetime.fromtimestamp(stamp, tz=timezone.utc).astimezone(MARKET_TZ)
    if at.date() != session_day:
        return None

    market_state = str(meta.get("marketState") or "").strip().upper()
    if market_state == "REGULAR":
        return None

    if not is_session(session_day):
        return None
    # CLOSED describes the exchange at request time, not when this quote was
    # recorded. A cached midday quote is not a closing quote on a normal day.
    scheduled_end = at.replace(hour=_session_close_hour(session_day), minute=0, second=0, microsecond=0)
    if vix:
        # Spot VIX is disseminated beyond the cash-equity close; a CLOSED quote
        # stamped 16:00 is not proof of its final index value.
        scheduled_end += timedelta(minutes=15)
    regular_end = ((meta.get("currentTradingPeriod") or {}).get("regular") or {}).get("end")
    if isinstance(regular_end, datetime):
        regular_end = regular_end.timestamp()
    if isinstance(regular_end, (int, float)):
        end_dt = datetime.fromtimestamp(regular_end, tz=timezone.utc).astimezone(MARKET_TZ)
        if end_dt.date() == session_day:
            # Prefer the source's explicit same-day end, but never shorten the
            # official cash session because of malformed or intraday metadata.
            scheduled_end = max(scheduled_end, end_dt)
    if vix:
        # Only use a confirmed end-of-session value, never a pre-close, future,
        # or later-session tick. Otherwise retry the real daily bar.
        if market_state not in CLOSED_MARKET_STATES or at > market_now(now):
            return None
        return price if scheduled_end <= at < scheduled_end + timedelta(minutes=1) else None
    # Closing auctions occasionally carry a 15:59:59/12:59:59 ET timestamp.
    return price if at >= scheduled_end - timedelta(minutes=1) else None


def close_series(symbol, now=None, attempts=3, retry_seconds=2.0, period="5y", session_day=None):
    """Completed-session closes. With session_day, that session's close must be present."""
    if session_day is not None and (
        not is_session(session_day) or session_day > latest_completed_bar_cutoff(now)
    ):
        raise RuntimeError(f"{symbol} close for {session_day} is not available yet")
    if symbol == "^VIX" and session_day is not None:
        nt = market_now(now)
        if nt.date() == session_day and (nt.hour, nt.minute) < (_session_close_hour(session_day), 15):
            raise RuntimeError(f"{symbol} close for {session_day} is not available yet")
    last_error = None
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            ticker = yf.Ticker(symbol)
            df = ticker.history(period=period, interval="1d", auto_adjust=False, actions=False)
            if df.empty or "Close" not in df:
                raise RuntimeError(f"No price data returned for {symbol}")
            s = pd.to_numeric(df["Close"], errors="coerce").dropna()
            if s.empty:
                raise RuntimeError(f"No valid closes returned for {symbol}")
            idx = pd.to_datetime(s.index)
            try:
                idx = idx.tz_localize(None)
            except TypeError:
                pass
            s.index = idx
            s = filter_completed_bars(s.sort_index(), now=now)
            if session_day is not None:
                s = s[s.index.date <= session_day]
            s = s[s.map(math.isfinite) & (s > 0)]
            if s.empty:
                raise RuntimeError(f"No completed-session closes returned for {symbol}")
            if session_day and s.index[-1].date() < session_day:
                price = _closing_quote(ticker, session_day, vix=(symbol == "^VIX"), now=now)
                if price is None:
                    raise RuntimeError(f"{symbol} close for {session_day} is not available yet")
                s.loc[pd.Timestamp(session_day)] = price
            return s
        except Exception as exc:
            last_error = exc
            if attempt >= attempts:
                break
            time.sleep(max(0.0, float(retry_seconds)) * attempt)
    raise RuntimeError(str(last_error))


def pct(s, years):
    s = pd.to_numeric(s, errors="coerce").dropna()
    if s.empty: return None
    w = s[s.index >= s.index.max() - pd.DateOffset(years=years)]
    return None if w.empty else round(float((w <= float(s.iloc[-1])).mean() * 100), 2)


def ranked_metric(s, signal_fn):
    """Latest value, percentiles and signal, plus the same reading one session earlier."""
    p3 = pct(s, 3)
    signal, explanation = signal_fn(p3)
    before = s.iloc[:-1]
    prev_p3 = pct(before, 3) if len(before) else None
    return {
        "value": round(float(s.iloc[-1]), 4),
        "percentile_1y": pct(s, 1), "percentile_3y": p3, "percentile_5y": pct(s, 5),
        "date": s.index[-1].date().isoformat(),
        "signal": signal, "explanation": explanation,
        "previous": None if prev_p3 is None else {
            "value": round(float(before.iloc[-1]), 4), "percentile_3y": prev_p3, "signal": signal_fn(prev_p3)[0],
        },
    }


def ratio_series(a, b, now=None):
    df = pd.concat([close_series(a, now=now).rename("a"), close_series(b, now=now).rename("b")], axis=1).dropna()
    if df.empty: raise RuntimeError(f"No overlapping data for {a}/{b}")
    s = (df["a"] / df["b"]).replace([float("inf"), float("-inf")], pd.NA).dropna()
    if s.empty: raise RuntimeError(f"No valid ratio data for {a}/{b}")
    return s


def vol_signal(label, rank):
    if rank is None: return "中立", f"{label}缺少过去3年分位数据"
    if rank >= 75: return "偏买", f"{label}位于过去3年高位，恐慌偏高，反向信号偏买"
    if rank <= 25: return "偏卖", f"{label}位于过去3年低位，市场平静，反向信号偏卖"
    return "中立", f"{label}位于过去3年中性区间"


def put_call_signal(v):
    if v is None: return "中立", "Equity Put/Call缺少数据"
    if v >= 0.90: return "偏买", "Put/Call偏高，防御情绪较重，反向信号偏买"
    if v <= 0.55: return "偏卖", "Put/Call偏低，情绪偏乐观，反向信号偏卖"
    return "中立", "Put/Call处于中性区间"


def fgi_signal(v):
    if v is None: return "中立", "恐惧贪婪指数缺少数据"
    if v <= 25: return "偏买", "处于极度恐惧区间，反向信号偏买"
    if v >= 75: return "偏卖", "处于极度贪婪区间，反向信号偏卖"
    return "中立", "恐惧贪婪指数处于中性区间"


def aaii_signal(spread):
    if spread is None: return "中立", "AAII Bull-Bear Spread缺少数据"
    if spread <= -10: return "偏买", "AAII悲观情绪明显高于乐观情绪，反向信号偏买"
    if spread >= 20: return "偏卖", "AAII乐观情绪明显高于悲观情绪，反向信号偏卖"
    return "中立", "AAII Bull-Bear Spread未进入极端区间"


def gold_copper_signal(rank):
    if rank is None: return "中立", "黄金/铜比缺少过去3年分位数据"
    if rank >= 75: return "偏买", "黄金/铜比位于过去3年高位，避险情绪较强，反向信号偏买"
    if rank <= 25: return "偏卖", "黄金/铜比位于过去3年低位，风险偏好较强，反向信号偏卖"
    return "中立", "黄金/铜比位于过去3年中性区间"


def treasury_signal(rank):
    if rank is None: return "中立", "10年美债收益率缺少过去3年分位数据"
    if rank >= 75: return "偏卖", "10年美债收益率位于过去3年高位，对估值偏不利"
    if rank <= 25: return "偏买", "10年美债收益率位于过去3年低位，对估值相对友好"
    return "中立", "10年美债收益率位于过去3年中性区间"


def qqq_pe_signal(rank):
    if rank is None: return "中立", "纳斯达克100 Forward PE缺少历史分位数据"
    if rank <= 25: return "偏买", "纳斯达克100 Forward PE位于有记录以来低位，估值相对便宜"
    if rank >= 75: return "偏卖", "纳斯达克100 Forward PE位于有记录以来高位，估值相对偏贵"
    return "中立", "纳斯达克100 Forward PE位于有记录以来中性区间"


def _put_call_on_or_before(max_date=None, now=None, lookback=11):
    errors = []
    anchor = max_date or latest_completed_bar_cutoff(now)
    for back in range(lookback):
        d = anchor - timedelta(days=back)
        if not is_session(d):
            continue
        try:
            text = html.unescape(re.sub(r"<[^>]+>", " ", get(f"https://www.cboe.com/us/options/market_statistics/daily/?dt={d.isoformat()}").text))
            m = re.search(r"EQUITY PUT/CALL RATIO\s+([0-9]+(?:\.[0-9]+)?)", re.sub(r"\s+", " ", text), re.I)
            if m:
                value = round(float(m.group(1)), 4); signal, explanation = put_call_signal(value)
                return {"value": value, "date": d.isoformat(), "source": "Cboe", "signal": signal, "explanation": explanation}
            errors.append(f"{d}: ratio not found")
        except Exception as exc: errors.append(f"{d}: {exc}")
    raise RuntimeError(" | ".join(errors[-3:]))


def fetch_put_call(max_date=None, now=None):
    item = _put_call_on_or_before(max_date, now)
    try:
        prior = session_on_or_before(date.fromisoformat(item["date"]) - timedelta(days=1))
        before = _put_call_on_or_before(prior, lookback=1)
        item["previous"] = {"value": before["value"], "signal": before["signal"]}
    except Exception as exc:  # the day-over-day arrow is optional
        print(f"Put/Call previous session unavailable: {exc}", flush=True)
        item["previous"] = None
    return item


def fetch_fear_greed(now=None):
    item = get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata").json()["fear_and_greed"]
    ts = item.get("timestamp")
    if isinstance(ts, (int, float)):
        seconds = float(ts) / 1000.0 if abs(float(ts)) > 1e11 else float(ts)
        as_of = datetime.fromtimestamp(seconds, tz=timezone.utc).astimezone(MARKET_TZ).date().isoformat()
    elif isinstance(ts, str) and ts:
        try:
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            as_of = parsed.astimezone(MARKET_TZ).date().isoformat()
        except ValueError as exc:
            raise ValueError("CNN Fear & Greed has an invalid source timestamp") from exc
    else:
        raise ValueError("CNN Fear & Greed has no source timestamp")
    value = round(float(item["score"]), 2); signal, explanation = fgi_signal(value)
    before = num(item.get("previous_close"), allow_zero=True)
    previous = None if before is None else {"value": round(before, 2), "signal": fgi_signal(before)[0]}
    return {"previous": previous, "value": value, "rating": str(item.get("rating", "")), "date": as_of, "source": "CNN Fear & Greed", "signal": signal, "explanation": explanation}


def plain_text(raw):
    raw = re.sub(r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>", " ", raw, flags=re.I | re.S)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def parse_aaii(text):
    text = text.replace("−", "-").replace("–", "-")
    current = re.search(
        r"This week.?s results\s+Week ending\s+([A-Za-z]+ \d{1,2}, \d{4})(.*?)(?:Cast your vote|Sentiment this week|Recent weekly results|$)",
        text,
        re.I | re.S,
    )
    if current:
        as_of = datetime.strptime(current.group(1), "%B %d, %Y").date()
        section = current.group(2)
        values = []
        for label in ["Bullish", "Neutral", "Bearish"]:
            found = re.search(rf"{label}\s+([0-9]+(?:\.[0-9]+)?)%", section, re.I)
            if not found: raise RuntimeError(f"AAII {label} value not found")
            values.append(round(float(found.group(1)), 2))
        bullish, neutral, bearish = values
    else:
        recent = re.search(
            r"Recent weekly results\s+Week Ending\s+Sentiment Votes\s+Bullish Neutral Bearish\s+"
            r"(\d{1,2}/\d{1,2}/\d{4})\s+([0-9]+(?:\.[0-9]+)?)%\s+"
            r"([0-9]+(?:\.[0-9]+)?)%\s+([0-9]+(?:\.[0-9]+)?)%",
            text,
            re.I | re.S,
        )
        if not recent: raise RuntimeError("AAII current survey results not found")
        as_of = datetime.strptime(recent.group(1), "%m/%d/%Y").date()
        bullish, neutral, bearish = [round(float(recent.group(i)), 2) for i in range(2, 5)]
    if not 99 <= bullish + neutral + bearish <= 101:
        raise RuntimeError("AAII sentiment percentages failed sum check")
    return as_of, bullish, neutral, bearish


def fetch_aaii(now=None):
    as_of, bullish, neutral, bearish = parse_aaii(plain_text(get(AAII_URL).text))
    age_days = (market_now(now).date() - as_of).days
    if age_days < 0 or age_days > 10:
        raise RuntimeError(f"AAII survey is stale or future-dated: {as_of.isoformat()} ({age_days} days old)")
    spread = round(bullish - bearish, 2); signal, explanation = aaii_signal(spread)
    return {"bullish": bullish, "neutral": neutral, "bearish": bearish, "bull_bear_spread": spread, "date": as_of.isoformat(), "frequency": "weekly", "source": "AAII Sentiment Survey", "source_url": AAII_URL, "signal": signal, "explanation": explanation}


def fetch_gold_copper(now=None):
    return {**ranked_metric(ratio_series("GC=F", "HG=F", now=now), gold_copper_signal), "source": "Yahoo Finance GC=F / HG=F", "note": "绝对值受期货报价单位影响，综合判断只使用历史百分位。"}


def fetch_treasury(now=None):
    raw = close_series("^TNX", now=now); s = raw / 10 if float(raw.tail(60).median()) > 20 else raw
    return {**ranked_metric(s, treasury_signal), "unit": "percent", "source": "Yahoo Finance ^TNX"}


def fetch_trend(session_day, now=None):
    """QQQ against its 200-day average, with one year of chart points."""
    s = close_series("QQQ", now=now, session_day=session_day, attempts=6, retry_seconds=20)
    s = s[s.index.date <= session_day]
    average = s.rolling(TREND_DAYS).mean()
    if pd.isna(average.iloc[-2]):
        raise RuntimeError(f"QQQ has too little history for a {TREND_DAYS}-day average")
    close, sma = float(s.iloc[-1]), float(average.iloc[-1])
    chart = pd.DataFrame({"close": s, "sma": average}).dropna().tail(252)
    return {
        "symbol": "QQQ", "source": "Yahoo Finance", "date": s.index[-1].date().isoformat(),
        "close": round(close, 2), "sma200": round(sma, 2),
        "gap_pct": round((close / sma - 1) * 100, 2),
        "change_1d_pct": round((close / float(s.iloc[-2]) - 1) * 100, 2),
        "drawdown_pct": round((close / float(s.tail(252).max()) - 1) * 100, 2),
        "below": close < sma,
        "previous_below": bool(s.iloc[-2] < average.iloc[-2]),
        "chart": {
            "dates": [d.date().isoformat() for d in chart.index],
            "close": [round(float(x), 2) for x in chart["close"]],
            "sma200": [round(float(x), 2) for x in chart["sma"]],
        },
    }


def risk_record(qqq, vix):
    """What QQQ did after each risk level, recomputing today's rule over full history."""
    rank = vix.rolling("1096D", min_periods=600).apply(lambda w: (w <= w[-1]).mean() * 100, raw=True)
    average = qqq.rolling(TREND_DAYS).mean()
    frame = pd.DataFrame({"qqq": qqq, "average": average, "rank": rank}).dropna(subset=["qqq"])
    lowest = frame["qqq"][::-1].rolling(RECORD_HORIZON).min()[::-1].shift(-1)
    frame["drop"] = (lowest / frame["qqq"] - 1) * 100
    frame = frame.dropna()
    points = (frame["qqq"] < frame["average"]).astype(int) + (frame["rank"] >= VIX_STRESS_PERCENTILE).astype(int)
    levels = []
    for value, level in enumerate(RISK_LEVELS):
        drops = frame.loc[points == value, "drop"]
        if len(drops) < 100:
            raise RuntimeError(f"Too few sessions at risk level {level}: {len(drops)}")
        levels.append({"level": level, "sessions": len(drops), "drop_probability": round(float((drops <= RECORD_DROP_PCT).mean() * 100), 1)})
    return {"since": frame.index[0].year, "horizon": RECORD_HORIZON, "drop_pct": RECORD_DROP_PCT, "levels": levels}


def fetch_risk_record(now=None):
    return risk_record(close_series("QQQ", now=now, period="max"), close_series("^VIX", now=now, period="max"))


def _coverage(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(value) or value < 0:
        return None
    if value > 1.5:
        value /= 100.0
    # Rounded holding weights can add up to slightly more than 100%.
    return round(min(value, 1.0), 4) if value <= 1.05 else None


def _env_int(name, default, minimum=1):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_float(name, default, minimum=0.0):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def _latest_pe_source():
    response = get(
        f"{PE_COMMITS_API}?sha=main&path={PE_PATH}&per_page=1",
        headers=_github_api_headers(),
    ).json()
    if not isinstance(response, list) or not response:
        raise RuntimeError("Could not resolve the latest ETF_PE_history.xlsx commit")
    sha = str(response[0].get("sha") or "").strip()
    if not sha:
        raise RuntimeError("Latest ETF_PE_history.xlsx commit is missing a SHA")
    url = f"https://raw.githubusercontent.com/{PE_REPO}/{sha}/{PE_PATH}"
    return url, sha


def _pe_jumped(history):
    recent = history.iloc[-6:-1]
    if len(recent) < 3:
        return False
    median = float(recent.median())
    if pd.isna(median) or median <= 0:
        return False
    latest = float(history.iloc[-1])
    if pd.isna(latest):
        return False
    return abs(latest / median - 1) > MAX_PE_JUMP


def _etf_valuations(df, day):
    """Same-session forward PE per ETF, dearest first. Glitchy or thin readings are left out."""
    items = []
    for etf, name in ETF_NAMES.items():
        rows = df[(df["ETF"] == etf) & (df["Date"] <= day)].dropna(subset=["Forward PE"]).sort_values("Date")
        if rows.empty or rows.iloc[-1]["Date"] != day:
            continue
        fpe = num(rows.iloc[-1]["Forward PE"])
        if fpe is None or _pe_jumped(rows["Forward PE"]):
            continue
        coverage = _coverage(rows.iloc[-1]["Forward PE coverage"])
        if coverage is None or coverage < MIN_QQQ_PE_COVERAGE:
            continue
        items.append({"etf": etf, "name": name, "forward_pe": fpe})
    return sorted(items, key=lambda x: -x["forward_pe"])


def _fetch_qqq_pe_once(market_date=None):
    pe_url, source_commit = _latest_pe_source()
    df = pd.read_excel(BytesIO(get(pe_url).content), engine="openpyxl")
    required = {
        "Date", "ETF", "PE Ratio", "Forward PE",
        "PE coverage", "Forward PE coverage",
    }
    missing = required.difference(df.columns)
    if missing:
        raise RuntimeError(f"PE history missing columns: {sorted(missing)}")

    df = df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    df["ETF"] = df["ETF"].astype(str).str.upper().str.strip()
    for col in ["PE Ratio", "Forward PE", "PE coverage", "Forward PE coverage"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    rows = df[(df["ETF"] == "QQQ") & df["Date"].notna()].sort_values("Date")
    if rows.empty:
        raise RuntimeError("No QQQ rows found in ETF_PE_history.xlsx")

    # One coherent row only. Never mix a fresh trailing PE with an older forward PE.
    row = rows.iloc[-1]
    row_date = pd.Timestamp(row["Date"]).date()
    if market_date:
        expected = pd.Timestamp(market_date).date()
        if row_date < expected:
            raise RuntimeError(
                f"QQQ PE history is stale: latest={row_date.isoformat()}, market_date={expected.isoformat()}"
            )

    trailing_pe = num(row["PE Ratio"])
    forward_pe = num(row["Forward PE"])
    pe_coverage = _coverage(row["PE coverage"])
    forward_pe_coverage = _coverage(row["Forward PE coverage"])

    if trailing_pe is None or forward_pe is None:
        raise RuntimeError(
            f"Latest QQQ PE row {row_date.isoformat()} is missing trailing or forward PE"
        )
    if pe_coverage is None or pe_coverage < MIN_QQQ_PE_COVERAGE:
        raise RuntimeError(
            f"Latest QQQ trailing PE coverage is too low: {pe_coverage}"
        )
    if forward_pe_coverage is None or forward_pe_coverage < MIN_QQQ_PE_COVERAGE:
        raise RuntimeError(
            f"Latest QQQ forward PE coverage is too low: {forward_pe_coverage}"
        )

    row_date_text = row_date.isoformat()
    history = rows["Forward PE"].dropna()
    rank = round(float((history <= forward_pe).mean() * 100), 2)
    suspect = _pe_jumped(history)
    scored = len(history) >= MIN_PE_HISTORY and not suspect
    signal, explanation = qqq_pe_signal(rank)
    previous = None
    if len(history) > 1:
        earlier = history.iloc[:-1]
        prev_rank = float((earlier <= earlier.iloc[-1]).mean() * 100)
        previous = {"value": round(float(earlier.iloc[-1]), 4), "signal": qqq_pe_signal(prev_rank)[0]}
    return {
        "etfs": _etf_valuations(df, row["Date"]),
        "nasdaq100": {
            "market": "纳斯达克100",
            "trailing_pe": trailing_pe,
            "forward_pe": forward_pe,
            "source_symbol": "QQQ",
            "is_etf_proxy": True,
            "pe_coverage": pe_coverage,
            "forward_pe_coverage": forward_pe_coverage,
            "pe_date": row_date_text,
            "forward_pe_date": row_date_text,
            "date": row_date_text,
            "source": "weekly-etf-report / ETF_PE_history.xlsx",
            "source_commit": source_commit,
            "history_percentile": rank,
            "history_sessions": len(history),
            "suspect": suspect,
            "scored": scored,
            "previous": previous,
            "signal": signal,
            "explanation": explanation,
        }
    }


def fetch_qqq_pe(market_date=None, attempts=None, retry_seconds=None):
    """Wait for the upstream ETF report, then fail closed if it is still stale.

    Each attempt resolves the latest commit touching ETF_PE_history.xlsx and
    downloads that immutable SHA, avoiding raw.githubusercontent branch-cache
    ambiguity while still allowing the upstream workflow time to finish.
    """
    last_error = None
    if attempts is None:
        attempts = _env_int("QQQ_PE_ATTEMPTS", QQQ_PE_ATTEMPTS, minimum=1)
    if retry_seconds is None:
        retry_seconds = _env_float("QQQ_PE_RETRY_SECONDS", QQQ_PE_RETRY_SECONDS, minimum=0.0)
    attempts = max(1, int(attempts))
    retry_seconds = max(0.0, float(retry_seconds))
    for attempt in range(1, attempts + 1):
        try:
            return _fetch_qqq_pe_once(market_date=market_date)
        except Exception as exc:
            last_error = exc
            if attempt >= attempts:
                break
            print(
                f"QQQ PE not ready (attempt {attempt}/{attempts}): {exc}. "
                f"Retrying in {retry_seconds:g}s...",
                flush=True,
            )
            time.sleep(retry_seconds)
    raise RuntimeError(f"QQQ PE unavailable after {attempts} attempt(s): {last_error}")


def safe(name, fn, errors, fallback):
    try: return fn()
    except Exception as exc: errors.append(f"{name}: {exc}"); return fallback


def _iso_date(value):
    if not value:
        return None
    try:
        return pd.Timestamp(value).date()
    except Exception:
        return None


OPTIONAL_METRIC_TARGETS = {
    "Equity Put/Call": ("equity_put_call", "value"),
    "Fear & Greed": ("fear_greed", "value"),
    "AAII": ("aaii_sentiment", "bull_bear_spread"),
    "Gold/Copper": ("gold_copper_ratio", "value"),
}


def _degrade_optional_metric(macro, name):
    target = OPTIONAL_METRIC_TARGETS.get(name)
    if not target:
        return
    macro_key, field = target
    item = macro.get(macro_key)
    if not isinstance(item, dict):
        return
    item[field] = None
    if macro_key == "aaii_sentiment":
        item["bullish"] = None
        item["neutral"] = None
        item["bearish"] = None
    if "percentile_3y" in item:
        item["percentile_1y"] = None
        item["percentile_3y"] = None
        item["percentile_5y"] = None
    item["signal"] = "中立"
    item["previous"] = None
    item["explanation"] = f"{name}数据陈旧，已降级忽略"


def validate_publish_quality(market_date, vol, macro, valuation, trend, now=None, errors=None):
    """Block publication when too much of the market snapshot is missing or stale."""
    market_day = _iso_date(market_date)
    if market_day is None:
        raise RuntimeError("Market date is missing or invalid")

    toronto_today = market_now(now).date()
    market_age = (toronto_today - market_day).days
    if market_age < 0 or market_age > 4:
        raise RuntimeError(
            f"Market date is stale or future-dated: {market_day.isoformat()} "
            f"({market_age} days from Toronto today)"
        )

    qqq = valuation.get("nasdaq100", {})
    metrics = {
        "VIX": (vol.get("vix", {}).get("value"), vol.get("vix", {}).get("date"), 0),
        "VXN": (vol.get("vxn", {}).get("value"), vol.get("vxn", {}).get("date"), 1),
        "Equity Put/Call": (macro.get("equity_put_call", {}).get("value"), macro.get("equity_put_call", {}).get("date"), 4),
        "Fear & Greed": (macro.get("fear_greed", {}).get("value"), macro.get("fear_greed", {}).get("date"), 4),
        "AAII": (macro.get("aaii_sentiment", {}).get("bull_bear_spread"), macro.get("aaii_sentiment", {}).get("date"), 10),
        "Gold/Copper": (macro.get("gold_copper_ratio", {}).get("value"), macro.get("gold_copper_ratio", {}).get("date"), 4),
        "10Y Treasury": (macro.get("treasury_10y", {}).get("value"), macro.get("treasury_10y", {}).get("date"), 4),
        "QQQ Forward PE": (qqq.get("forward_pe"), qqq.get("forward_pe_date") or qqq.get("date"), 4),
        "QQQ 200-day trend": (trend.get("sma200"), trend.get("date"), 0),
    }

    available = {name: value is not None for name, (value, _date, _lag) in metrics.items()}
    required = ["VIX", "VXN", "10Y Treasury", "QQQ Forward PE", "QQQ 200-day trend"]
    required_set = set(required)
    missing_required = [name for name in required if not available[name]]
    if missing_required:
        raise RuntimeError("Missing required indicators: " + ", ".join(missing_required))

    source_age_days = {}
    degraded = []
    for name, (value, date_text, max_lag) in metrics.items():
        if value is None:
            continue
        source_day = _iso_date(date_text)
        if source_day is None:
            message = f"{name} has a value but no valid source date"
            if name in required_set:
                raise RuntimeError(message)
            _degrade_optional_metric(macro, name)
            available[name] = False
            degraded.append(name)
            if errors is not None:
                errors.append(f"{name} degraded: {message}")
            continue
        delta = (market_day - source_day).days
        # Survey/update dates and the PE workbook's recovery stamp may postdate
        # the session, but never the observation date. Price bars may not.
        latest = toronto_today if name in {"Fear & Greed", "AAII", "QQQ Forward PE"} else market_day
        if source_day > latest or abs(delta) > max_lag:
            message = (
                f"{name} is stale/incoherent: source={source_day.isoformat()}, "
                f"market={market_day.isoformat()}, delta={delta}d, allowed={max_lag}d"
            )
            if name in required_set:
                raise RuntimeError(message)
            _degrade_optional_metric(macro, name)
            available[name] = False
            degraded.append(name)
            if errors is not None:
                errors.append(f"{name} degraded: {message}")
            continue
        source_age_days[name] = delta

    available_count = sum(available.values())
    if available_count < MIN_AVAILABLE_INDICATORS:
        missing = [name for name, ok in available.items() if not ok]
        raise RuntimeError(
            f"Only {available_count}/{len(metrics)} indicators are valid; "
            f"minimum is {MIN_AVAILABLE_INDICATORS}. Missing: {', '.join(missing)}"
        )

    pe_coverage = _coverage(qqq.get("pe_coverage"))
    fpe_coverage = _coverage(qqq.get("forward_pe_coverage"))
    if pe_coverage is None or pe_coverage < MIN_QQQ_PE_COVERAGE:
        raise RuntimeError(f"QQQ trailing PE coverage too low: {pe_coverage}")
    if fpe_coverage is None or fpe_coverage < MIN_QQQ_PE_COVERAGE:
        raise RuntimeError(f"QQQ forward PE coverage too low: {fpe_coverage}")

    return {
        "status": "pass",
        "available_count": available_count,
        "total_indicators": len(metrics),
        "minimum_required": MIN_AVAILABLE_INDICATORS,
        "required_indicators": required,
        "degraded_indicators": degraded,
        "qqq_min_pe_coverage": MIN_QQQ_PE_COVERAGE,
        "source_age_days_vs_market_date": source_age_days,
    }


def risk_signal(vix_rank, below_trend):
    stressed = vix_rank is not None and vix_rank >= VIX_STRESS_PERCENTILE
    return RISK_LEVELS[int(bool(below_trend)) + int(stressed)], stressed


def _opportunity(signals):
    score = sum(s == "偏买" for s in signals.values()) - sum(s == "偏卖" for s in signals.values())
    return "高" if score >= 2 else "低" if score <= -2 else "中", score


def build_signals(vol, macro, valuation, trend):
    """Two separate readings: risk (will it be rough?) and opportunity (is fear priced in?).

    They often rise together: panic is dangerous now and tends to pay later.
    """
    qqq = valuation["nasdaq100"]
    vix, vxn = vol["vix"], vol["vxn"]
    votes, prev_votes = {}, {}

    # VIX and VXN agree on ~85% of days, so together they cast one vote.
    votes["volatility"] = vol_signal("VIX/VXN", (vix["percentile_3y"] + vxn["percentile_3y"]) / 2)[0]
    if vix.get("previous") and vxn.get("previous"):
        prev_votes["volatility"] = vol_signal("VIX/VXN", (vix["previous"]["percentile_3y"] + vxn["previous"]["percentile_3y"]) / 2)[0]
    others = {key: macro[key] for key in ("equity_put_call", "fear_greed", "aaii_sentiment", "gold_copper_ratio", "treasury_10y")}
    if qqq.get("scored"):
        others["forward_pe"] = qqq
    for key, item in others.items():
        value = item.get("bull_bear_spread") if key == "aaii_sentiment" else item.get("forward_pe") if key == "forward_pe" else item.get("value")
        if value is None:
            continue
        votes[key] = item["signal"]
        prev_votes[key] = (item.get("previous") or item)["signal"]

    level, score = _opportunity(votes)
    prev_level = _opportunity(prev_votes)[0] if len(prev_votes) == len(votes) else None
    risk, stressed = risk_signal(vix["percentile_3y"], trend["below"])
    prev_risk = risk_signal(vix["previous"]["percentile_3y"], trend["previous_below"])[0] if vix.get("previous") else None
    return {
        "risk": {"level": risk, "previous_level": prev_risk, "below_200d": bool(trend["below"]), "vix_stressed": stressed},
        "opportunity": {
            "level": level, "previous_level": prev_level, "score": score, "votes": votes,
            "plus_count": sum(v == "偏买" for v in votes.values()), "minus_count": sum(v == "偏卖" for v in votes.values()),
        },
        "method_note": "风险=QQQ是否低于200日均线+VIX是否处于过去3年高位(P75)。机会=反向情绪与估值投票，VIX/VXN合并为一票；Forward PE满252个交易日历史后才计分。",
        "disclaimer": "仅供参考，不构成任何投资建议。",
    }


def build_indicators(vol, macro, valuation):
    """Eight display-ready readings with plain-language state and the prior session's value."""
    qqq, aaii = valuation["nasdaq100"], macro["aaii_sentiment"]
    specs = [
        ("vix", "VIX", vol["vix"], vol["vix"]["value"], 1, ""),
        ("vxn", "VXN", vol["vxn"], vol["vxn"]["value"], 1, ""),
        ("equity_put_call", "看跌看涨比", macro["equity_put_call"], macro["equity_put_call"]["value"], 2, ""),
        ("fear_greed", "恐惧贪婪", macro["fear_greed"], macro["fear_greed"]["value"], 0, ""),
        ("aaii_sentiment", "散户多空差", aaii, aaii["bull_bear_spread"], 0, ""),
        ("gold_copper_ratio", "金铜比", macro["gold_copper_ratio"], macro["gold_copper_ratio"]["value"], 0, ""),
        ("treasury_10y", "10年美债", macro["treasury_10y"], macro["treasury_10y"]["value"], 2, "%"),
        ("forward_pe", "纳指远期PE", qqq, qqq["forward_pe"], 1, "x"),
    ]
    items = []
    for key, name, item, value, digits, unit in specs:
        signal = item["signal"] if value is not None else "中立"
        scored = value is not None and (key != "forward_pe" or bool(qqq.get("scored")))
        state = STATES[key].get(signal, "中性") if value is not None else "缺数据"
        if key == "forward_pe" and item.get("suspect"):
            state = "待核实"
        elif key == "forward_pe" and not scored and signal != "中立":
            state = "低位" if signal == "偏买" else "高位"
        items.append({
            "key": key, "name": name, "value": value, "digits": digits, "unit": unit, "state": state,
            "signal": signal if scored else "中立", "scored": scored,
            "previous": (item.get("previous") or {}).get("value"), "weekly": key == "aaii_sentiment",
            "percentile_3y": item.get("percentile_3y"),
        })
    return items


def build_highlight(signals, indicators, trend):
    """The one line worth stopping for: a level change, then a new extreme, then the furthest extreme."""
    risk = signals["risk"]
    if risk["previous_level"] and risk["previous_level"] != risk["level"]:
        verb = "升到" if RISK_LEVELS.index(risk["level"]) > RISK_LEVELS.index(risk["previous_level"]) else "降到"
        return {"kind": "risk_change", "title": f"风险{verb}“{risk['level']}”", "detail": f"昨天还是“{risk['previous_level']}”"}
    # VXN mirrors VIX, and VIX is the name viewers know.
    ranked = [x for x in indicators if x["key"] != "vxn" and x["percentile_3y"] is not None and x["value"] is not None]
    top = max(ranked, key=lambda x: abs(x["percentile_3y"] - 50))
    rank = top["percentile_3y"]
    if rank >= 90 or rank <= 10:
        high = rank >= 50
        share = min(99, max(1, round(rank if high else 100 - rank)))
        return {"kind": "extreme", "title": f"{top['name']} {top['value']:.{top['digits']}f}{top['unit']}", "detail": f"比过去3年{share}%的日子都{'高' if high else '低'}"}
    side = "低" if trend["below"] else "高"
    return {"kind": "trend", "title": f"QQQ {trend['close']:.0f}", "detail": f"比200日线{side}{abs(trend['gap_pct']):.1f}%"}


def _fetch_vol_entry(symbol, label, market, errors, now=None, session_day=None):
    try:
        # VIX establishes the report date; VXN retains its independent one-day lag allowance.
        options = {"session_day": session_day, "attempts": 3, "retry_seconds": 5} if session_day else {}
        s = close_series(symbol, now=now, **options)
        return {
            "label": label, "market": market, "source_symbol": symbol, "source": "Yahoo Finance",
            **ranked_metric(s, lambda rank: vol_signal(label, rank)),
        }
    except Exception as exc:
        errors.append(f"{label} ({symbol}): {exc}")
        return {
            "label": label, "market": market, "source_symbol": symbol,
            "value": None, "percentile_1y": None, "percentile_3y": None, "percentile_5y": None,
            "date": "", "source": "Yahoo Finance",
            "signal": "中立", "explanation": f"{label}抓取失败",
        }


def compute_risk_score(signals: dict, vol: dict, macro: dict, trend: dict) -> int:
    """Compute a deterministic 0-100 composite risk score from existing signals (no LLM)."""
    risk_level = str((signals.get("risk") or {}).get("level") or "中")
    base = {"低": 22.0, "中": 54.0, "高": 82.0}.get(risk_level, 50.0)
    vix_p3y = num((vol.get("vix") or {}).get("percentile_3y"), allow_zero=True)
    if vix_p3y is not None:
        base += (vix_p3y - 50.0) * 0.22
    gap_pct = trend.get("gap_pct")
    if isinstance(gap_pct, (int, float)) and math.isfinite(gap_pct):
        base += min(10.0, abs(gap_pct) * 0.7) if gap_pct < 0 else -min(8.0, gap_pct * 0.4)
    fg = num((macro.get("fear_greed") or {}).get("value"), allow_zero=True)
    if fg is not None:
        base += (50.0 - fg) * 0.12
    return max(5, min(98, int(round(base))))


def compute_snapshot_risk_score(snap_data: dict) -> int:
    """Recover a consistent 0-100 risk score from any historical snapshot entry."""
    explicit = snap_data.get("risk_score")
    if isinstance(explicit, (int, float)) and math.isfinite(explicit):
        return max(5, min(98, int(round(explicit))))
    risk_level = str(snap_data.get("risk_level") or "中")
    base = {"低": 22.0, "中": 54.0, "高": 82.0}.get(risk_level, 50.0)
    vix_p3y = num(snap_data.get("vix_p3y"), allow_zero=True)
    if vix_p3y is not None:
        base += (vix_p3y - 50.0) * 0.22
    gap = snap_data.get("qqq_gap_pct")
    if isinstance(gap, (int, float)) and math.isfinite(gap):
        base += min(10.0, abs(gap) * 0.7) if gap < 0 else -min(8.0, gap * 0.4)
    fg = num(snap_data.get("fear_greed"), allow_zero=True)
    if fg is not None:
        base += (50.0 - fg) * 0.12
    return max(5, min(98, int(round(base))))


def build_snapshot_context(payload: dict, snapshots: dict | None = None) -> dict:
    """Build cross-day deltas and a 5-point risk-score trend from ``snapshots/market-risk.json``.

    Safely degrades when ``snapshots`` is empty or absent (first run).
    """
    market_date = str(payload.get("market_date") or "")
    signals = payload.get("signals") or {}
    vol = payload.get("volatility") or {}
    macro = payload.get("macro") or {}
    val = payload.get("valuation") or {}
    trend = payload.get("trend") or {}

    risk_score = compute_risk_score(signals, vol, macro, trend)
    risk_level = str((signals.get("risk") or {}).get("level") or "中")

    prior_items: list[tuple[str, dict]] = []
    if isinstance(snapshots, dict):
        for day_key, entry in sorted(snapshots.items()):
            d_str = str(day_key).strip()[:10]
            if market_date and d_str >= market_date:
                continue
            snap_data = entry.get("data") if isinstance(entry, dict) and isinstance(entry.get("data"), dict) else entry
            if isinstance(snap_data, dict):
                prior_items.append((d_str, snap_data))

    prev_date = prior_items[-1][0] if prior_items else None
    prev_data = prior_items[-1][1] if prior_items else None

    def _pct_diff(cur, prev):
        if cur is None or prev is None:
            return None
        try:
            c, p = float(cur), float(prev)
            if not (math.isfinite(c) and math.isfinite(p)) or p == 0:
                return None
            return round((c - p) / abs(p) * 100.0, 2)
        except (TypeError, ValueError):
            return None

    def _abs_diff(cur, prev):
        if cur is None or prev is None:
            return None
        try:
            c, p = float(cur), float(prev)
            if not (math.isfinite(c) and math.isfinite(p)):
                return None
            return round(c - p, 2)
        except (TypeError, ValueError):
            return None

    prev_risk_score = compute_snapshot_risk_score(prev_data) if prev_data else None
    etf_pe_deltas: dict[str, float] = {}
    if prev_data and isinstance(prev_data.get("etf_pes"), dict):
        prev_etfs = prev_data["etf_pes"]
        for row in val.get("etfs") or []:
            sym = str(row.get("etf") or "")
            if sym and sym in prev_etfs:
                pct_d = _pct_diff(row.get("forward_pe"), prev_etfs.get(sym))
                if pct_d is not None:
                    etf_pe_deltas[sym] = pct_d

    recent_trend = [
        {
            "date": d_str,
            "label": f"{int(d_str[5:7])}/{int(d_str[8:10])}" if len(d_str) >= 10 else d_str,
            "risk_score": compute_snapshot_risk_score(s_data),
            "risk_level": str(s_data.get("risk_level") or "中"),
        }
        for d_str, s_data in prior_items[-4:]
    ]
    if len(market_date) >= 10:
        recent_trend.append(
            {
                "date": market_date,
                "label": f"{int(market_date[5:7])}/{int(market_date[8:10])}",
                "risk_score": risk_score,
                "risk_level": risk_level,
            }
        )

    return {
        "has_history": bool(prev_data),
        "previous_date": prev_date,
        "risk_score": risk_score,
        "previous_risk_score": prev_risk_score,
        "risk_score_delta": None if prev_risk_score is None else (risk_score - prev_risk_score),
        "previous_risk_level": (prev_data or {}).get("risk_level"),
        "vix_delta_pct": _pct_diff((vol.get("vix") or {}).get("value"), (prev_data or {}).get("vix")),
        "fear_greed_delta": _abs_diff((macro.get("fear_greed") or {}).get("value"), (prev_data or {}).get("fear_greed")),
        "qqq_delta_pct": _pct_diff(trend.get("close"), (prev_data or {}).get("qqq_close")),
        "forward_pe_delta": _abs_diff((val.get("nasdaq100") or {}).get("forward_pe"), (prev_data or {}).get("forward_pe")),
        "etf_pe_deltas": etf_pe_deltas,
        "recent_risk_trend": recent_trend,
    }


def build_compact_snapshot(payload: dict) -> dict:
    """Build compact 14-day snapshot payload for ``snapshots/market-risk.json``."""
    signals = payload.get("signals") or {}
    vol = payload.get("volatility") or {}
    macro = payload.get("macro") or {}
    val_root = payload.get("valuation") or {}
    val = val_root.get("nasdaq100") or {}
    trend = payload.get("trend") or {}
    etf_pes = {
        str(x["etf"]): x["forward_pe"]
        for x in (val_root.get("etfs") or [])
        if isinstance(x, dict) and x.get("etf") and x.get("forward_pe") is not None
    }
    indicator_values = {
        str(x["key"]): x["value"]
        for x in (payload.get("indicators") or [])
        if isinstance(x, dict) and x.get("key") and x.get("value") is not None
    }
    return {
        "market_date": str(payload.get("market_date") or ""),
        "risk_level": (signals.get("risk") or {}).get("level"),
        "risk_score": compute_risk_score(signals, vol, macro, trend),
        "opportunity_level": (signals.get("opportunity") or {}).get("level"),
        "opportunity_score": (signals.get("opportunity") or {}).get("score"),
        "qqq_close": trend.get("close"),
        "qqq_gap_pct": trend.get("gap_pct"),
        "qqq_below_200d": trend.get("below"),
        "vix": (vol.get("vix") or {}).get("value"),
        "vix_p3y": (vol.get("vix") or {}).get("percentile_3y"),
        "vxn": (vol.get("vxn") or {}).get("value"),
        "fear_greed": (macro.get("fear_greed") or {}).get("value"),
        "forward_pe": val.get("forward_pe"),
        "etf_pes": etf_pes,
        "indicator_values": indicator_values,
        "highlight": payload.get("highlight"),
    }


def main():
    run_now = market_now()
    errors, vol = [], {}
    vix_symbol, vix_label, vix_market = VOL["vix"]
    session_day = latest_completed_bar_cutoff(run_now)
    vol["vix"] = _fetch_vol_entry(vix_symbol, vix_label, vix_market, errors, now=run_now, session_day=session_day)
    market_date = vol["vix"].get("date")
    if vol["vix"]["value"] is None or market_date != session_day.isoformat():
        print(f"ERROR: 行情未就绪，^VIX 目标交易日 {session_day}，最新收盘日 {market_date}", file=sys.stderr)
        return 1

    put_call_anchor = session_day

    # Fetch independent HTTP sources concurrently while Yahoo Finance series run sequentially.
    with ThreadPoolExecutor(max_workers=4) as executor:
        put_call_future = executor.submit(fetch_put_call, max_date=put_call_anchor, now=run_now)
        fear_greed_future = executor.submit(fetch_fear_greed, now=run_now)
        aaii_future = executor.submit(fetch_aaii, now=run_now)
        pe_future = executor.submit(fetch_qqq_pe, market_date=market_date)

        vxn_symbol, vxn_label, vxn_market = VOL["vxn"]
        vol["vxn"] = _fetch_vol_entry(vxn_symbol, vxn_label, vxn_market, errors, now=run_now)
        gold_copper = safe("Gold/Copper", lambda: fetch_gold_copper(now=run_now), errors, {"value": None, "date": "", "source": "Yahoo Finance GC=F / HG=F", "percentile_1y": None, "percentile_3y": None, "percentile_5y": None, "signal": "中立", "explanation": "抓取失败"})
        treasury = safe("10Y Treasury", lambda: fetch_treasury(now=run_now), errors, {"value": None, "unit": "percent", "date": "", "source": "Yahoo Finance ^TNX", "percentile_1y": None, "percentile_3y": None, "percentile_5y": None, "signal": "中立", "explanation": "抓取失败"})

        trend = safe("QQQ trend", lambda: fetch_trend(session_day, now=run_now), errors, {})
        record = None
        if is_last_session_of_week(session_day):
            record = safe("Risk record", lambda: fetch_risk_record(now=run_now), errors, None)

        macro = {
            "equity_put_call": safe("Equity Put/Call", put_call_future.result, errors, {"value": None, "date": "", "source": "Cboe", "signal": "中立", "explanation": "抓取失败"}),
            "fear_greed": safe("Fear & Greed", fear_greed_future.result, errors, {"value": None, "rating": "", "date": "", "source": "CNN Fear & Greed", "signal": "中立", "explanation": "抓取失败"}),
            "aaii_sentiment": safe("AAII Sentiment", aaii_future.result, errors, {"bullish": None, "neutral": None, "bearish": None, "bull_bear_spread": None, "date": "", "frequency": "weekly", "source": "AAII Sentiment Survey", "source_url": "", "signal": "中立", "explanation": "抓取失败"}),
            "gold_copper_ratio": gold_copper,
            "treasury_10y": treasury,
        }
        valuation = safe(
            "QQQ PE history",
            pe_future.result,
            errors,
            {"nasdaq100": {"market": "纳斯达克100", "trailing_pe": None, "forward_pe": None, "source_symbol": "QQQ", "is_etf_proxy": True, "pe_coverage": None, "forward_pe_coverage": None, "pe_date": "", "forward_pe_date": "", "date": "", "source": "weekly-etf-report / ETF_PE_history.xlsx", "source_commit": None, "signal": "中立", "explanation": "纳斯达克100 Forward PE抓取失败"}, "etfs": []},
        )

    try:
        quality_gate = validate_publish_quality(market_date, vol, macro, valuation, trend, now=run_now, errors=errors)
    except Exception as exc:
        errors.append(f"Publish quality gate: {exc}")
        print("ERROR: publication blocked by data-quality gate.", file=sys.stderr)
        for error in errors:
            print(f" - {error}", file=sys.stderr)
        return 1

    signals = build_signals(vol, macro, valuation, trend)
    indicators = build_indicators(vol, macro, valuation)
    payload = {
        "market_date": market_date,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "volatility": vol,
        "macro": macro,
        "valuation": valuation,
        "trend": trend,
        "signals": signals,
        "indicators": indicators,
        "highlight": build_highlight(signals, indicators, trend),
        "risk_record": record,
        "quality_gate": quality_gate,
        "errors": errors,
    }
    recent_snapshots = history_store.load_recent_snapshots_safe("market-risk", now=run_now)
    payload["snapshot_context"] = build_snapshot_context(payload, recent_snapshots)
    out = Path(__file__).resolve().parent / "output"; out.mkdir(exist_ok=True); path = out / "latest_data.json"; path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    history_store.stage_pending_snapshot(
        out / "pending_snapshot.json",
        channel="market-risk",
        snapshot=build_compact_snapshot(payload),
        market_date=market_date,
        message=f"Record market-risk snapshot for {market_date}",
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2)); print(f"\nSaved to: {path}"); return 0


if __name__ == "__main__":
    raise SystemExit(main())
