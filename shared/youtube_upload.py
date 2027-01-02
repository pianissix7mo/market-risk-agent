from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import history_store, state_sync, youtube_metadata


SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]
TOKEN_URI = "https://oauth2.googleapis.com/token"
UPLOAD_STATE_BRANCH = os.environ.get("UPLOAD_STATE_BRANCH", "upload-state").strip() or "upload-state"
DEFAULT_CHANNEL = "market-risk"
LEGACY_UPLOAD_STATE_PATH = "upload_state.json"
LEGACY_FALLBACK_CHANNELS = frozenset({"market-risk", "finance"})
CHANNEL_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "market-risk": ("finance",),
    "finance": ("market-risk",),
}
DEFINITIVE_403_REASONS = frozenset(
    {
        "quotaExceeded",
        "dailyLimitExceeded",
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "uploadLimitExceeded",
        "forbidden",
        "insufficientPermissions",
        "youtubeSignupRequired",
        "accessNotConfigured",
        "channelNotFound",
    }
)


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def state_file_path(channel: str = DEFAULT_CHANNEL) -> str:
    slug = state_sync.validate_channel_slug(channel)
    return f"state/{slug}.json"


def resolve_channel_and_key(
    channel: str | None = None,
    channel_key: str | None = None,
) -> tuple[str, str]:
    resolved_channel = (
        channel
        or os.environ.get("UPLOAD_STATE_CHANNEL")
        or DEFAULT_CHANNEL
    ).strip() or DEFAULT_CHANNEL
    default_key = "finance" if resolved_channel == "market-risk" else resolved_channel
    resolved_key = (
        channel_key
        or os.environ.get("YOUTUBE_CHANNEL_KEY")
        or default_key
    ).strip() or default_key
    return resolved_channel, resolved_key


def parse_metadata(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("TITLE\n") or "\n\nDESCRIPTION\n" not in text:
        raise ValueError(f"Unexpected metadata format in {path}")

    title_part, description = text.split("\n\nDESCRIPTION\n", 1)
    title = title_part.removeprefix("TITLE\n").strip()
    description = description.strip()

    if not title:
        raise ValueError("YouTube title is empty")

    # Keep an explicit Shorts signal in both title/description metadata, then
    # validate the final title length sent to YouTube.
    if "#shorts" not in title.lower():
        title = f"{title} #Shorts"
    if "#shorts" not in description.lower():
        description = f"{description}\n\n#Shorts"

    return youtube_metadata.normalize(title, description)


def find_video(media_dir: Path, pattern: str = "Market Risk Monitor *.mp4") -> Path:
    videos = sorted(media_dir.glob(pattern))
    if len(videos) != 1:
        raise RuntimeError(
            f"Expected exactly one MP4 matching '{pattern}' in {media_dir}, found {len(videos)}"
        )
    return videos[0]


def inspect_short_format(video_path: Path) -> None:
    probe = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,sample_aspect_ratio,display_aspect_ratio:format=duration",
                "-of",
                "json",
                str(video_path),
            ],
            text=True,
        )
    )

    stream = probe["streams"][0]
    width = int(stream["width"])
    height = int(stream["height"])
    duration = float(probe["format"]["duration"])
    sar = stream.get("sample_aspect_ratio", "unknown")
    dar = stream.get("display_aspect_ratio", "unknown")

    print("Shorts format diagnostics:")
    print(f"  resolution: {width}x{height}")
    print(f"  duration: {duration:.3f}s")
    print(f"  sample_aspect_ratio: {sar}")
    print(f"  display_aspect_ratio: {dar}")

    if width >= height:
        raise RuntimeError(f"Video is not portrait: {width}x{height}")
    if duration > 180.0:
        raise RuntimeError(f"Video is longer than 3 minutes: {duration:.3f}s")


