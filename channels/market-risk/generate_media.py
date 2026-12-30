"""Render the daily Short: view model -> templates/short.html -> still cards and video frames.

Signal logic lives in daily_risk.py; this module only words and draws it.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import sys
from datetime import date
from pathlib import Path
from typing import Any

from playwright.async_api import Page, async_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import video_utils

W, H = 1080, 1920
FPS = 30
SCENE_SECONDS = (3.5, 4.5, 4.0, 4.0)
CARD_NAMES = ("01_signals.png", "02_indicators.png", "03_trend.png", "04_valuation.png")
RENDER_PAGES = 4
TEMPLATE = Path(__file__).resolve().parent / "templates/short.html"
WEEKDAYS = "一二三四五六日"
STYLES = ("radar", "movers", "pulse")
STYLE_META = {
    "radar": {"index": 1, "badge": "风控雷达", "en": "RISK RADAR"},
    "movers": {"index": 2, "badge": "跨资产异动", "en": "CROSS-ASSET MOVERS"},
    "pulse": {"index": 3, "badge": "情绪脉搏", "en": "SENTIMENT PULSE"},
}


def number(value: Any, digits: int = 2, unit: str = "") -> str:
    try:
        text = f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "--"
    if float(text) == 0:
        text = text.lstrip("-")
    return text + unit


def date_label(market_date: str) -> str:
    day = date.fromisoformat(market_date)
    return f"{day.month}月{day.day}日 周{WEEKDAYS[day.weekday()]}"


def compare_level(level: str, previous: str | None) -> str:
    if not previous:
        return ""
    return "和昨天一样" if previous == level else f"昨天是“{previous}”"


def _finite(value: Any) -> float | None:
    try:
        val = float(value)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _compute_fallback_risk_score(data: dict[str, Any]) -> int:
    risk_level = str((data.get("signals") or {}).get("risk", {}).get("level") or "中")
    base = {"低": 22.0, "中": 54.0, "高": 82.0}.get(risk_level, 50.0)
    vix_p3y = _finite(((data.get("volatility") or {}).get("vix") or {}).get("percentile_3y"))
    if vix_p3y is not None:
        base += (vix_p3y - 50.0) * 0.22
    gap_pct = _finite((data.get("trend") or {}).get("gap_pct"))
    if gap_pct is not None:
        base += min(10.0, abs(gap_pct) * 0.7) if gap_pct < 0 else -min(8.0, gap_pct * 0.4)
    fg = _finite(((data.get("macro") or {}).get("fear_greed") or {}).get("value"))
    if fg is not None:
        base += (50.0 - fg) * 0.12
    return max(5, min(98, int(round(base))))


def _snapshot_context(data: dict[str, Any]) -> dict[str, Any]:
    existing = data.get("snapshot_context")
    if isinstance(existing, dict) and existing.get("risk_score") is not None:
        return existing
    score = _compute_fallback_risk_score(data)
    market_date = str(data.get("market_date") or "")
    risk_level = str((data.get("signals") or {}).get("risk", {}).get("level") or "中")
    label = f"{int(market_date[5:7])}/{int(market_date[8:10])}" if len(market_date) >= 10 else market_date
    return {
        "has_history": False,
        "previous_date": None,
        "risk_score": score,
        "previous_risk_score": None,
        "risk_score_delta": None,
        "previous_risk_level": None,
        "vix_delta_pct": None,
        "fear_greed_delta": None,
        "qqq_delta_pct": None,
        "forward_pe_delta": None,
        "etf_pe_deltas": {},
        "recent_risk_trend": ([{"date": market_date, "label": label, "risk_score": score, "risk_level": risk_level}] if market_date else []),
    }


def _top_movers(data: dict[str, Any], snap_ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Rank cross-asset 6-ETF & core indicators by abs 1-day pct move (fallback to 3y deviation)."""
    candidates: list[dict[str, Any]] = []
    trend = data.get("trend") or {}
    qqq_chg = _finite(trend.get("change_1d_pct"))
    if qqq_chg is None:
        qqq_chg = _finite(snap_ctx.get("qqq_delta_pct"))
    qqq_close = _finite(trend.get("close"))
    if qqq_chg is not None and qqq_close is not None:
        candidates.append(
            {
                "key": "qqq",
                "name": "纳指 QQQ",
                "tag": "核心资产",
                "value": f"{qqq_close:.1f}",
                "pct": round(qqq_chg, 2),
                "delta": f"{qqq_chg:+.1f}%",
                "direction": 1 if qqq_chg > 0.05 else (-1 if qqq_chg < -0.05 else 0),
                "sub": f"200日线 {float(trend.get('gap_pct') or 0):+.1f}%",
            }
        )

    etf_pe_deltas = snap_ctx.get("etf_pe_deltas") if isinstance(snap_ctx.get("etf_pe_deltas"), dict) else {}
    for row in (data.get("valuation") or {}).get("etfs") or []:
        sym = str(row.get("etf") or "")
        pe = _finite(row.get("forward_pe"))
        chg = _finite(etf_pe_deltas.get(sym))
        if sym and pe is not None and chg is not None and sym != "QQQ":
            candidates.append(
                {
                    "key": f"etf_{sym.lower()}",
                    "name": f"{row.get('name', sym)} {sym}",
                    "tag": "ETF估值",
                    "value": f"{pe:.1f}x",
                    "pct": round(chg, 2),
                    "delta": f"{chg:+.1f}%",
                    "direction": 1 if chg > 0.05 else (-1 if chg < -0.05 else 0),
                    "sub": "远期PE单日变动",
                }
            )

    for item in data.get("indicators") or []:
        key = str(item.get("key") or "")
        if key == "vxn":
            continue
        cur = _finite(item.get("value"))
        prev = _finite(item.get("previous"))
        digits, unit = int(item.get("digits", 1)), str(item.get("unit") or "")
        if cur is None or prev is None or prev == 0:
            continue
        if key == "aaii_sentiment":
            continue
        pct_chg = (cur - prev) / abs(prev) * 100.0
        candidates.append(
            {
                "key": key,
                "name": str(item.get("name") or key),
                "tag": str(item.get("state") or "指标"),
                "value": number(cur, digits, unit),
                "pct": round(pct_chg, 2),
                "delta": f"{pct_chg:+.1f}%",
                "direction": 1 if pct_chg > 0.05 else (-1 if pct_chg < -0.05 else 0),
                "sub": f"昨 {number(prev, digits, unit)}",
            }
        )

    candidates.sort(key=lambda x: (-abs(x["pct"]), x["key"]))
    if len(candidates) >= 3:
        return candidates[:3]

    # Graceful fallback when previous readings are scarce (first run): rank by 3y extreme distance or ETF PE
    seen = {c["key"] for c in candidates}
    for item in sorted(
        (x for x in (data.get("indicators") or []) if x.get("value") is not None and x.get("key") not in seen),
        key=lambda x: -abs(float(x.get("percentile_3y") or 50.0) - 50.0),
    ):
        digits, unit = int(item.get("digits", 1)), str(item.get("unit") or "")
        p3 = _finite(item.get("percentile_3y"))
        candidates.append(
            {
                "key": str(item["key"]),
                "name": str(item["name"]),
                "tag": str(item.get("state") or "指标"),
                "value": number(item["value"], digits, unit),
                "pct": round((p3 - 50.0) if p3 is not None else 0.0, 1),
                "delta": f"P{round(p3)}" if p3 is not None else str(item.get("state") or "中性"),
                "direction": 1 if (p3 or 50) > 65 else (-1 if (p3 or 50) < 35 else 0),
                "sub": "3年分位监控",
            }
        )
        seen.add(str(item["key"]))
        if len(candidates) >= 3:
            break
    return candidates[:3]


