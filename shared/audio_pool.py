"""Minimal shared random BGM pool for all 9 YouTube Shorts channels (fixed 16.0s).

Scans ``shared/assets/audio/pool/`` for supported audio tracks (``.mp3``, ``.wav``,
``.m4a``, ``.aac``). Picks a random track, avoiding the previous track name when
``last_track`` is provided and at least 2 tracks exist in the pool. Gracefully
falls back to ``shared/assets/audio/a_night_alone_16s.mp3`` when the pool is empty.

Provides standardized FFmpeg audio input & filter helpers to strictly maintain
16.0-second duration (trimming tracks >16s, looping tracks <16s) with gentle
0.3s fade-in, 0.8s fade-out, and basic volume balancing.
"""
from __future__ import annotations

import math
import random
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIO_DIR = REPO_ROOT / "shared" / "assets" / "audio"
POOL_DIR = AUDIO_DIR / "pool"
FALLBACK_MUSIC_FILE = AUDIO_DIR / "a_night_alone_16s.mp3"

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset({".mp3", ".wav", ".m4a", ".aac"})
DEFAULT_DURATION_SECONDS = 16.0
FADE_IN_SECONDS = 0.3
FADE_OUT_SECONDS = 0.8
DEFAULT_VOLUME = 0.85


def list_pool_tracks(pool_dir: Path = POOL_DIR) -> list[Path]:
    """Return sorted supported audio files inside ``pool_dir``."""
    directory = Path(pool_dir)
    if not directory.is_dir():
        return []
    tracks = [
        entry
        for entry in directory.iterdir()
        if entry.is_file()
        and not entry.name.startswith(".")
        and entry.suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    tracks.sort(key=lambda p: p.name.lower())
    return tracks


def pick_track(
    *,
    pool_dir: Path = POOL_DIR,
    fallback: Path = FALLBACK_MUSIC_FILE,
    last_track: str | Path | None = None,
    rng: random.Random | None = None,
) -> Path:
    """Pick a random audio track from ``pool_dir`` with repeat avoidance and fallback.

    - Scans ``pool_dir`` for ``.mp3``, ``.wav``, ``.m4a``, ``.aac`` files.
    - If ``last_track`` is provided and at least 2 tracks are in the pool, excludes
      ``last_track`` (matched by filename) to avoid back-to-back repeats.
    - If ``pool_dir`` has no audio files, gracefully falls back to ``fallback``.
    """
    tracks = list_pool_tracks(pool_dir)
    if not tracks:
        fallback_path = Path(fallback)
        if not fallback_path.is_file():
            raise FileNotFoundError(
                f"Audio pool {pool_dir} is empty and fallback music is missing: {fallback_path}"
            )
        return fallback_path

    last_name = Path(last_track).name if last_track is not None and str(last_track).strip() else ""
    candidates = tracks
    if last_name and len(tracks) >= 2:
        filtered = [t for t in tracks if t.name != last_name]
        if filtered:
            candidates = filtered

    chooser = rng if rng is not None else random
    return chooser.choice(candidates)


def build_audio_filter(
    *,
    duration_seconds: float = DEFAULT_DURATION_SECONDS,
    fade_in_seconds: float = FADE_IN_SECONDS,
    fade_out_seconds: float = FADE_OUT_SECONDS,
    volume: float = DEFAULT_VOLUME,
) -> str:
    """Build FFmpeg ``-af`` filter enforcing exact duration, volume balance, and fades.

    Intended to be paired with ``-stream_loop -1 -i <track>`` so tracks shorter
    than ``duration_seconds`` loop seamlessly to fill 16.0s while longer tracks
    are cleanly trimmed to 16.0s.
    """
    dur, fade_in, fade_out, vol = map(float, (duration_seconds, fade_in_seconds, fade_out_seconds, volume))
    if not all(math.isfinite(v) for v in (dur, fade_in, fade_out, vol)):
        raise ValueError("Audio duration, fades and volume must be finite")
    if dur <= 0:
        raise ValueError(f"duration_seconds must be positive, got {duration_seconds!r}")
    fade_in = max(0.0, min(fade_in, dur * 0.5))
    fade_out = max(0.0, min(fade_out, dur * 0.5))
    fade_out_start = max(0.0, dur - fade_out)
    vol = max(0.05, vol)

    filters = [
        # Trim on the track's elapsed time, not its source/container start PTS.
        "asetpts=PTS-STARTPTS",
        f"atrim=0:{dur:.3f}",
        "dynaudnorm=f=150:g=15:p=0.85:m=5",
        f"volume={vol:.2f}",
    ]
    if fade_in > 0:
        filters.append(f"afade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0:
        filters.append(f"afade=t=out:st={fade_out_start:.3f}:d={fade_out:.3f}")
    filters.append(f"apad=whole_dur={dur:.3f}")
    filters.append(f"atrim=0:{dur:.3f}")
    return ",".join(filters)


def audio_input_args(music_file: Path | str) -> list[str]:
    """Return FFmpeg input flags that loop shorter tracks seamlessly."""
    return ["-stream_loop", "-1", "-i", str(music_file)]
