from __future__ import annotations

import argparse
import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image

import generate_media

FPS = generate_media.FPS
DURATION_SECONDS = 16
REPO_ROOT = Path(__file__).resolve().parent
MUSIC_FILE = REPO_ROOT / "assets/audio/a_night_alone_16s.mp3"
EXPECTED_CARD_NAMES = list(generate_media.CARD_NAMES)


def run(command: list[str], *, quiet: bool = True) -> None:
    try:
        subprocess.run(
            command,
            check=True,
            stdout=subprocess.PIPE if quiet else None,
            stderr=subprocess.PIPE if quiet else None,
            text=quiet,
        )
    except subprocess.CalledProcessError as exc:
        if quiet:
            stderr = (exc.stderr or "").strip()
            stdout = (exc.stdout or "").strip()
            if stdout:
                print("Command stdout (tail):", file=sys.stderr)
                print("\n".join(stdout.splitlines()[-40:]), file=sys.stderr)
            if stderr:
                print("Command stderr (tail):", file=sys.stderr)
                print("\n".join(stderr.splitlines()[-80:]), file=sys.stderr)
        raise


def probe_json(path: Path) -> dict[str, Any]:
    return json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(path),
            ],
            text=True,
        )
    )


def probe_duration(path: Path) -> float:
    data = probe_json(path)
    return float(data["format"]["duration"])


def ensure_music() -> Path:
    if not MUSIC_FILE.exists():
        raise FileNotFoundError(
            f"Fixed Short music is missing: {MUSIC_FILE}. "
            "The approved 16-second music file must remain at this exact path."
        )
    duration = probe_duration(MUSIC_FILE)
    if not 15.8 <= duration <= 16.2:
        raise RuntimeError(f"Fixed music must be about 16 seconds; got {duration:.3f}s")
    return MUSIC_FILE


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


def assert_faststart(path: Path) -> None:
    """Verify top-level MP4 atoms place moov strictly before mdat."""
    file_size = path.stat().st_size
    moov_offset: int | None = None
    mdat_offset: int | None = None
    offset = 0
    with path.open("rb") as handle:
        while offset + 8 <= file_size:
            handle.seek(offset)
            header = handle.read(8)
            if len(header) < 8:
                break
            box_size, box_type = struct.unpack(">I4s", header)
            if box_type == b"moov" and moov_offset is None:
                moov_offset = offset
            elif box_type == b"mdat" and mdat_offset is None:
                mdat_offset = offset
            if moov_offset is not None and mdat_offset is not None:
                break
            if box_size == 0:
                break
            if box_size == 1:
                ext = handle.read(8)
                if len(ext) < 8:
                    break
                box_size = struct.unpack(">Q", ext)[0]
                if box_size < 16:
                    break
            elif box_size < 8:
                break
            offset += box_size

    if moov_offset is None or mdat_offset is None or moov_offset > mdat_offset:
        raise RuntimeError(
            f"MP4 is not faststart-compatible: moov={moov_offset}, mdat={mdat_offset}"
        )


def build_title_description(data: dict[str, Any]) -> tuple[str, str, str]:
    risk, opportunity = data["signals"]["risk"], data["signals"]["opportunity"]
    highlight, trend = data["highlight"], data["trend"]
    market_date = str(data["market_date"])
    day = generate_media.date_label(market_date).split()[0]

    # A level change is already in the headline; repeating the level would read twice.
    hook = f"{highlight['title']}，{highlight['detail']}"
    title = f"{hook}｜美股风险{risk['level']}、机会{opportunity['level']}｜{day} #Shorts"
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


def validate_final_video(path: Path) -> dict[str, Any]:
    data = probe_json(path)
    streams = data.get("streams", [])
    video_streams = [stream for stream in streams if stream.get("codec_type") == "video"]
    audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(video_streams) != 1:
        raise RuntimeError(f"Expected one video stream, got {len(video_streams)}")
    if len(audio_streams) != 1:
        raise RuntimeError(f"Expected one audio stream, got {len(audio_streams)}")

    video = video_streams[0]
    audio = audio_streams[0]
    duration = float(data["format"]["duration"])
    profile = str(video.get("profile", "")).strip().lower()
    sar = str(video.get("sample_aspect_ratio", "")).strip()
    dar = str(video.get("display_aspect_ratio", "")).strip()
    checks = {
        "duration": 15.8 <= duration <= 16.2,
        "width": int(video.get("width", 0)) == 1080,
        "height": int(video.get("height", 0)) == 1920,
        "sample_aspect_ratio": sar == "1:1",
        "display_aspect_ratio": dar == "9:16",
        "video_codec": str(video.get("codec_name", "")).lower() == "h264",
        "profile": profile in {"baseline", "constrained baseline"},
        "pixel_format": str(video.get("pix_fmt", "")).lower() == "yuv420p",
        "audio_codec": str(audio.get("codec_name", "")).lower() == "aac",
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise RuntimeError(f"Final MP4 validation failed: {failed}; probe={data}")
    assert_faststart(path)
    return {
        "duration_seconds": round(duration, 3),
        "width": int(video["width"]),
        "height": int(video["height"]),
        "sample_aspect_ratio": sar,
        "display_aspect_ratio": dar,
        "video_codec": video["codec_name"],
        "profile": video.get("profile"),
        "pixel_format": video.get("pix_fmt"),
        "audio_codec": audio["codec_name"],
        "faststart": True,
    }


def build_video_with_music(frames_dir: Path, output: Path, title: str) -> dict[str, Any]:
    """Encode the rendered frames and music in one ffmpeg pass."""
    expected = FPS * DURATION_SECONDS
    found = len(list(frames_dir.glob("*.jpg")))
    if found != expected:
        raise RuntimeError(f"Expected {expected} video frames, got {found}")
    music = ensure_music()

    command = ["ffmpeg", "-y", "-framerate", str(FPS), "-i", str(frames_dir / "%04d.jpg"), "-i", str(music)]
    command.extend(
        [
            "-vf",
            "scale=in_color_matrix=bt601:in_range=pc:out_color_matrix=bt709:out_range=tv,"
            "format=yuv420p,setsar=1,setdar=9/16",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-color_range",
            "tv",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-profile:v",
            "baseline",
            "-level:v",
            "4.2",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-t",
            str(DURATION_SECONDS),
            "-shortest",
            "-metadata",
            f"title={title}",
            "-aspect",
            "9:16",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    run(command)
    return validate_final_video(output)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="output/latest_data.json")
    parser.add_argument("--output-dir", default="output/media")
    args = parser.parse_args()

    input_path = Path(args.input)
    data: dict[str, Any] = json.loads(input_path.read_text(encoding="utf-8"))
    market_date = str(data["market_date"])
    title = f"Market Risk Monitor {market_date}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for old_video in output_dir.glob("Market Risk Monitor *.mp4"):
        old_video.unlink()
    video = output_dir / f"{title}.mp4"
    with tempfile.TemporaryDirectory(prefix="market-risk-frames-") as frames:
        cards = generate_media.render(data, output_dir, Path(frames))
        validate_cards(cards)
        media_info = build_video_with_music(Path(frames), video, title)

    yt_title, _yt_description, metadata_text = build_title_description(data)
    metadata_path = output_dir / "title_description.txt"
    metadata_path.write_text(metadata_text, encoding="utf-8")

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