def resolve_style(data: dict[str, Any], *, override: str | int | None = None) -> tuple[str, int]:
    """Select daily style (`radar` / `movers` / `pulse`) honoring `STYLE_OVERRIDE` or data/weekday triggers."""
    day = date.fromisoformat(str(data["market_date"]))
    risk = (data.get("signals") or {}).get("risk") or {}
    trend = data.get("trend") or {}
    snap_ctx = _snapshot_context(data)

    # Auto-trigger `radar` whenever risk level shifts, 200d line crosses, or an extreme move hits
    risk_changed = bool(risk.get("previous_level") and risk.get("previous_level") != risk.get("level"))
    crossed_200d = trend.get("previous_below") is not None and bool(trend.get("below")) != bool(trend.get("previous_below"))
    qqq_move = abs(_finite(trend.get("change_1d_pct")) or 0.0)
    vix_item = (data.get("volatility") or {}).get("vix") or {}
    vix_cur = _finite(vix_item.get("value"))
    vix_prev = _finite((vix_item.get("previous") or {}).get("value"))
    vix_move = abs((vix_cur - vix_prev) / vix_prev * 100.0) if (vix_cur and vix_prev) else abs(_finite(snap_ctx.get("vix_delta_pct")) or 0.0)
    extreme_trigger = risk_changed or crossed_200d or qqq_move >= 2.0 or vix_move >= 12.0

    if extreme_trigger:
        default_style = "radar"
    else:
        wd = day.weekday()
        if wd == 0:
            default_style = "radar"
        elif wd in (1, 3):
            default_style = "movers"
        elif wd in (2, 4):
            default_style = "pulse"
        else:
            default_style = STYLES[day.toordinal() % len(STYLES)]

    return video_utils.resolve_style(STYLES, default_style, override=override)


