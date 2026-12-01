from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import html, json, os, re, sys, threading, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import yfinance as yf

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


def latest_completed_bar_cutoff(now=None):
    """Latest calendar date whose US cash market session can be complete.

    Before 16:00 Eastern on a weekday, pre-market/intraday bars for today
    (notably ^VIX global hours and 24h futures GC=F/HG=F) are incomplete and
    must be excluded so morning recoveries and delayed runs use the last
    completed session. After 16:00 Eastern or on weekends, future-dated bars
    (such as Sunday evening futures printing Monday's date) are also excluded.
    """
    dt = market_now(now)
    if dt.weekday() < 5 and dt.hour < 16:
        return dt.date() - timedelta(days=1)
    return dt.date()


def filter_completed_bars(series, now=None):
    cutoff = latest_completed_bar_cutoff(now)
    return series[series.index.date <= cutoff]


def num(value):
    try:
        value = float(value)
        return round(value, 4) if pd.notna(value) and value > 0 else None
    except (TypeError, ValueError):
        return None


def close_series(symbol, now=None, attempts=3, retry_seconds=2.0):
    last_error = None
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            df = yf.Ticker(symbol).history(period="5y", interval="1d", auto_adjust=False, actions=False)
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
            if s.empty:
                raise RuntimeError(f"No completed-session closes returned for {symbol}")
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


def qqq_pe_signal(v):
    if v is None: return "中立", "纳斯达克100 Forward PE缺少数据"
    if v <= 22: return "偏买", "纳斯达克100 Forward PE偏低，估值相对便宜"
    if v >= 30: return "偏卖", "纳斯达克100 Forward PE偏高，估值相对偏贵"
    return "中立", "纳斯达克100 Forward PE处于中性区间"


def fetch_put_call(max_date=None, now=None):
    errors = []
    anchor = max_date or latest_completed_bar_cutoff(now)
    for back in range(11):
        d = anchor - timedelta(days=back)
        if d.weekday() >= 5:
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
        except ValueError:
            as_of = market_now(now).date().isoformat()
    else:
        as_of = market_now(now).date().isoformat()
    value = round(float(item["score"]), 2); signal, explanation = fgi_signal(value)
    return {"value": value, "rating": str(item.get("rating", "")), "date": as_of, "source": "CNN Fear & Greed", "signal": signal, "explanation": explanation}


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
    s = ratio_series("GC=F", "HG=F", now=now); p1, p3, p5 = pct(s, 1), pct(s, 3), pct(s, 5); signal, explanation = gold_copper_signal(p3)
    return {"value": round(float(s.iloc[-1]), 4), "date": s.index[-1].date().isoformat(), "source": "Yahoo Finance GC=F / HG=F", "percentile_1y": p1, "percentile_3y": p3, "percentile_5y": p5, "signal": signal, "explanation": explanation, "note": "绝对值受期货报价单位影响，综合判断只使用历史百分位。"}


def fetch_treasury(now=None):
    raw = close_series("^TNX", now=now); s = raw / 10 if float(raw.tail(60).median()) > 20 else raw
    p1, p3, p5 = pct(s, 1), pct(s, 3), pct(s, 5); signal, explanation = treasury_signal(p3)
    return {"value": round(float(s.iloc[-1]), 4), "unit": "percent", "date": s.index[-1].date().isoformat(), "source": "Yahoo Finance ^TNX", "percentile_1y": p1, "percentile_3y": p3, "percentile_5y": p5, "signal": signal, "explanation": explanation}


