from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import generate_media
from shared import audio_pool, history_store, video_utils

FPS = generate_media.FPS
DURATION_SECONDS = 16
MUSIC_FILE = video_utils.DEFAULT_MUSIC_FILE
EXPECTED_CARD_NAMES = list(generate_media.CARD_NAMES)
MAX_YOUTUBE_TITLE_LENGTH = 100

run = video_utils.run
probe_json = video_utils.probe_json
probe_duration = video_utils.probe_duration
assert_faststart = video_utils.assert_faststart
validate_final_video = video_utils.validate_final_video


def ensure_music(
    music_file: Path | None = None,
    *,
    last_track: str | Path | None = None,
) -> Path:
    if music_file is not None:
        return video_utils.ensure_music(music_file)
    return video_utils.ensure_music(
        audio_pool.pick_track(fallback=MUSIC_FILE, last_track=last_track)
    )


def validate_cards(cards: list[Path]) -> None:
    if len(cards) != 4:
        raise RuntimeError(f"Expected exactly four cards, got {len(cards)}")
    if [card.name for card in cards] != EXPECTED_CARD_NAMES:
        raise RuntimeError(f"Unexpected card order/names: {[card.name for card in cards]}")
    for card in cards:
        if not card.exists() or card.stat().st_size == 0:
            raise FileNotFoundError(f"Missing rendered card: {card}")
        with Image.open(card) as image:
            if image.size != (1080, 1920):
                raise RuntimeError(f"Unexpected image size for {card}: {image.size}")
            if image.mode != "RGB":
                raise RuntimeError(f"Expected RGB image for {card}, got {image.mode}")


def build_title_description(data: dict[str, Any]) -> tuple[str, str, str]:
    risk, opportunity = data["signals"]["risk"], data["signals"]["opportunity"]
    highlight, trend = data["highlight"], data["trend"]
    market_date = str(data["market_date"])
    day = generate_media.date_label(market_date).split()[0]

    # A level change is already in the headline; repeating the level would read twice.
    hook = f"{highlight['title']}，{highlight['detail']}"
    suffix = f"｜美股风险{risk['level']}、机会{opportunity['level']}｜{day} #Shorts"
    max_hook_len = MAX_YOUTUBE_TITLE_LENGTH - len(suffix)
    if max_hook_len < 1:
        title = suffix[:MAX_YOUTUBE_TITLE_LENGTH]
    elif len(hook) > max_hook_len:
        truncated = hook[: max_hook_len - 1].rstrip("，、｜ ") + "…" if max_hook_len > 1 else hook[:max_hook_len]
        title = f"{truncated}{suffix}"
    else:
        title = f"{hook}{suffix}"
    if len(title) > MAX_YOUTUBE_TITLE_LENGTH:
        raise ValueError(f"YouTube title exceeds {MAX_YOUTUBE_TITLE_LENGTH} chars ({len(title)}): {title}")

    side = "低于" if trend["below"] else "高于"
    description = (
        f"美股风险温度 | {market_date}\n"
        f"风险：{risk['level']}（QQQ{side}200日均线{abs(trend['gap_pct']):.1f}%，"
        f"恐慌指数{'处于' if risk['vix_stressed'] else '未到'}3年高位）\n"
        f"机会：{opportunity['level']}（{opportunity['plus_count']}项加分 / {opportunity['minus_count']}项减分）\n"
        f"看点：{hook}\n\n"
        "风险看短期会不会大跌，机会看恐慌和估值是否已经给出好价格，两者可以同时偏高。\n"
        "仅供参考，不构成投资建议。\n\n"
        "#美股 #NASDAQ #QQQ #VIX #MarketRisk\n"
    )
    content = f"TITLE\n{title}\n\nDESCRIPTION\n{description}"
    return title, description, content


def build_video_with_music(
    frames_dir: Path,
    output: Path,
    title: str,
    *,
    music_file: Path | None = None,
    last_track: str | Path | None = None,
) -> dict[str, Any]:
    """Encode the rendered frames and music in one ffmpeg pass."""
    return video_utils.encode_frames_with_music(
        frames_dir,
        output,
        title,
        fps=FPS,
        duration_seconds=DURATION_SECONDS,
        music_file=ensure_music(music_file, last_track=last_track),
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="output/latest_data.json")
    parser.add_argument("--output-dir", default="output/media")
    parser.add_argument("--music", default=None, help="Optional explicit BGM audio file override.")
    args = parser.parse_args()

    input_path = Path(args.input)
    data: dict[str, Any] = json.loads(input_path.read_text(encoding="utf-8"))
    market_date = str(data["market_date"])
    live_render = data.get("source_mode") != "demo"
    privacy = history_store.music_privacy()
    last_track = history_store.last_published_music_track("market-risk", market_date, privacy=privacy) if live_render else None
    selected_music = ensure_music(Path(args.music) if args.music else None, last_track=last_track)
    title = f"Market Risk Monitor {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob("Market Risk Monitor *.mp4"):
        old_video.unlink()
    video = output_dir / f"{title}.mp4"
    with tempfile.TemporaryDirectory(prefix="market-risk-frames-") as frames:
        cards = generate_media.render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(
            Path(frames),
            video,
            title,
            music_file=selected_music,
        )

    yt_title, _yt_description, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")
    if live_render:
        history_store.stage_rendered_music(
            input_path.parent / "pending_snapshot.json", channel="market-risk", market_date=market_date,
            music_track=media_info["music_track"], privacy=privacy,
        )

    print(
        json.dumps(
            {
                "title": title,
                "youtube_title": yt_title,
                "cards": [str(path) for path in cards],
                "metadata": str(metadata_path),
                "video": str(video),
                "media_info": media_info,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