def build_hero_headline(
    data: dict[str, Any],
    style: str,
    movers: list[dict[str, Any]],
    risk_score: int,
    *,
    is_friday_review: bool,
) -> str:
    """Rule-based top first-2s headline incorporating concrete daily numbers to avoid monotony."""
    risk = data["signals"]["risk"]
    trend = data["trend"]
    highlight = data.get("highlight") or {}
    fg = _finite(((data.get("macro") or {}).get("fear_greed") or {}).get("value"))

    if highlight.get("kind") == "risk_change":
        return f"{highlight['title']} · {risk_score}分"
    if style == "movers" and movers:
        top = movers[0]
        return f"{top['name']}异动 {top['delta']}"
    if style == "pulse":
        if is_friday_review:
            return f"本周风险复盘 · {risk_score}分"
        if fg is not None:
            mood = "极度恐惧" if fg <= 25 else ("恐惧" if fg <= 45 else ("极度贪婪" if fg >= 75 else ("贪婪" if fg >= 55 else "中性")))
            return f"情绪温度 {round(fg)} · {mood}"
        return f"情绪脉搏 · 风险{risk_score}分"
    # radar default with concrete metrics
    vix_val = _finite(((data.get("volatility") or {}).get("vix") or {}).get("value"))
    if risk["level"] == "高" and vix_val is not None:
        return f"风险{risk_score}分 · VIX {vix_val:.1f}"
    gap = _finite(trend.get("gap_pct"))
    if gap is not None:
        return f"风险{risk_score}分 · QQQ{gap:+.1f}%"
    return f"美股风控雷达 · {risk_score}分"


def _indicator(item: dict[str, Any]) -> dict[str, Any]:
    digits, unit = int(item["digits"]), str(item["unit"])
    raw_value = number(item["value"], digits)
    value, previous = number(item["value"], digits, unit), item.get("previous")
    if item["key"] == "aaii_sentiment" and raw_value != "--" and float(raw_value) > 0:
        value = "+" + value  # a spread, so the sign matters
    direction, compare = 0, "周更" if item["weekly"] else ""
    if item["value"] is not None and previous is not None:
        before = number(previous, digits, unit)
        if item["key"] == "aaii_sentiment":
            raw_prev = number(previous, digits)
            if raw_prev != "--" and float(raw_prev) > 0:
                before = "+" + before
        if before == value:
            compare = "持平"
        else:
            direction, compare = (1 if item["value"] > previous else -1), f"昨 {number(previous, digits)}"
    return {
        "name": item["name"], "state": item["state"], "value": value, "compare": compare, "direction": direction,
        "tone": {"偏买": "plus", "偏卖": "minus"}.get(item["signal"], ""),
    }


