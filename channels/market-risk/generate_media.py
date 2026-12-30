"""Render the daily Short: view model -> templates/short.html -> still cards and video frames.

Signal logic lives in daily_risk.py; this module only words and draws it.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
from datetime import date
from pathlib import Path
from typing import Any

from playwright.async_api import Page, async_playwright

W, H = 1080, 1920
FPS = 30
SCENE_SECONDS = (3.5, 4.5, 4.0, 4.0)
CARD_NAMES = ("01_signals.png", "02_indicators.png", "03_trend.png", "04_valuation.png")
RENDER_PAGES = 4
TEMPLATE = Path(__file__).resolve().parent / "templates/short.html"
WEEKDAYS = "一二三四五六日"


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


def view_model(data: dict[str, Any]) -> dict[str, Any]:
    risk, opportunity = data["signals"]["risk"], data["signals"]["opportunity"]
    # Coloured (scoring) tiles lead; the rest keep their fixed order.
    items = sorted(data["indicators"], key=lambda x: x["signal"] == "中立")
    active = sum(x["signal"] != "中立" for x in items)
    compare = compare_level(opportunity["level"], opportunity["previous_level"])
    return {
        "durations": SCENE_SECONDS,
        "date_label": date_label(str(data["market_date"])),
        "risk": {**risk, "compare": compare_level(risk["level"], risk["previous_level"])},
        "opportunity": {"level": opportunity["level"], "compare": f"机会：{compare}" if compare else ""},
        "highlight": data["highlight"],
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
