from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import history_store, state_sync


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
GITHUB_API_ATTEMPTS = 4
GITHUB_RETRY_STATUSES = {429, 500, 502, 503, 504}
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

    if len(title) > 100:
        raise ValueError(f"YouTube title is too long ({len(title)} chars): {title}")

    return title, description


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

    actual_channel = (response.get("snippet") or {}).get("channelId")
    actual_privacy = (response.get("status") or {}).get("privacyStatus")
    if actual_channel != expected_channel_id or actual_privacy != privacy:
        # The video may already exist. Keep pending until reconciled in Studio.
        message = (
            f"YouTube upload verification failed for video {response.get('id')!r}: "
            f"channelId={actual_channel!r} (expected {expected_channel_id!r}), "
            f"privacyStatus={actual_privacy!r} (expected {privacy!r})"
        )
        print(f"ERROR: {message}", file=sys.stderr)
        raise RuntimeError(message)
    video_id = response["id"]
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
        content_text = content.decode("utf-8", errors="ignore")
    else:
        content_text = str(content or "")

    reasons: set[str] = set()
    try:
        parsed = json.loads(content_text)
        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict):
                for item in err_obj.get("errors") or []:
                    if isinstance(item, dict) and item.get("reason"):
                        reasons.add(str(item["reason"]))
    except (ValueError, TypeError):
        pass

    return not reasons or bool(reasons & DEFINITIVE_403_REASONS)


def _github_headers() -> dict[str, str]:
    token = require_env("GITHUB_TOKEN")
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_api(method: str, path: str, *, json_body=None, allow_404=False, attempts: int = GITHUB_API_ATTEMPTS):
    repo = require_env("GITHUB_REPOSITORY")
    url = f"https://api.github.com/repos/{repo}/{path.lstrip('/')}"
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            response = requests.request(
                method,
                url,
                headers=_github_headers(),
                json=json_body,
                timeout=30,
            )
        except requests.RequestException:
            if attempt >= attempts:
                raise
            time.sleep(min(8, 2 ** (attempt - 1)))
            continue

        if allow_404 and response.status_code == 404:
            return None
        if response.status_code in GITHUB_RETRY_STATUSES and attempt < attempts:
            time.sleep(min(8, 2 ** (attempt - 1)))
            continue
        response.raise_for_status()
        return response.json() if response.content else {}
    raise RuntimeError(f"GitHub API request exhausted retries: {method} {path}")


def _ensure_upload_state_branch() -> None:
    """Create a clean minimal orphan upload-state branch if missing; leave existing branches untouched."""
    ref_path = f"git/ref/heads/{UPLOAD_STATE_BRANCH}"
    if _github_api("GET", ref_path, allow_404=True) is not None:
        return

    blob = _github_api(
        "POST",
        "git/blobs",
        json_body={
            "content": (
                "# Upload State\n\n"
                "Per-channel upload ledgers are stored under `state/<channel>.json`.\n"
            ),
            "encoding": "utf-8",
        },
    )
    tree = _github_api(
        "POST",
        "git/trees",
        json_body={
            "tree": [
                {
                    "path": "README.md",
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob["sha"],
                }
            ]
        },
    )
    commit = _github_api(
        "POST",
        "git/commits",
        json_body={
            "message": f"Initialize {UPLOAD_STATE_BRANCH} branch",
            "tree": tree["sha"],
            "parents": [],
        },
    )
    try:
        _github_api(
            "POST",
            "git/refs",
            json_body={"ref": f"refs/heads/{UPLOAD_STATE_BRANCH}", "sha": commit["sha"]},
        )
        print(f"Created minimal upload state branch: {UPLOAD_STATE_BRANCH}")
    except requests.HTTPError as exc:
        # A concurrent creator may have won the race. Verify before failing.
        if _github_api("GET", ref_path, allow_404=True) is None:
            raise exc


def _decode_state_item(item: dict) -> dict:
    raw = base64.b64decode(item["content"]).decode("utf-8")
    state = json.loads(raw)
    if not isinstance(state, dict):
        raise RuntimeError("Upload state is not a JSON object")
    uploads = state.setdefault("uploads", {})
    if not isinstance(uploads, dict):
        raise RuntimeError("Upload state 'uploads' must be an object")
    state.setdefault("version", 1)
    return state


def load_upload_state(channel: str = DEFAULT_CHANNEL) -> tuple[dict, str | None]:
    _ensure_upload_state_branch()
    path = state_file_path(channel)
    item = _github_api(
        "GET",
        f"contents/{path}?ref={UPLOAD_STATE_BRANCH}",
        allow_404=True,
    )
    if item is not None:
        return _decode_state_item(item), item.get("sha")

    if channel in LEGACY_FALLBACK_CHANNELS:
        legacy_item = _github_api(
            "GET",
            f"contents/{LEGACY_UPLOAD_STATE_PATH}?ref={UPLOAD_STATE_BRANCH}",
            allow_404=True,
        )
        if legacy_item is not None:
            print(
                f"Channel ledger {path} not found yet; loaded legacy {LEGACY_UPLOAD_STATE_PATH} "
                "to preserve confirmed upload history."
            )
            # Return sha=None so the first write creates state/<channel>.json instead of updating the legacy path.
            return _decode_state_item(legacy_item), None

    return {"version": 1, "uploads": {}}, None


def save_upload_state(
    state: dict,
    sha: str | None,
    message: str,
    *,
    channel: str = DEFAULT_CHANNEL,
) -> str:
    del sha  # Concurrency control is handled by git fetch -> rebase -> push retries.
    path = state_file_path(channel)
    return state_sync.write_json_file(
        path,
        state,
        message,
        branch=UPLOAD_STATE_BRANCH,
    )