def _trend(trend: dict[str, Any]) -> dict[str, Any]:
    previous_below = trend.get("previous_below")
    below = bool(trend["below"])
    crossed = previous_below is not None and below != bool(previous_below)
    title = ("QQQ跌破200日线" if crossed else "QQQ还在200日线下") if below else ("QQQ重回200日线" if crossed else "QQQ守在200日线上")
    drawdown = float(trend["drawdown_pct"])
    peak = "正处在一年最高点" if drawdown > -0.05 else f"离一年高点 {drawdown:.1f}%"
    months = [int(d[5:7]) for d in trend["chart"]["dates"]]
    starts = [(f"{m}月", i) for i, m in enumerate(months) if i and months[i - 1] != m and m % 3 == 1]
    last = len(months) - 1
    return {
        "title": title, "gap": f"{trend['gap_pct']:+.1f}%",
        "detail": f"收盘 {trend['close']:.2f}，{peak}",
        "close": trend["chart"]["close"], "sma200": trend["chart"]["sma200"],
        "months": [(label, i) for label, i in starts if last * 0.05 < i < last * 0.92],
    }


def _bars(data: dict[str, Any]) -> dict[str, Any]:
    record = data.get("risk_record")
    if record:
        level = data["signals"]["risk"]["level"]
        return {
            "title": "风险灯准不准？",
            "subtitle": f"亮灯后{record['horizon']}个交易日内，QQQ跌超{abs(record['drop_pct']):.0f}%的概率（{record['since']}年起回算）",
            "row": 230,
            "items": [
                {"label": f"风险{x['level']}", "note": "现在" if x["level"] == level else "", "value": x["drop_probability"],
                 "text": f"{x['drop_probability']:.0f}%", "accent": x["level"] == level}
                for x in reversed(record["levels"])
            ],
        }
    etfs = data["valuation"]["etfs"]
    if not etfs:
        raise RuntimeError("No ETF valuation rows to draw")
    return {
        "title": f"谁最贵？{etfs[0]['name'].removeprefix('科技') if etfs[0]['etf'] == 'MAGS' else etfs[0]['name']}！",
        "subtitle": "按未来一年预期盈利算的市盈率（远期PE）",
        "row": 142,
        "items": [{"label": x["name"], "value": x["forward_pe"], "text": f"{x['forward_pe']:.1f}", "accent": i == 0} for i, x in enumerate(etfs)],
    }


def view_model(data: dict[str, Any], *, style_override: str | int | None = None) -> dict[str, Any]:
    risk, opportunity = data["signals"]["risk"], data["signals"]["opportunity"]
    # Coloured (scoring) tiles lead; the rest keep their fixed order.
    items = sorted(data["indicators"], key=lambda x: x["signal"] == "中立")
    active = sum(x["signal"] != "中立" for x in items)
    compare = compare_level(opportunity["level"], opportunity["previous_level"])

    style, style_index = resolve_style(data, override=style_override)
    snap_ctx = _snapshot_context(data)
    risk_score = int(snap_ctx["risk_score"])
    risk_delta = snap_ctx.get("risk_score_delta")
    score_delta_label = (
        f"较昨 {risk_delta:+d}" if isinstance(risk_delta, int) and risk_delta != 0
        else ("较昨持平" if isinstance(risk_delta, int) else "首日建档")
    )
    day = date.fromisoformat(str(data["market_date"]))
    recent_trend = list(snap_ctx.get("recent_risk_trend") or [])[-5:]
    is_friday_review = day.weekday() == 4 and len(recent_trend) >= 2
    movers = _top_movers(data, snap_ctx)

    fg_raw = _finite(((data.get("macro") or {}).get("fear_greed") or {}).get("value"))
    fg_score = round(fg_raw) if fg_raw is not None else max(5, min(95, 100 - risk_score))
    fg_label = (
        "极度恐惧" if fg_score <= 25 else ("偏恐惧" if fg_score <= 45 else ("极度贪婪" if fg_score >= 75 else ("偏贪婪" if fg_score >= 55 else "中性平衡")))
    )
    fg_delta = _finite(snap_ctx.get("fear_greed_delta"))
    fg_source_note = "CNN 恐惧贪婪温度" if fg_raw is not None else "综合情绪推算温度"
    fg_delta_label = f"单日 {fg_delta:+.1f}" if fg_delta is not None else fg_source_note

    hero_headline = build_hero_headline(
        data, style, movers, risk_score, is_friday_review=is_friday_review
    )
    meta = STYLE_META[style]
    return {
        "durations": SCENE_SECONDS,
        "style": style,
        "style_index": style_index,
        "style_badge": meta["badge"],
        "style_en": meta["en"],
        "date_label": date_label(str(data["market_date"])),
        "hero_headline": hero_headline,
        "risk": {
            **risk,
            "score": risk_score,
            "score_delta_label": score_delta_label,
            "compare": compare_level(risk["level"], risk["previous_level"]),
        },
        "opportunity": {
            "level": opportunity["level"],
            "score": opportunity.get("score", 0),
            "plus_count": opportunity.get("plus_count", 0),
            "minus_count": opportunity.get("minus_count", 0),
            "compare": f"机会：{compare}" if compare else "",
        },
        "highlight": data["highlight"],
        "top_movers": movers,
        "sentiment": {
            "score": fg_score,
            "label": fg_label,
            "delta_label": fg_delta_label,
            "is_friday_review": is_friday_review,
            "has_history": bool(snap_ctx.get("has_history")),
            "trend": recent_trend,
        },
        "indicators": [_indicator(x) for x in items],
        "indicators_title": f"8个指标，{active}个极端" if active else "8个指标都没到极端",
        "trend": _trend(data["trend"]),
        "bars": _bars(data),
    }