def build_credentials() -> Credentials:
    # Omit explicit scopes on refresh so legacy youtube.upload-only tokens stay
    # compatible while tokens also authorized with youtube.readonly retain it
    # for channels.list(part="id", mine=True) verification.
    creds = Credentials(
        token=None,
        refresh_token=require_env("YOUTUBE_REFRESH_TOKEN"),
        token_uri=TOKEN_URI,
        client_id=require_env("YOUTUBE_CLIENT_ID"),
        client_secret=require_env("YOUTUBE_CLIENT_SECRET"),
        scopes=None,
    )
    creds.refresh(Request())
    return creds


def privacy_status() -> str:
    value = os.environ.get("YOUTUBE_PRIVACY_STATUS", "public").strip().lower()
    if value not in {"private", "unlisted", "public"}:
        raise ValueError(f"Invalid YOUTUBE_PRIVACY_STATUS: {value}")
    return value


def build_youtube_client():
    return build(
        "youtube",
        "v3",
        credentials=build_credentials(),
        cache_discovery=False,
    )


def verify_expected_channel(
    youtube,
    expected_channel_id: str | None = None,
) -> str:
    """Require an unambiguous match before writing pending or starting an upload."""
    expected = os.environ.get("EXPECTED_YOUTUBE_CHANNEL_ID", "").strip()
    if not expected:
        raise RuntimeError("Missing EXPECTED_YOUTUBE_CHANNEL_ID. Refusing YouTube upload.")
    if expected_channel_id is not None and expected_channel_id.strip() != expected:
        raise RuntimeError("YouTube channel ID mismatch between CLI and EXPECTED_YOUTUBE_CHANNEL_ID")

    response = youtube.channels().list(part="id", mine=True).execute()
    items = response.get("items") if isinstance(response, dict) else None
    actual_ids = [
        str(item.get("id", "")).strip()
        for item in (items or [])
        if isinstance(item, dict) and str(item.get("id", "")).strip()
    ]
    if not isinstance(items, list) or len(items) != 1 or actual_ids != [expected]:
        raise RuntimeError(
            f"YouTube channel ID mismatch: expected {expected!r}, got {actual_ids!r} "
            "from channels.list(part='id', mine=True). Refusing to write pending state "
            "or upload video."
        )

    print(f"Verified YouTube channel ID matches EXPECTED_YOUTUBE_CHANNEL_ID: {expected}")
    return expected


class UploadResponseVerificationError(RuntimeError):
    """An upload may exist, but the returned response cannot verify delivery."""