def update_upload_state_entry(
    state: dict,
    sha: str | None,
    key: str,
    entry: dict,
    message: str,
    *,
    channel: str = DEFAULT_CHANNEL,
    conflict_retries: int = 2,
) -> tuple[dict, str]:
    """Write a single upload ledger key, reconciling 409 SHA conflicts safely."""
    current_state, current_sha = state, sha
    for attempt in range(conflict_retries + 1):
        current_state["uploads"][key] = entry
        try:
            new_sha = save_upload_state(current_state, current_sha, message, channel=channel)
            return current_state, new_sha
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            is_conflict = status_code == 409 or (status_code == 422 and current_sha is None)
            if is_conflict and attempt < conflict_retries:
                current_state, current_sha = load_upload_state(channel=channel)
                continue
            raise
    raise RuntimeError(f"Could not update upload state for {key}")


def delete_upload_state_entry(
    state: dict,
    sha: str | None,
    key: str,
    message: str,
    *,
    channel: str = DEFAULT_CHANNEL,
    conflict_retries: int = 2,
) -> tuple[dict, str | None]:
    """Roll back a pending upload ledger key safely without touching confirmed entries."""
    current_state, current_sha = state, sha
    for attempt in range(conflict_retries + 1):
        existing = current_state.get("uploads", {}).get(key)
        if not isinstance(existing, dict) or str(existing.get("status", "")).lower() != "pending":
            return current_state, current_sha
        current_state["uploads"].pop(key, None)
        try:
            new_sha = save_upload_state(current_state, current_sha, message, channel=channel)
            return current_state, new_sha
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code == 409 and attempt < conflict_retries:
                current_state, current_sha = load_upload_state(channel=channel)
                continue
            raise
    raise RuntimeError(f"Could not roll back pending upload state for {key}")


def _state_key(channel_key: str, market_date: str) -> str:
    return f"{channel_key}:{market_date}"


def _lookup_existing_upload(
    uploads: dict,
    channel: str,
    channel_key: str,
    market_date: str,
) -> tuple[str, dict | None]:
    primary_key = _state_key(channel_key, market_date)
    candidates = [primary_key]
    for alias in (*CHANNEL_KEY_ALIASES.get(channel, ()), *CHANNEL_KEY_ALIASES.get(channel_key, ())):
        candidate = _state_key(alias, market_date)
        if candidate not in candidates:
            candidates.append(candidate)
    for key in candidates:
        existing = uploads.get(key)
        if isinstance(existing, dict):
            return key, existing
    return primary_key, None


def _write_receipt(entry: dict, receipt_path: Path = Path("output/upload_receipt.json")) -> None:
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")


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

    if isinstance(existing, dict):
        status = str(existing.get("status", "")).lower()
        if status == "confirmed" and existing.get("video_id"):
            return {
                "channel": resolved_channel,
                "key": key,
                "market_date": market_date,
                "status": "confirmed",
                "video_id": existing["video_id"],
            }
        if status == "pending":
            raise RuntimeError(
                f"Upload state for {key} is pending from run "
                f"{existing.get('run_id', 'unknown')}. Refusing an automatic retry "
                "because the previous YouTube result is ambiguous; reconcile that "
                "video/state first to avoid a duplicate upload."
            )

    return {
        "channel": resolved_channel,
        "key": key,
        "market_date": market_date,
        "status": "new",
        "video_id": None,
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

    media_dir = Path(args.media_dir)
    metadata_path = media_dir / "title_description.txt"
    if not metadata_path.is_file():
        raise FileNotFoundError(metadata_path)

    market_date = _load_market_date(data_path)
    video_path = find_video(media_dir, pattern=args.video_glob)
    inspect_short_format(video_path)
    title, description = parse_metadata(metadata_path)
    privacy = privacy_status()

    state, state_sha = load_upload_state(channel=channel)
    key, existing = _lookup_existing_upload(state["uploads"], channel, channel_key, market_date)

    if isinstance(existing, dict):
        status = str(existing.get("status", "")).lower()
        if status == "confirmed" and existing.get("video_id"):
            print(
                f"Upload already confirmed for {key}: {existing['video_id']}. "
                "Skipping duplicate YouTube upload."
            )
            _write_receipt(existing, receipt_path)
            return
        if status == "pending":
            raise RuntimeError(
                f"Upload state for {key} is pending from run "
                f"{existing.get('run_id', 'unknown')}. Refusing an automatic retry "
                "because the previous YouTube result is ambiguous; reconcile that "
                "video/state first to avoid a duplicate upload."
            )

    # Authenticate and verify channel ownership before writing the pending marker
    # so credential or wrong-channel failures fail closed without mutating state.
    youtube = build_youtube_client()
    verified_id = verify_expected_channel(youtube, expected_channel_id=args.expected_channel_id)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    pending = {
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
    state, state_sha = update_upload_state_entry(
        state,
        state_sha,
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
                    state,
                    state_sha,
                    key,
                    f"Rollback rejected upload pending state for {channel} ({channel_key}) {market_date}",
                    channel=channel,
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

    confirmed = {
        **pending,
        "status": "confirmed",
        "video_id": video_id,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _write_receipt(confirmed, receipt_path)
    try:
        update_upload_state_entry(
            state,
            state_sha,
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

    if channel == "tech-pol-odds":
        data = json.loads(data_path.read_text(encoding="utf-8"))
        if data.get("source_mode") == "live":
            metadata = {
                item["id"]: {"probability": item["probability"], "market_id": item.get("market_id")}
                for item in data["events"]
            }
            history_store.HistoryStore(channel, ttl_days=2).record(metadata.keys(), meta_by_id=metadata)


if __name__ == "__main__":
    main()
