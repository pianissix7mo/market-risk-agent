"""Private daily delivery. Never pass annual data to CI outputs or upload receipts."""
import hashlib
import json
import os
import re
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


# Only these numeric stage codes cross the private subprocess boundary.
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
        if api._is_definitive_pre_upload_rejection(exc):
            api.delete_upload_state_entry(key, f"Release rejected {channel} {day}",
                                          channel=channel, claim_id=pending["claim_id"])
        raise
    if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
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
        video = render(channel, row, tmp)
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