def upload_video(
    youtube,
    video_path: Path,
    title: str,
    description: str,
    privacy: str,
    *,
    expected_channel_id: str,
    category_id: str = "27",
    tags: list[str] | None = None,
) -> str:
    title, description = youtube_metadata.normalize(title, description)
    request = youtube.videos().insert(
        part="snippet,status",
        body={
            "snippet": {
                "title": title,
                "description": description,
                "categoryId": category_id,
                "tags": tags if tags is not None else ["Shorts", "美股", "Market Risk"],
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        },
        media_body=MediaFileUpload(
            str(video_path),
            mimetype="video/mp4",
            chunksize=8 * 1024 * 1024,
            resumable=True,
        ),
        notifySubscribers=False,
    )

    response = None
    while response is None:
        status, response = request.next_chunk(num_retries=3)
        if status is not None:
            print(f"Upload progress: {int(status.progress() * 100)}%")

    try:
        actual_channel = (response.get("snippet") or {}).get("channelId")
        actual_privacy = (response.get("status") or {}).get("privacyStatus")
    except (AttributeError, TypeError) as exc:
        raise UploadResponseVerificationError("Malformed upload response") from exc
    if actual_channel != expected_channel_id or actual_privacy != privacy:
        # The video may already exist. Keep pending until reconciled in Studio.
        message = (
            f"YouTube upload verification failed for video {response.get('id')!r}: "
            f"channelId={actual_channel!r} (expected {expected_channel_id!r}), "
            f"privacyStatus={actual_privacy!r} (expected {privacy!r})"
        )
        print(f"ERROR: {message}", file=sys.stderr)
        raise UploadResponseVerificationError(message)
    video_id = response.get("id")
    if not isinstance(video_id, str) or not video_id.strip():
        raise UploadResponseVerificationError("Upload response missing valid video ID")
    video_id = video_id.strip()
    print(f"YouTube upload successful: {video_id}")
    print(f"Standard URL: https://youtu.be/{video_id}")
    print(f"Shorts URL: https://www.youtube.com/shorts/{video_id}")
    print(f"Privacy: {privacy}")
    return video_id


def _is_definitive_pre_upload_rejection(exc: BaseException) -> bool:
    """Return True only when YouTube definitively rejected the upload without creating a video."""
    if not isinstance(exc, HttpError):
        return False

    resp = getattr(exc, "resp", None)
    raw_status = getattr(resp, "status", None)
    try:
        status = int(raw_status)
    except (TypeError, ValueError):
        return False

    if status in {400, 401}:
        return True
    if status != 403:
        return False

    content = getattr(exc, "content", b"")
    if isinstance(content, bytes):
        if len(content) > 131072:
            return False
        content_text = content.decode("utf-8", errors="ignore")
    else:
        content_text = str(content or "")
        if len(content_text) > 131072:
            return False

    try:
        parsed = json.loads(content_text)
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    err_obj = parsed.get("error")
    if not isinstance(err_obj, dict):
        return False
    errors = err_obj.get("errors")
    if not isinstance(errors, list) or not errors:
        return False

    reasons: set[str] = set()
    for item in errors:
        if not isinstance(item, dict):
            return False
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return False
        reasons.add(reason.strip())

    return bool(reasons) and reasons <= DEFINITIVE_403_REASONS


def _normalize_upload_state(data: Any) -> dict:
    if data is None:
        return {"version": 1, "uploads": {}}
    if not isinstance(data, dict):
        raise RuntimeError("Upload state is not a JSON object")
    uploads = data.get("uploads")
    if uploads is None:
        uploads = {}
    if not isinstance(uploads, dict):
        raise RuntimeError("Upload state 'uploads' must be an object")
    state = dict(data)
    state.setdefault("version", 1)
    state["uploads"] = dict(uploads)
    return state


def _legacy_fallback_path(channel: str) -> str | None:
    return LEGACY_UPLOAD_STATE_PATH if channel in LEGACY_FALLBACK_CHANNELS else None


def load_upload_state(channel: str = DEFAULT_CHANNEL) -> tuple[dict, str | None]:
    path = state_file_path(channel)
    fallback = _legacy_fallback_path(channel)
    data, blob_sha = state_sync.read_json_file(
        path,
        branch=UPLOAD_STATE_BRANCH,
        fallback_rel_path=fallback,
    )
    if data is None:
        return {"version": 1, "uploads": {}}, None
    if blob_sha is None and fallback is not None:
        print(
            f"Channel ledger {path} not found yet; loaded legacy {fallback} "
            "to preserve confirmed upload history.",
            file=sys.stderr,
        )
    return _normalize_upload_state(data), blob_sha


def update_upload_state_entry(
    key: str,
    entry: dict,
    message: str,
    *,
    channel: str = DEFAULT_CHANNEL,
) -> tuple[dict, str]:
    """Atomically write a single upload ledger key via state_sync.update_json_file()."""
    path = state_file_path(channel)
    fallback = _legacy_fallback_path(channel)

    def _updater(current: Any) -> dict:
        state = _normalize_upload_state(current)
        # A concurrent run may have claimed this date since the initial read.
        channel_key, _, day = key.rpartition(":")
        _, existing = _lookup_existing_upload(state["uploads"], channel, channel_key, day)
        if existing is not None and existing != entry:
            same_claim = (
                isinstance(existing, dict)
                and bool(entry.get("claim_id"))
                and existing.get("claim_id") == entry["claim_id"]
            )
            if not (same_claim and existing.get("status") == "pending" and entry.get("status") == "confirmed"):
                raise RuntimeError(f"Upload ledger changed for {key}, refusing to overwrite it")
        state["uploads"][key] = entry
        return state

    return state_sync.update_json_file(
        path,
        _updater,
        message,
        branch=UPLOAD_STATE_BRANCH,
        default=lambda: {"version": 1, "uploads": {}},
        fallback_rel_path=fallback,
    )


def delete_upload_state_entry(
    key: str,
    message: str,
    *,
    channel: str = DEFAULT_CHANNEL,
    claim_id: str | None = None,
) -> tuple[dict, str]:
    """Atomically roll back a pending upload ledger key without touching confirmed entries."""
    path = state_file_path(channel)
    fallback = _legacy_fallback_path(channel)

    def _updater(current: Any) -> dict:
        state = _normalize_upload_state(current)
        existing = state["uploads"].get(key)
        if not isinstance(existing, dict) or str(existing.get("status", "")).lower() != "pending":
            return state
        if not claim_id or existing.get("claim_id") != claim_id:
            raise RuntimeError(f"Refusing to roll back another upload for {key}")
        state["uploads"].pop(key, None)
        return state

    return state_sync.update_json_file(
        path,
        _updater,
        message,
        branch=UPLOAD_STATE_BRANCH,
        default=lambda: {"version": 1, "uploads": {}},
        fallback_rel_path=fallback,
    )


def _state_key(channel_key: str, market_date: str) -> str:
    return f"{channel_key}:{market_date}"


def _lookup_existing_upload(
    uploads: dict,
    channel: str,
    channel_key: str,
    market_date: str,
) -> tuple[str, Any]:
    primary_key = _state_key(channel_key, market_date)
    candidates = [primary_key]
    for alias in (*CHANNEL_KEY_ALIASES.get(channel, ()), *CHANNEL_KEY_ALIASES.get(channel_key, ())):
        candidate = _state_key(alias, market_date)
        if candidate not in candidates:
            candidates.append(candidate)
    for key in candidates:
        if key in uploads:
            if uploads[key] is None:
                raise RuntimeError(
                    f"Upload state for {key} is malformed; refusing an automatic upload until reconciled."
                )
            return key, uploads[key]
    return primary_key, None


def _inspect_existing_upload_entry(key: str, existing: Any) -> tuple[str, str | None]:
    """Classify an existing ledger entry, failing closed on pending or malformed state."""
    if existing is None:
        return "new", None
    if not isinstance(existing, dict):
        raise RuntimeError(
            f"Upload state for {key} is malformed; refusing an automatic upload until reconciled."
        )
    status = str(existing.get("status", "")).strip().lower()
    if status == "pending":
        raise RuntimeError(
            f"Upload state for {key} is pending from run "
            f"{existing.get('run_id', 'unknown')}. Refusing an automatic retry "
            "because the previous YouTube result is ambiguous; reconcile that "
            "video/state first to avoid a duplicate upload."
        )
    video_id = existing.get("video_id")
    if status == "confirmed" and isinstance(video_id, str) and video_id.strip():
        return "confirmed", video_id.strip()
    raise RuntimeError(
        f"Upload state for {key} has invalid or incomplete status ({existing.get('status')!r}); "
        "refusing an automatic upload until reconciled."
    )


def _write_receipt(
    entry: dict,
    receipt_path: Path = Path("output/upload_receipt.json"),
    *,
    channel: str | None = None,
    channel_key: str | None = None,
    market_date: str | None = None,
    delivery_outcome: str = "newly_uploaded",
) -> dict:
    resolved_channel = (
        channel
        or entry.get("state_channel")
        or entry.get("channel")
        or DEFAULT_CHANNEL
    )
    resolved_uploaded_at = (
        str(entry.get("uploaded_at") or entry.get("updated_at") or "").strip()
        or datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    # Legacy stock receipts may predate date_toronto. Use the original upload
    # timestamp, not the rerun date, so old confirmed deliveries remain valid.
    resolved_date = (
        str(entry.get("date_toronto") or "").strip()
        or history_store.toronto_date_str(datetime.fromisoformat(resolved_uploaded_at))
    )
    extra = dict(entry)
    extra["delivery_outcome"] = delivery_outcome
    if channel_key:
        extra["channel_key"] = channel_key
    receipt = history_store.build_upload_receipt(
        channel=str(resolved_channel),
        video_id=str(entry.get("video_id") or ""),
        date_toronto=resolved_date,
        uploaded_at=resolved_uploaded_at,
        market_date=market_date or entry.get("market_date"),
        extra=extra,
    )
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return receipt


def _load_signals(data_path: Path) -> dict:
    """Published reading, kept in the ledger so its track record can be checked later."""
    data = json.loads(data_path.read_text(encoding="utf-8"))
    signals = data.get("signals") or {}
    return {
        "risk": (signals.get("risk") or {}).get("level"),
        "opportunity": (signals.get("opportunity") or {}).get("level"),
        "qqq_close": (data.get("trend") or {}).get("close"),
    }


def _load_market_date(data_path: Path) -> str:
    if not data_path.is_file():
        raise FileNotFoundError(data_path)
    market_data = json.loads(data_path.read_text(encoding="utf-8"))
    market_date = str(market_data.get("market_date", "")).strip()
    if not market_date:
        raise RuntimeError(f"market_date is missing from {data_path}")
    return market_date


def check_upload_ledger(
    data_path: Path,
    *,
    channel: str | None = None,
    channel_key: str | None = None,
) -> dict:
    """Inspect the channel upload ledger for the current market_date before rendering."""
    market_date = _load_market_date(data_path)
    resolved_channel, resolved_key = resolve_channel_and_key(channel, channel_key)
    state, _state_sha = load_upload_state(channel=resolved_channel)
    key, existing = _lookup_existing_upload(state["uploads"], resolved_channel, resolved_key, market_date)
    status, video_id = _inspect_existing_upload_entry(key, existing)
    return {
        "channel": resolved_channel,
        "key": key,
        "market_date": market_date,
        "status": status,
        "video_id": video_id,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Inspect upload-state for the data JSON without uploading.",
    )
    parser.add_argument(
        "--channel",
        default=None,
        help=f"Channel slug for state/<channel>.json isolation (default: {DEFAULT_CHANNEL}).",
    )
    parser.add_argument(
        "--data-path",
        default="output/latest_data.json",
        help="Path to the channel's latest_data.json.",
    )
    parser.add_argument(
        "--media-dir",
        default="output/media",
        help="Directory containing the rendered MP4 and title_description.txt.",
    )
    parser.add_argument(
        "--receipt-path",
        default=None,
        help="Output path for upload_receipt.json (defaults to <data-path dir>/upload_receipt.json).",
    )
    parser.add_argument(
        "--video-glob",
        default="Market Risk Monitor *.mp4",
        help="Glob pattern to locate the MP4 file inside --media-dir.",
    )
    parser.add_argument(
        "--expected-channel-id",
        default=None,
        help="Expected YouTube channel ID (must match EXPECTED_YOUTUBE_CHANNEL_ID).",
    )
    parser.add_argument(
        "--category-id",
        default=None,
        help="Optional YouTube categoryId override (defaults to upload_video's 27).",
    )
    parser.add_argument(
        "--tags",
        default=None,
        help="Optional comma-separated YouTube snippet tags override.",
    )
    args = parser.parse_args(argv)

    data_path = Path(args.data_path)
    receipt_path = Path(args.receipt_path) if args.receipt_path else data_path.parent / "upload_receipt.json"
    channel, channel_key = resolve_channel_and_key(args.channel)

    if args.check_only:
        summary = check_upload_ledger(data_path, channel=channel, channel_key=channel_key)
        print(json.dumps(summary, ensure_ascii=False))
        return

    market_date = _load_market_date(data_path)
    state, _state_sha = load_upload_state(channel=channel)
    key, existing = _lookup_existing_upload(state["uploads"], channel, channel_key, market_date)
    status, confirmed_video_id = _inspect_existing_upload_entry(key, existing)
    if status == "confirmed":
        print(
            f"Upload already confirmed for {key}: {confirmed_video_id}. "
            "Skipping duplicate YouTube upload."
        )
        _write_receipt(
            existing,
            receipt_path,
            channel=channel,
            channel_key=channel_key,
            market_date=market_date,
            delivery_outcome="already_confirmed",
        )
        return

    media_dir = Path(args.media_dir)
    metadata_path = media_dir / "title_description.txt"
    if not metadata_path.is_file():
        raise FileNotFoundError(metadata_path)
    video_path = find_video(media_dir, pattern=args.video_glob)
    inspect_short_format(video_path)
    title, description = parse_metadata(metadata_path)
    privacy = privacy_status()
    # The digests are persisted in the claim and inherited by confirmation,
    # so a later workflow run cannot associate a different selection with this video.
    pending_history = data_path.parent / "pending_history.json"
    pending_snapshot = data_path.parent / "pending_snapshot.json"
    pending_sha256 = history_store.pending_payload_digests(
        history_path=pending_history if pending_history.is_file() else None,
        snapshot_path=pending_snapshot if pending_snapshot.is_file() else None,
    )

    # Authenticate and verify channel ownership before writing the pending marker
    # so credential or wrong-channel failures fail closed without mutating state.
    youtube = build_youtube_client()
    verified_id = verify_expected_channel(youtube, expected_channel_id=args.expected_channel_id)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    pending = {
        "claim_id": uuid.uuid4().hex,
        "pending_sha256": pending_sha256,
        "channel": channel_key,
        "state_channel": channel,
        "market_date": market_date,
        "status": "pending",
        "video_id": None,
        "privacy": privacy,
        "title": title,
        "signals": _load_signals(data_path),
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
        "updated_at": now,
    }
    update_upload_state_entry(
        key,
        pending,
        f"Mark upload pending for {channel} ({channel_key}) {market_date}",
        channel=channel,
    )

    print(f"Uploading as Shorts-compatible portrait video: {video_path}")
    print(f"Title: {title}")
    upload_kwargs: dict[str, object] = {"expected_channel_id": verified_id}
    if args.category_id and args.category_id.strip():
        upload_kwargs["category_id"] = args.category_id.strip()
    if args.tags and args.tags.strip():
        parsed_tags = [tag.strip() for tag in args.tags.split(",") if tag.strip()]
        if parsed_tags:
            upload_kwargs["tags"] = parsed_tags
    try:
        video_id = upload_video(youtube, video_path, title, description, privacy, **upload_kwargs)
    except Exception as exc:
        if _is_definitive_pre_upload_rejection(exc):
            try:
                delete_upload_state_entry(
                    key,
                    f"Rollback rejected upload pending state for {channel} ({channel_key}) {market_date}",
                    channel=channel,
                    claim_id=pending["claim_id"],
                )
                print(
                    f"Rolled back pending upload state for {key} after definitive client/quota rejection."
                )
            except Exception as rollback_exc:
                print(
                    f"WARNING: failed to rollback pending state for {key}: {rollback_exc}",
                    file=sys.stderr,
                )
        raise

    uploaded_now = datetime.now(timezone.utc)
    uploaded_at = uploaded_now.isoformat(timespec="seconds")
    date_toronto = history_store.toronto_date_str(uploaded_now)
    confirmed = {
        **pending,
        "status": "confirmed",
        "video_id": video_id,
        "date_toronto": date_toronto,
        "uploaded_at": uploaded_at,
        "updated_at": uploaded_at,
    }
    _write_receipt(
        confirmed,
        receipt_path,
        channel=channel,
        channel_key=channel_key,
        market_date=market_date,
    )
    try:
        update_upload_state_entry(
            key,
            confirmed,
            f"Confirm upload for {channel} ({channel_key}) {market_date}",
            channel=channel,
        )
    except Exception as exc:
        raise RuntimeError(
            f"Video uploaded to YouTube (video_id={video_id}) but failed to persist "
            f"confirmed state for {key}: {exc}"
        ) from exc


if __name__ == "__main__":
    main()