def chrome_path() -> str | None:
    """Prefer an installed Chrome (GitHub runners ship one); None means Playwright's own browser."""
    configured = os.environ.get("CHROME_PATH", "").strip()
    return configured or shutil.which("google-chrome") or shutil.which("chromium")


async def _open(browser, model: dict[str, Any]) -> Page:
    page = await browser.new_page(viewport={"width": W, "height": H})
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    await page.add_init_script(f"window.DATA = {json.dumps(model, ensure_ascii=False)};")
    await page.goto(TEMPLATE.as_uri())
    fonts = await page.evaluate("document.fonts.load('40px Smiley', '美股').then(f => f.length)")
    if errors or not fonts:
        raise RuntimeError(f"Short template failed to load: {errors or 'display font missing'}")
    problems = await page.evaluate("layout()")
    if problems:
        raise RuntimeError("Short layout check failed: " + "; ".join(problems))
    return page


async def _render(data: dict[str, Any], output_dir: Path, frames_dir: Path | None) -> list[Path]:
    model = view_model(data)
    cards = [output_dir / name for name in CARD_NAMES]
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=chrome_path())
        try:
            page = await _open(browser, model)
            end = 0.0
            for card, seconds in zip(cards, SCENE_SECONDS):
                end += seconds
                await page.evaluate("t => seek(t)", end - 0.05)
                await page.screenshot(path=card)
            if frames_dir is not None:
                pages = [page, *[await _open(browser, model) for _ in range(RENDER_PAGES - 1)]]
                total = round(sum(SCENE_SECONDS) * FPS)

                async def draw(worker: Page, first: int) -> None:
                    for index in range(first, total, RENDER_PAGES):
                        await worker.evaluate("t => seek(t)", index / FPS)
                        await worker.screenshot(path=frames_dir / f"{index:04d}.jpg", type="jpeg", quality=95)

                await asyncio.gather(*(draw(worker, i) for i, worker in enumerate(pages)))
        finally:
            await browser.close()
    return cards


def render(data: dict[str, Any], output_dir: Path, frames_dir: Path | None = None) -> list[Path]:
    """Write one PNG per scene and, when asked, every video frame as frames_dir/%04d.jpg."""
    output_dir.mkdir(parents=True, exist_ok=True)
    if frames_dir is not None:
        frames_dir.mkdir(parents=True, exist_ok=True)
    return asyncio.run(_render(data, output_dir, frames_dir))
