"""Render the 16-second 9:16 YouTube Short for health-planet ("健康星球").

Consumes standardized JSON produced by ``fetch_data.py`` across all 4 weekly
authoritative slots:
- Monday (``who_global_rank`` — WHO GHO Global Health Top 5)
- Wednesday (``usda_nutrition_rank`` — USDA FDC Per-100g Nutrition Top 5)
- Friday (``epmc_research_digest`` — Europe PMC Top-Journal Study Digest)
- Sunday (``odphp_prevention_checklist`` — HHS/NIH ODPHP 3-Step Checklist)

Enforces fail-closed medical compliance checks (mandatory ``source_name`` and
``source_ref``, banned medical terms filter, fixed disclaimer), renders 3 crisp
light-theme clinical-editorial still cards and 480 JPEG frames (30 fps x 16 s)
via Playwright + ``templates/short.html``, verifies YouTube Shorts safe-area and
zero-overlap invariants, encodes a BT.709 faststart MP4 via ``shared/video_utils.py``
(preferring ``shared/assets/audio/health_planet_16s.mp3`` and falling back to
``a_night_alone_16s.mp3``), and writes compliant Chinese metadata
(``title_description.txt``).
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any

from PIL import Image
from playwright.async_api import Page, async_playwright

CHANNEL_DIR = Path(__file__).resolve().parent
REPO_ROOT = CHANNEL_DIR.parents[1]
for _p in (str(REPO_ROOT), str(CHANNEL_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fetch_data
from shared import audio_pool, history_store, video_utils

TEMPLATE = CHANNEL_DIR / "templates" / "short.html"

W, H = 1080, 1920
FPS = 30
SCENE_SECONDS = (4.5, 7.0, 4.5)
DURATION_SECONDS = 16
CARD_NAMES = (
    "01_health_cover.png",
    "02_health_evidence.png",
    "03_health_takeaway_cta.png",
)
RENDER_PAGES = 4
MAX_YOUTUBE_TITLE_LENGTH = 100
WEEKDAYS = "一二三四五六日"

STYLES: tuple[str, ...] = ("forest", "ocean", "oat", "apricot", "cobalt")
STYLE_LABELS: dict[str, str] = {
    "forest": "森林绿",
    "ocean": "海洋青",
    "oat": "燕麦暖白",
    "apricot": "晨光杏橘",
    "cobalt": "瑞式临床蓝",
}

PREFERRED_MUSIC_FILE = video_utils.SHARED_ASSETS_DIR / "audio" / "health_planet_16s.mp3"
FALLBACK_MUSIC_FILE = video_utils.DEFAULT_MUSIC_FILE
VIDEO_TITLE_PREFIX = "Health Planet"
MEDICAL_DISCLAIMER = fetch_data.MEDICAL_DISCLAIMER

run = video_utils.run
probe_json = video_utils.probe_json
probe_duration = video_utils.probe_duration
assert_faststart = video_utils.assert_faststart
validate_final_video = video_utils.validate_final_video


def resolve_style(market_date: str, *, override: str | None = None) -> tuple[str, int]:
    """Rotate 3 fresh natural palettes by day_of_year % 3 with STYLE_OVERRIDE support."""
    day_of_year = date.fromisoformat(market_date).timetuple().tm_yday
    default_idx = (day_of_year - 1) % len(STYLES)
    return video_utils.resolve_style(STYLES, default_idx, override=override)


def date_label(market_date: str) -> str:
    day = date.fromisoformat(market_date)
    return f"{day.month}月{day.day}日 周{WEEKDAYS[day.weekday()]}"


def short_date_label(market_date: str) -> str:
    day = date.fromisoformat(market_date)
    return f"{day.month}月{day.day}日"


def resolve_music_file(
    preferred: Path | None = None,
    fallback: Path = FALLBACK_MUSIC_FILE,
    *,
    last_track: str | Path | None = None,
) -> Path:
    """Pick BGM from shared audio_pool by default; preserve explicit preferred/fallback overrides."""
    if preferred is not None:
        if preferred.exists():
            return video_utils.ensure_music(preferred)
        print(
            f"WARNING: Preferred audio {preferred} not found; falling back to {fallback}.",
            file=sys.stderr,
            flush=True,
        )
        return video_utils.ensure_music(fallback)
    return video_utils.ensure_music(
        audio_pool.pick_track(fallback=fallback, last_track=last_track)
    )


def validate_input_data(data: dict[str, Any]) -> None:
    """Fail-closed validation of schema, date, source attribution, disclaimer, and banned terms."""
    if not isinstance(data, dict):
        raise ValueError("Input JSON root must be an object")
    market_date = str(data.get("market_date") or "").strip()
    if not market_date:
        raise ValueError("Input JSON is missing market_date")
    date.fromisoformat(market_date)

    gate = data.get("quality_gate")
    if isinstance(gate, dict) and gate.get("status") not in (None, "pass"):
        raise fetch_data.ComplianceError(
            f"Input JSON quality gate did not pass: {gate.get('status')!r}"
        )

    # Re-run full fail-closed medical compliance gate directly on input payload
    fetch_data.validate_medical_compliance(data)


def view_model(data: dict[str, Any]) -> dict[str, Any]:
    """Build pure presentation view model injected into ``templates/short.html``."""
    validate_input_data(data)
    kind = str(data["kind"])
    style_key, style_index = resolve_style(str(data["market_date"]))
    model: dict[str, Any] = {
        "style": style_key,
        "style_index": style_index,
        "style_label": STYLE_LABELS[style_key],
        "durations": list(SCENE_SECONDS),
        "channel_name": str(data.get("channel_name") or fetch_data.CHANNEL_NAME),
        "slot": str(data["slot"]),
        "kind": kind,
        "column_badge": str(data["column_badge"]),
        "category_zh": str(data.get("category_zh") or "循证科普"),
        "date_label": date_label(str(data["market_date"])),
        "title_zh": str(data["title_zh"]).strip(),
        "subtitle_zh": str(data.get("subtitle_zh") or "").strip(),
        "metric_label_zh": str(data.get("metric_label_zh") or "").strip(),
        "is_caution_metric": bool(data.get("is_caution_metric", False)),
        "hero_stat_label": str(data.get("hero_stat_label") or "").strip(),
        "hero_stat_value": str(data.get("hero_stat_value") or "").strip(),
        "hero_stat_sub": str(data.get("hero_stat_sub") or "").strip(),
        "benchmark_label_zh": str(data.get("benchmark_label_zh") or "循证参考").strip(),
        "benchmark_value_label": str(data.get("benchmark_value_label") or "").strip(),
        "benchmark_sub_zh": str(data.get("benchmark_sub_zh") or "").strip(),
        "takeaway_zh": str(data.get("takeaway_zh") or "").strip(),
        "cta_question_zh": str(
            data.get("cta_question_zh") or "这份循证健康数据，哪一条最让你意外？"
        ).strip(),
        "source_name": str(data["source_name"]).strip(),
        "source_ref": str(data["source_ref"]).strip(),
        "disclaimer": MEDICAL_DISCLAIMER,
    }

    if kind in {"who_global_rank", "usda_nutrition_rank"}:
        model["ranking_items"] = list(data["ranking_items"])[:5]
    elif kind == "epmc_research_digest":
        model["study"] = dict(data["study"])
    elif kind == "odphp_prevention_checklist":
        model["checklist"] = dict(data["checklist"])

    return model


def validate_cards(cards: list[Path]) -> None:
    if len(cards) != len(CARD_NAMES):
        raise RuntimeError(f"Expected {len(CARD_NAMES)} cards, got {len(cards)}")
    if [card.name for card in cards] != list(CARD_NAMES):
        raise RuntimeError(f"Unexpected card order/names: {[card.name for card in cards]}")
    for card in cards:
        if not card.exists() or card.stat().st_size == 0:
            raise FileNotFoundError(f"Missing rendered card: {card}")
        with Image.open(card) as image:
            if image.size != (W, H):
                raise RuntimeError(f"Unexpected image size for {card}: {image.size}")
            if image.mode != "RGB":
                raise RuntimeError(f"Expected RGB image for {card}, got {image.mode}")


def _fit_youtube_title(prefix: str, core: str, suffix: str, fallback: str) -> str:
    max_core = MAX_YOUTUBE_TITLE_LENGTH - len(prefix) - len(suffix)
    if max_core < 4:
        title = fallback[:MAX_YOUTUBE_TITLE_LENGTH]
    elif len(core) > max_core:
        trimmed = core[: max_core - 1].rstrip(" ·，、｜：:;-—/") + "…"
        title = f"{prefix}{trimmed}{suffix}"
    else:
        title = f"{prefix}{core}{suffix}"

    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(
            f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}"
        )
    return title


def build_title_description(data: dict[str, Any]) -> tuple[str, str, str]:
    """Build compliant Chinese YouTube Shorts title (<= 100 chars) and description."""
    validate_input_data(data)
    market_date = str(data["market_date"])
    day_short = short_date_label(market_date)
    day_full = date_label(market_date)
    kind = str(data["kind"])
    source_name = str(data["source_name"]).strip()
    source_ref = str(data["source_ref"]).strip()
    source_url = str(data.get("source_url") or "").strip()

    prefix = "健康星球｜"
    suffix = f"（{day_short}）#Shorts"
    title = _fit_youtube_title(
        prefix,
        str(data["title_zh"]).strip(),
        suffix,
        fallback=f"健康星球｜{data['column_name_zh']}（{day_short}）#Shorts",
    )

    lines: list[str] = [
        f"健康星球 · {data['column_badge']} | {day_full}",
        f"主题：{data['title_zh']}",
        f"看点：{data.get('subtitle_zh', '')}",
        "",
    ]

    if kind in {"who_global_rank", "usda_nutrition_rank"}:
        lines.append("完整 Top 5 官方数据榜单：")
        for item in data["ranking_items"][:5]:
            sub = f"（{item['sub_label']}）" if item.get("sub_label") else ""
            lines.append(f"#{item['rank']} {item['label_zh']}：{item['value_label']} {sub}".rstrip())
        lines.append("")
        if data.get("benchmark_sub_zh"):
            lines.append(f"{data.get('benchmark_label_zh', '数据参考')}：{data.get('benchmark_value_label', '')} — {data['benchmark_sub_zh']}")
        lines.append(f"循证解读：{data['takeaway_zh']}")
        hashtags = (
            "#Shorts #健康星球 #WHO世界卫生组织 #全球健康数据 #循证科普 #健康榜单"
            if kind == "who_global_rank"
            else "#Shorts #健康星球 #食物营养 #USDA营养成分 #科学饮食 #循证科普"
        )
    elif kind == "epmc_research_digest":
        st = data["study"]
        paper_zh_line = (
            [f"中文提炼：{st['paper_title_zh']}"]
            if st.get("paper_title_zh") and st.get("paper_title_zh") != st.get("paper_title")
            else []
        )
        lines.extend(
            [
                f"期刊与编号：{st['journal']} ({st['pub_year']}) · PMID:{st['pmid']}",
                *paper_zh_line,
                f"原题引用：{st['paper_title']}",
                f"核心摘要：{st['summary_zh']}",
                "",
                "关键拆解：",
            ]
        )
        for idx, pt in enumerate(st["key_points"][:3], start=1):
            lines.append(f"{idx}. [{pt['tag']}] {pt['text']}")
        hashtags = "#Shorts #健康星球 #顶刊研究 #循证医学 #健康科普 #EuropePMC #PubMed"
    else:
        cl = data["checklist"]
        lines.extend(
            [
                f"中文主题：{cl.get('title_zh') or data['title_zh']}（{cl['title_en']} · Topic #{cl['topic_id']}）",
                "",
                "3 条循证行动要点：",
            ]
        )
        for act in cl["actions"][:3]:
            lines.append(f"{act['step']}. {act['headline']}：{act['detail']}")
        lines.append("")
        lines.append(f"预防提示：{data['takeaway_zh']}")
        hashtags = "#Shorts #健康星球 #体检清单 #循证预防 #MyHealthfinder #健康科普"

    lines.extend(
        [
            "",
            f"权威来源：{source_name}｜{source_ref}",
        ]
    )
    if source_url:
        lines.append(f"来源链接：{source_url}")
    lines.extend(
        [
            f"免责声明：{MEDICAL_DISCLAIMER}",
            "",
            "每周一（WHO 全球健康榜）/ 周三（USDA 食物营养 Top 5）/ 周五（顶刊新研究）/ 周日（循证体检清单），只讲有据可查的健康数据。",
            hashtags,
        ]
    )

    description = "\n".join(lines) + "\n"
    banned_hits = fetch_data.find_banned_medical_terms({"title": title, "description": description})
    if banned_hits:
        raise fetch_data.ComplianceError(
            f"Fail-closed: generated YouTube metadata triggered medical banned terms: {banned_hits}"
        )
    if MEDICAL_DISCLAIMER not in description:
        raise fetch_data.ComplianceError("Fail-closed: YouTube description missing mandatory medical disclaimer")

    content = f"TITLE\n{title}\n\nDESCRIPTION\n{description}"
    return title, description, content


def chrome_path() -> str | None:
    """Prefer installed Chrome (GitHub runners ship one); None falls back to Playwright Chromium."""
    configured = os.environ.get("CHROME_PATH", "").strip()
    return configured or shutil.which("google-chrome") or shutil.which("chromium")


async def _open(browser, model: dict[str, Any]) -> Page:
    page = await browser.new_page(viewport={"width": W, "height": H})
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    await page.add_init_script(f"window.DATA = {json.dumps(model, ensure_ascii=False)};")
    await page.goto(TEMPLATE.as_uri(), wait_until="load")
    fonts = await page.evaluate("document.fonts.load('40px Smiley', '健康星球').then(f => f.length)")
    if errors or not fonts:
        raise RuntimeError(f"Short template failed to load: {errors or 'display font missing'}")
    problems = await page.evaluate("layout()")
    if problems:
        raise RuntimeError("Short layout check failed: " + "; ".join(problems))
    return page


async def _render_async(
    data: dict[str, Any],
    output_dir: Path,
    frames_dir: Path | None,
) -> list[Path]:
    model = view_model(data)
    durations = list(model["durations"])
    cards = [output_dir / name for name in CARD_NAMES]
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=chrome_path())
        try:
            page = await _open(browser, model)
            end = 0.0
            for card, seconds in zip(cards, durations):
                end += seconds
                await page.evaluate("t => seek(t)", end - 0.05)
                await page.screenshot(path=card)
            if frames_dir is not None:
                pages = [page, *[await _open(browser, model) for _ in range(RENDER_PAGES - 1)]]
                total = round(sum(durations) * FPS)

                async def draw(worker: Page, first: int) -> None:
                    for index in range(first, total, RENDER_PAGES):
                        await worker.evaluate("t => seek(t)", index / FPS)
                        await worker.screenshot(
                            path=frames_dir / f"{index:04d}.jpg",
                            type="jpeg",
                            quality=95,
                        )

                await asyncio.gather(*(draw(worker, i) for i, worker in enumerate(pages)))
        finally:
            await browser.close()
    return cards


def render(data: dict[str, Any], output_dir: Path, frames_dir: Path | None = None) -> list[Path]:
    """Render 3 scene PNG cards and, when frames_dir is given, 480 video JPEG frames."""
    output_dir.mkdir(parents=True, exist_ok=True)
    if frames_dir is not None:
        frames_dir.mkdir(parents=True, exist_ok=True)
    return asyncio.run(_render_async(data, output_dir, frames_dir))


def build_video_with_music(
    frames_dir: Path,
    output: Path,
    title: str,
    *,
    music_file: Path | None = None,
) -> dict[str, Any]:
    """Encode rendered frames + BGM via shared.video_utils (BT.709, faststart, full validation)."""
    resolved_music = music_file if music_file is not None else resolve_music_file()
    return video_utils.encode_frames_with_music(
        frames_dir,
        output,
        title,
        fps=FPS,
        duration_seconds=DURATION_SECONDS,
        music_file=resolved_music,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render 16s 9:16 Short for health-planet (健康星球)."
    )
    parser.add_argument(
        "--input",
        default=str(CHANNEL_DIR / "output" / "latest_data.json"),
        help="Path to latest_data.json produced by fetch_data.py.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(CHANNEL_DIR / "output" / "media"),
        help="Directory to write still cards, title_description.txt, and final MP4.",
    )
    parser.add_argument("--music", type=Path, help="Override the shared music pool for this render.")
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    data: dict[str, Any] = json.loads(input_path.read_text(encoding="utf-8"))
    validate_input_data(data)

    market_date = str(data["market_date"])
    live_render = data.get("source_mode") != "demo"
    privacy = history_store.music_privacy()
    last_track = history_store.last_published_music_track("health-planet", market_date, privacy=privacy) if live_render else None
    selected_music = resolve_music_file(Path(args.music) if args.music else None, last_track=last_track)
    title = f"{VIDEO_TITLE_PREFIX} {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob(f"{VIDEO_TITLE_PREFIX} *.mp4"):
        old_video.unlink()
    video_path = output_dir / f"{title}.mp4"

    with tempfile.TemporaryDirectory(prefix="health-planet-frames-") as frames:
        cards = render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(Path(frames), video_path, title, music_file=selected_music)

    yt_title, _yt_desc, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")
    if live_render:
        history_store.stage_rendered_music(
            input_path.parent / "pending_snapshot.json", channel="health-planet", market_date=market_date,
            music_track=media_info["music_track"], privacy=privacy,
        )

    print(
        json.dumps(
            {
                "title": title,
                "slot": data["slot"],
                "kind": data["kind"],
                "source_ref": data["source_ref"],
                "youtube_title": yt_title,
                "cards": [str(p) for p in cards],
                "metadata": str(metadata_path),
                "video": str(video_path),
                "media_info": media_info,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
