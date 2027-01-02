"""Private daily delivery. Never pass annual data to CI outputs or upload receipts."""
import hashlib
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from shared import annual_drive, audio_pool, history_store, state_sync, video_utils, youtube_metadata

ROOT = Path(__file__).resolve().parents[1]
SUBJECT = {"careers-future": "soc", "hard-math-decoded": "question",
           "human-stars": "person_id", "civilization-history": "title"}


def identifiers(channel, row):
    key = " ".join(row[SUBJECT[channel]].casefold().split())
    if not key:
        raise ValueError("Missing subject")
    return {"episode_id": row["id"], "subject_id": hashlib.sha256(key.encode()).hexdigest()}


def available(uploads, day):
    used = set()
    delivered_today = False
    for key, entry in uploads.items():
        if entry["status"] != "confirmed" or not entry["video_id"]:
            raise RuntimeError("Unresolved upload. Reconcile in Studio before retrying.")
        if not isinstance(entry.get("date_toronto"), str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}", entry["date_toronto"]):
            raise RuntimeError("Incomplete confirmed receipt; reconcile before retrying")
        if key.endswith(":" + day) or entry["date_toronto"] == day:
            delivered_today = True
        used.update((entry["episode_id"], entry["subject_id"]))
    return None if delivered_today else used


def choose(channel, rows, uploads, day):
    used = available(uploads, day)
    if used is None:
        return None
    evergreen = None
    for row in rows:
        if used.intersection(identifiers(channel, row).values()):
            continue
        appointment = row.get("anniversary_date")
        if channel == "human-stars":
            appointment = row["date"]
            if appointment[5:] != row["birth_date"][5:]:
                raise ValueError("Inconsistent birthday")
        if appointment:
            if appointment[5:] == day[5:]:
                return row
        elif evergreen is None:
            evergreen = row
    return evergreen


def release_style(uploads):
    """Cycle the six styles by successful deliveries, not scheduled dates."""
    # The channel-specific ledger has been checked by available(). Count each
    # confirmed video once; a failed render, skipped date, or duplicate receipt
    # must not advance the cycle.
    videos = {entry["video_id"] for entry in uploads.values()
              if entry["status"] == "confirmed" and entry.get("video_id")}
    return str(1 + len(videos) % 6)


def render(channel, row, tmp):
    src = tmp / "source"
    src.write_text(json.dumps(dict(row, auditedCard=True) if channel == "hard-math-decoded" else row))
    silent = tmp / "render.mp4"
    video = tmp / "short.mp4"
    directory = ROOT / "channels" / channel
    cmd = ["node", directory / "generate_short.cjs", src, row["id"], silent]
    if channel in annual_drive.INDEX:
        cmd = [sys.executable, directory / "generate_short.py", src, tmp, row["id"], silent]
        if channel == "civilization-history":
            cmd.extend(["--manifest", tmp / "index"])
    env = {k: os.environ[k] for k in ("PATH", "HOME", "NODE_PATH", "CJK_FONT_DIR") if k in os.environ}
    subprocess.run(cmd, check=True, env=dict(env, CANVAS_BACKEND="node"), timeout=480)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", silent,
                    *audio_pool.audio_input_args(audio_pool.FALLBACK_MUSIC_FILE),
                    "-map", "0:v", "-map", "1:a", "-af", audio_pool.build_audio_filter(),
                    "-c:v", "copy", "-c:a", "aac", "-t", "16", "-movflags", "+faststart", video],
                   check=True, timeout=60)
    video_utils.validate_final_video(video, require_baseline=False)
    streams = video_utils.probe_json(video)["streams"]
    if next(s for s in streams if s["codec_type"] == "video")["nb_frames"] != "480":
        raise RuntimeError("Incomplete render")
    return video


def claim(state, key, pending):
    uploads = state["uploads"]
    if uploads.get(key) == pending:
        return state  # state_sync retry after a lost push response
    used = available(uploads, key.split(":")[-1])
    if used is None or used.intersection((pending["episode_id"], pending["subject_id"])):
        raise RuntimeError("Concurrent claim")
    uploads[key] = pending
    return state


