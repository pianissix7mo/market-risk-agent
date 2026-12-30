"""Shared FFmpeg encoding, BT.709 color conversion, faststart, and MP4 validation helpers."""
from __future__ import annotations

import json
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SHARED_ASSETS_DIR = REPO_ROOT / "shared" / "assets"
DEFAULT_MUSIC_FILE = SHARED_ASSETS_DIR / "audio" / "a_night_alone_16s.mp3"
DEFAULT_FONT_FILE = SHARED_ASSETS_DIR / "fonts" / "SmileySans-Oblique.woff2"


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


def ensure_music(
    music_file: Path = DEFAULT_MUSIC_FILE,
    *,
    min_duration: float = 15.8,
    max_duration: float = 16.2,
) -> Path:
    if not music_file.exists():
        raise FileNotFoundError(
            f"Fixed Short music is missing: {music_file}. "
            "The approved 16-second music file must remain at this exact path."
        )
    duration = probe_duration(music_file)
    if not min_duration <= duration <= max_duration:
        raise RuntimeError(
            f"Fixed music must be between {min_duration:.1f}s and {max_duration:.1f}s; got {duration:.3f}s"
        )
    return music_file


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


def validate_final_video(
    path: Path,
    *,
    min_duration: float = 15.8,
    max_duration: float = 16.2,
    width: int = 1080,
    height: int = 1920,
    require_baseline: bool = True,
) -> dict[str, Any]:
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
        "duration": min_duration <= duration <= max_duration,
        "width": int(video.get("width", 0)) == width,
        "height": int(video.get("height", 0)) == height,
        "sample_aspect_ratio": sar == "1:1",
        "display_aspect_ratio": dar == "9:16",
        "video_codec": str(video.get("codec_name", "")).lower() == "h264",
        "pixel_format": str(video.get("pix_fmt", "")).lower() == "yuv420p",
        "audio_codec": str(audio.get("codec_name", "")).lower() == "aac",
    }
    if require_baseline:
        checks["profile"] = profile in {"baseline", "constrained baseline"}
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


def encode_frames_with_music(
    frames_dir: Path,
    output: Path,
    title: str,
    *,
    fps: int = 30,
    duration_seconds: int = 16,
    music_file: Path = DEFAULT_MUSIC_FILE,
    frame_pattern: str = "%04d.jpg",
) -> dict[str, Any]:
    """Encode rendered JPEG frames and BGM into a Shorts-ready BT.709 H.264/AAC MP4."""
    expected = fps * duration_seconds
    suffix = Path(frame_pattern).suffix or ".jpg"
    found = len(list(frames_dir.glob(f"*{suffix}")))
    if found != expected:
        raise RuntimeError(f"Expected {expected} video frames, got {found}")
    music = ensure_music(
        music_file,
        min_duration=duration_seconds - 0.2,
        max_duration=duration_seconds + 0.2,
    )

    command = [
        "ffmpeg",
        "-y",
        "-framerate",
        str(fps),
        "-i",
        str(frames_dir / frame_pattern),
        "-i",
        str(music),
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
        str(duration_seconds),
        "-shortest",
        "-metadata",
        f"title={title}",
        "-aspect",
        "9:16",
        "-movflags",
        "+faststart",
        str(output),
    ]
    run(command)
    return validate_final_video(
        output,
        min_duration=duration_seconds - 0.2,
        max_duration=duration_seconds + 0.2,
    )