def _coverage(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(value) or value < 0:
        return None
    if value > 1.5:
        value /= 100.0
    return round(value, 4) if 0 <= value <= 1.0 else None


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
    signal, explanation = qqq_pe_signal(forward_pe)
    return {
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


def validate_publish_quality(market_date, vol, macro, valuation, now=None):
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
    }

    available = {name: value is not None for name, (value, _date, _lag) in metrics.items()}
    required = ["VIX", "VXN", "10Y Treasury", "QQQ Forward PE"]
    missing_required = [name for name in required if not available[name]]
    if missing_required:
        raise RuntimeError("Missing required indicators: " + ", ".join(missing_required))

    available_count = sum(available.values())
    if available_count < MIN_AVAILABLE_INDICATORS:
        missing = [name for name, ok in available.items() if not ok]
        raise RuntimeError(
            f"Only {available_count}/{len(metrics)} indicators are valid; "
            f"minimum is {MIN_AVAILABLE_INDICATORS}. Missing: {', '.join(missing)}"
        )

    source_age_days = {}
    for name, (value, date_text, max_lag) in metrics.items():
        if value is None:
            continue
        source_day = _iso_date(date_text)
        if source_day is None:
            raise RuntimeError(f"{name} has a value but no valid source date")
        delta = (market_day - source_day).days
        source_age_days[name] = delta
        if abs(delta) > max_lag:
            raise RuntimeError(
                f"{name} is stale/incoherent: source={source_day.isoformat()}, "
                f"market={market_day.isoformat()}, delta={delta}d, allowed={max_lag}d"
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
        "qqq_min_pe_coverage": MIN_QQQ_PE_COVERAGE,
        "source_age_days_vs_market_date": source_age_days,
    }


def overall(vol, macro, valuation):
    details = []
    for key in ["vix", "vxn"]:
        item = vol[key]
        details.append({"indicator": item["label"], "signal": item["signal"], "reason": item["explanation"], "included": item["value"] is not None})
    for key, label in [("equity_put_call", "Equity Put/Call Ratio"), ("fear_greed", "Fear & Greed Index"), ("aaii_sentiment", "AAII Bull-Bear Spread"), ("gold_copper_ratio", "Gold / Copper Ratio"), ("treasury_10y", "10Y Treasury Yield")]:
        item = macro[key]; available = item.get("bull_bear_spread") is not None if key == "aaii_sentiment" else item.get("value") is not None
        details.append({"indicator": label, "signal": item["signal"], "reason": item["explanation"], "included": available})
    qqq = valuation["nasdaq100"]
    details.append({"indicator": "纳斯达克100 Forward PE", "signal": qqq["signal"], "reason": qqq["explanation"], "included": qqq["forward_pe"] is not None})
    valid = [x for x in details if x["included"]]; buy = sum(x["signal"] == "偏买" for x in valid); neutral = sum(x["signal"] == "中立" for x in valid); sell = sum(x["signal"] == "偏卖" for x in valid); score = buy - sell
    return {"result": "偏买" if score >= 2 else "偏卖" if score <= -2 else "中立", "score": score, "buy_count": buy, "neutral_count": neutral, "sell_count": sell, "available_count": len(valid), "missing_count": len(details) - len(valid), "details": details, "method_note": "VIX、VXN、Put/Call、Fear & Greed、AAII及Gold/Copper采用反向情绪信号；10Y Treasury采用方向信号；估值只读取QQQ的PE与Forward PE。", "disclaimer": "仅供参考，不构成任何投资建议。"}


def _fetch_vol_entry(symbol, label, market, errors, now=None):
    try:
        s = close_series(symbol, now=now)
        p1, p3, p5 = pct(s, 1), pct(s, 3), pct(s, 5)
        signal, explanation = vol_signal(label, p3)
        return {
            "label": label, "market": market, "source_symbol": symbol,
            "value": round(float(s.iloc[-1]), 4),
            "percentile_1y": p1, "percentile_3y": p3, "percentile_5y": p5,
            "date": s.index[-1].date().isoformat(), "source": "Yahoo Finance",
            "signal": signal, "explanation": explanation,
        }
    except Exception as exc:
        errors.append(f"{label} ({symbol}): {exc}")
        return {
            "label": label, "market": market, "source_symbol": symbol,
            "value": None, "percentile_1y": None, "percentile_3y": None, "percentile_5y": None,
            "date": "", "source": "Yahoo Finance",
            "signal": "中立", "explanation": f"{label}抓取失败",
        }


def main():
    run_now = market_now()
    errors, vol = [], {}
    vix_symbol, vix_label, vix_market = VOL["vix"]
    vol["vix"] = _fetch_vol_entry(vix_symbol, vix_label, vix_market, errors, now=run_now)
    if vol["vix"]["value"] is None:
        print("ERROR: VIX data is required.", file=sys.stderr)
        return 1

    market_date = vol["vix"]["date"]
    put_call_anchor = min(latest_completed_bar_cutoff(run_now), pd.Timestamp(market_date).date())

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
            {"nasdaq100": {"market": "纳斯达克100", "trailing_pe": None, "forward_pe": None, "source_symbol": "QQQ", "is_etf_proxy": True, "pe_coverage": None, "forward_pe_coverage": None, "pe_date": "", "forward_pe_date": "", "date": "", "source": "weekly-etf-report / ETF_PE_history.xlsx", "source_commit": None, "signal": "中立", "explanation": "纳斯达克100 Forward PE抓取失败"}},
        )

    try:
        quality_gate = validate_publish_quality(market_date, vol, macro, valuation, now=run_now)
    except Exception as exc:
        errors.append(f"Publish quality gate: {exc}")
        print("ERROR: publication blocked by data-quality gate.", file=sys.stderr)
        for error in errors:
            print(f" - {error}", file=sys.stderr)
        return 1

    payload = {
        "market_date": market_date,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "volatility": vol,
        "macro": macro,
        "valuation": valuation,
        "overall_signal": overall(vol, macro, valuation),
        "quality_gate": quality_gate,
        "errors": errors,
    }
    out = Path(__file__).resolve().parent / "output"; out.mkdir(exist_ok=True); path = out / "latest_data.json"; path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2)); print(f"\nSaved to: {path}"); return 0


if __name__ == "__main__": raise SystemExit(main())