# Only fixed numeric codes cross the private subprocess boundary. The shell
# maps these to constant diagnostic strings; never emit exception text or data.
UPLOAD_NETWORK = 28
UPLOAD_VERIFICATION = 29
UPLOAD_AUTH_REFRESH = 30
UPLOAD_HTTP_OTHER = 31
UPLOAD_HTTP_CODES = {
    (400, None): 40,
    (401, None): 41,
    (403, None): 42,
    (404, None): 43,
    (408, None): 44,
    (409, None): 45,
    (410, None): 46,
    (412, None): 47,
    (413, None): 48,
    (429, None): 49,
    (500, None): 50,
    (501, None): 51,
    (502, None): 52,
    (503, None): 53,
    (504, None): 54,
    (400, "uploadLimitExceeded"): 60,
    (400, "invalidTitle"): 61,
    (400, "invalidDescription"): 62,
    (400, "invalidCategoryId"): 63,
    (400, "invalidTags"): 64,
    (400, "invalidVideoMetadata"): 65,
    (400, "badRequest"): 66,
    (400, "invalidPublishAt"): 67,
    (400, "defaultLanguageNotSet"): 68,
    (400, "invalidRecordingDetails"): 69,
    (401, "authError"): 70,
    (401, "expired"): 71,
    (403, "quotaExceeded"): 72,
    (403, "uploadLimitExceeded"): 73,
    (403, "dailyLimitExceeded"): 74,
    (403, "rateLimitExceeded"): 75,
    (403, "userRateLimitExceeded"): 76,
    (403, "forbidden"): 77,
    (403, "insufficientPermissions"): 78,
    (403, "youtubeSignupRequired"): 79,
    (403, "accessNotConfigured"): 80,
    (403, "channelNotFound"): 81,
    (403, "authenticatedUserAccountClosed"): 82,
    (403, "authenticatedUserAccountSuspended"): 83,
    (403, "authenticatedUserNotChannel"): 84,
    (403, "channelClosed"): 85,
    (403, "channelSuspended"): 86,
    (403, "unsupportedSupervisedAccount"): 87,
    (403, "forbiddenPrivacySetting"): 88,
    (403, "forbiddenLicenseSetting"): 89,
    (413, "uploadTooLarge"): 90,
    (503, "backendError"): 91,
}


def upload_failure_code(exc):
    from google.auth.exceptions import RefreshError, TransportError
    from googleapiclient.errors import HttpError
    from httplib2 import HttpLib2Error
    from shared.youtube_upload import UploadResponseVerificationError

    if isinstance(exc, UploadResponseVerificationError):
        return UPLOAD_VERIFICATION
    if isinstance(exc, RefreshError):
        return UPLOAD_AUTH_REFRESH
    if isinstance(exc, (TimeoutError, ConnectionError, socket.gaierror, ssl.SSLError,
                        TransportError, HttpLib2Error)):
        return UPLOAD_NETWORK
    if not isinstance(exc, HttpError):
        return 26  # Unknown upload failure; preserve uncertainty.
    status = getattr(getattr(exc, "resp", None), "status", None)
    if type(status) is not int:
        return UPLOAD_HTTP_OTHER
    fallback = UPLOAD_HTTP_CODES.get((status, None), UPLOAD_HTTP_OTHER)
    content = getattr(exc, "content", None)
    if not isinstance(content, (str, bytes)) or len(content) > 131072:
        return fallback
    try:
        parsed = json.loads(content)
        errors = parsed["error"]["errors"]
        if not isinstance(errors, list) or not errors:
            return fallback
        reasons = {item["reason"] for item in errors}
    except (ValueError, TypeError, KeyError, RecursionError):
        return fallback
    # Multiple reasons, malformed responses, and unknown strings must not be
    # reported as a definitive error, even if one reason appears on the list.
    if len(reasons) != 1:
        return fallback
    reason = next(iter(reasons))
    if not isinstance(reason, str):
        return fallback
    return UPLOAD_HTTP_CODES.get((status, reason), fallback)


# Diagnostic codes describe the observed failure only, not proof of rejection.
# Do not use them to decide whether it is safe to release the claim.
def deliver(api, channel, day, row, video, credit, *, stage=lambda code: None):
    stage(24)  # account/metadata preflight
    youtube = api.build_youtube_client()
    verified = api.verify_expected_channel(youtube)
    title = row[{"careers-future": "subject", "hard-math-decoded": "question",
                 "human-stars": "name_zh", "civilization-history": "title"}[channel]]
    if channel == "careers-future":
        credit = row["sources"]["credit"]
    if channel == "human-stars":
        credit = row["portrait"]["artist"] + "\n" + credit
    title, description = youtube_metadata.normalize(
        title if len(title) <= 100 else title[:98] + "…", credit + "\n#Shorts")
    if history_store.toronto_date_str() != day:
        raise RuntimeError("Day changed during render")
    key = f"{channel}:{day}"
    pending = dict(identifiers(channel, row), claim_id=uuid.uuid4().hex, status="pending")
    stage(25)  # state reservation
    state_sync.update_json_file(api.state_file_path(channel), lambda s: claim(s, key, pending),
                                f"Reserve {channel} {day}", branch=api.UPLOAD_STATE_BRANCH,
                                default=lambda: {"version": 1, "uploads": {}})
    if history_store.toronto_date_str() != day:
        api.delete_upload_state_entry(key, f"Release expired {channel} {day}",
                                      channel=channel, claim_id=pending["claim_id"])
        raise RuntimeError("Day changed before upload")
    stage(26)  # upload; on uncertain outcome keep the claim
    try:
        video_id = api.upload_video(youtube, video, title, description, "public",
                                    expected_channel_id=verified, tags=["Shorts"])
    except Exception as exc:
        stage(upload_failure_code(exc))
        if api._is_definitive_pre_upload_rejection(exc):
            api.delete_upload_state_entry(key, f"Release rejected {channel} {day}",
                                          channel=channel, claim_id=pending["claim_id"])
        raise
    if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        stage(UPLOAD_VERIFICATION)
        raise RuntimeError("Unknown result")
    stage(27)  # YouTube accepted the video; do not upload again
    now = datetime.now(timezone.utc)
    confirmed = dict(pending, status="confirmed", video_id=video_id,
                     scheduled_date_toronto=day, uploaded_at=now.isoformat(),
                     date_toronto=history_store.toronto_date_str(now))
    api.update_upload_state_entry(key, confirmed, f"Confirm {channel} {day}", channel=channel)


def main(stage=lambda code: None):
    stage(20)  # setup
    from shared import youtube_upload as api
    channel = os.environ["CHANNEL"]
    expected = os.environ["EXPECTED_YOUTUBE_CHANNEL_ID"]
    if (channel not in SUBJECT or os.environ.get("ENABLED") != "yes" or
            os.environ.get("GITHUB_REF") != "refs/heads/main" or
            os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or
            not re.fullmatch(r"UC[\w-]{22}", expected, re.ASCII) or
            os.environ["ALL_CHANNEL_IDS"].split(",").count(expected) != 1):
        raise RuntimeError("Invalid configuration")
    day = history_store.toronto_date_str()
    stage(21)  # state read and reconciliation
    state, _ = api.load_upload_state(channel)
    if available(state["uploads"], day) is None:
        return
    stage(22)  # private catalog/asset preparation
    parent, rows = annual_drive.catalog(channel)
    row = choose(channel, rows, state["uploads"], day)
    if row is None:
        return
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        credit = annual_drive.prepare(channel, parent, row, tmp)
        stage(23)  # renderer and final media check
        # Use delivery order even when birthday/anniversary rows arrive out of
        # episode order. Leave the catalog row and publication receipt unchanged.
        video = render(channel, dict(row, style=release_style(state["uploads"])), tmp)
        deliver(api, channel, day, row, video, credit, stage=stage)


def cli():
    code = 20

    def stage(value):
        nonlocal code
        code = value

    try:
        main(stage)
    except Exception:
        return code
    return 0


if __name__ == "__main__":
    sys.exit(cli())
