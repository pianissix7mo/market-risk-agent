"""Per-channel cross-day dedup history, 14-day snapshots, and two-stage commit.

Separates remote state on the shared ``upload-state`` branch into two paths:
  - ``history/<channel>.json``: deduplication & cooldown ledger (Toronto calendar-day TTL or permanent)
  - ``snapshots/<channel>.json``: rolling 14-day compact daily snapshots

Enforces a two-stage commit protocol so failed renders or uploads never burn
topic pools or cooldown ledgers:
  - Stage 1 (fetch/generate): read-only against remote ``history/<channel>.json``;
    stage intended writes locally into ``pending_history.json`` / ``pending_snapshot.json``.
  - Stage 2 (post-upload): validate ``upload_receipt.json`` written by
    ``shared/youtube_upload.py`` (requiring ``channel``, ``video_id``,
    ``date_toronto``, ``uploaded_at``) before committing to remote ``upload-state``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import state_sync


T = TypeVar("T")
SCHEMA_VERSION = 1
TORONTO_TZ = ZoneInfo("America/Toronto")
SNAPSHOT_RETENTION_DAYS = 14


def history_file_path(channel: str) -> str:
    slug = state_sync.validate_channel_slug(channel)
    return f"history/{slug}.json"


def snapshot_file_path(channel: str) -> str:
    slug = state_sync.validate_channel_slug(channel)
    return f"snapshots/{slug}.json"


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def toronto_now(now: datetime | None = None) -> datetime:
    """Return ``now`` (or current wall clock) converted to ``America/Toronto``."""
    return _utc_now(now).astimezone(TORONTO_TZ)


def toronto_date(now: datetime | None = None) -> date:
    """Return calendar date in ``America/Toronto``."""
    return toronto_now(now).date()


def toronto_date_str(now: datetime | None = None) -> str:
    """Return ISO calendar date ``YYYY-MM-DD`` in ``America/Toronto``."""
    return toronto_date(now).isoformat()


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_iso_date(raw: Any) -> date | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _entry_toronto_date(entry: dict[str, Any]) -> date | None:
    explicit = _parse_iso_date(entry.get("date_toronto"))
    if explicit is not None:
        return explicit
    recorded_at = _parse_iso_utc(entry.get("recorded_at"))
    if recorded_at is not None:
        return recorded_at.astimezone(TORONTO_TZ).date()
    meta = entry.get("meta")
    if isinstance(meta, dict):
        fallback = _parse_iso_date(meta.get("market_date"))
        if fallback is not None:
            return fallback
    return None


def _empty_history(channel: str) -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "channel": channel,
        "updated_at": None,
        "entries": {},
    }


def _normalize_history(data: Any, channel: str) -> dict[str, Any]:
    if data is None:
        return _empty_history(channel)
    if not isinstance(data, dict):
        raise ValueError(f"History payload for {channel!r} must be a JSON object")
    entries = data.get("entries")
    if entries is None:
        entries = {}
    if not isinstance(entries, dict):
        raise ValueError(f"History 'entries' for {channel!r} must be a JSON object")
    return {
        "version": int(data.get("version") or SCHEMA_VERSION),
        "channel": str(data.get("channel") or channel),
        "updated_at": data.get("updated_at"),
        "entries": dict(entries),
    }


def _empty_snapshots(channel: str, retention_days: int = SNAPSHOT_RETENTION_DAYS) -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "channel": channel,
        "retention_days": int(retention_days),
        "updated_at": None,
        "snapshots": {},
    }


def _normalize_snapshots(
    data: Any,
    channel: str,
    *,
    retention_days: int = SNAPSHOT_RETENTION_DAYS,
) -> dict[str, Any]:
    if data is None:
        return _empty_snapshots(channel, retention_days=retention_days)
    if not isinstance(data, dict):
        raise ValueError(f"Snapshots payload for {channel!r} must be a JSON object")
    snaps = data.get("snapshots")
    if snaps is None:
        snaps = {}
    if not isinstance(snaps, dict):
        raise ValueError(f"Snapshots 'snapshots' for {channel!r} must be a JSON object")
    return {
        "version": int(data.get("version") or SCHEMA_VERSION),
        "channel": str(data.get("channel") or channel),
        "retention_days": int(data.get("retention_days") or retention_days),
        "updated_at": data.get("updated_at"),
        "snapshots": dict(snaps),
    }


def prune_entries(
    data: dict[str, Any],
    *,
    ttl_days: int | float | None,
    now: datetime | None = None,
) -> int:
    """Remove non-permanent entries older than ``ttl_days`` Toronto calendar days.

    An entry recorded on Toronto calendar date ``D`` expires when
    ``(today_toronto - D).days > floor(ttl_days)`` (equivalently
    ``D < today_toronto - timedelta(days=floor(ttl_days))``).
    When ``ttl_days`` is None, all entries are retained permanently and 0 is returned.
    """
    if ttl_days is None:
        return 0
    if ttl_days < 0:
        raise ValueError(f"ttl_days must be non-negative or None, got {ttl_days!r}")

    entries = data.setdefault("entries", {})
    if not isinstance(entries, dict):
        raise ValueError("History 'entries' must be a JSON object")

    today_toronto = toronto_date(now)
    cutoff_date = today_toronto - timedelta(days=int(math.floor(float(ttl_days))))
    expired_keys: list[str] = []
    for item_id, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("permanent") is True:
            continue
        entry_day = _entry_toronto_date(entry)
        if entry_day is not None and entry_day < cutoff_date:
            expired_keys.append(item_id)

    for key in expired_keys:
        entries.pop(key, None)
    return len(expired_keys)


def prune_snapshots(
    data: dict[str, Any],
    *,
    retention_days: int = SNAPSHOT_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """Retain at most the rolling ``retention_days`` (default 14) most recent daily snapshots."""
    keep_days = int(retention_days)
    if keep_days <= 0:
        raise ValueError(f"retention_days must be positive, got {retention_days!r}")

    snaps = data.setdefault("snapshots", {})
    if not isinstance(snaps, dict):
        raise ValueError("Snapshots 'snapshots' must be a JSON object")

    removed = 0
    dated_keys: list[tuple[date, str]] = []
    for key, entry in list(snaps.items()):
        parsed_day = _parse_iso_date(str(key))
        if parsed_day is None and isinstance(entry, dict):
            parsed_day = _parse_iso_date(entry.get("date_toronto"))
        if parsed_day is not None:
            dated_keys.append((parsed_day, key))

    if dated_keys:
        ref_day = toronto_date(now) if now is not None else max(
            toronto_date(None), max(d for d, _ in dated_keys)
        )
        cutoff_date = ref_day - timedelta(days=keep_days - 1)
        for snap_day, key in dated_keys:
            if snap_day < cutoff_date:
                snaps.pop(key, None)
                removed += 1

    if len(snaps) > keep_days:
        ordered = sorted(snaps.keys())
        for stale_key in ordered[:-keep_days]:
            snaps.pop(stale_key, None)
            removed += 1

    data["retention_days"] = keep_days
    return removed


class HistoryStore:
    """Read/write cross-day dedup history for one channel at ``history/<channel>.json``."""

    def __init__(
        self,
        channel: str,
        *,
        branch: str | None = None,
        ttl_days: int | float | None = None,
        remote_url: str | None = None,
        max_attempts: int = state_sync.MAX_PUSH_ATTEMPTS,
    ) -> None:
        if ttl_days is not None and ttl_days < 0:
            raise ValueError(f"ttl_days must be non-negative or None, got {ttl_days!r}")
        self.channel = state_sync.validate_channel_slug(channel)
        self.path = history_file_path(self.channel)
        self.branch = state_sync.resolve_state_branch(branch)
        self.ttl_days = ttl_days
        self.remote_url = remote_url
        self.max_attempts = max_attempts

    def load(
        self,
        *,
        now: datetime | None = None,
        prune: bool = True,
    ) -> dict[str, Any]:
        raw, _sha = state_sync.read_json_file(
            self.path,
            branch=self.branch,
            remote_url=self.remote_url,
            max_attempts=self.max_attempts,
        )
        history = _normalize_history(raw, self.channel)
        if prune and self.ttl_days is not None:
            prune_entries(history, ttl_days=self.ttl_days, now=now)
        return history

    def recent_snapshots(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Read comparison data separately from the deduplication ledger."""
        return SnapshotStore(
            self.channel, branch=self.branch, remote_url=self.remote_url,
        ).load(now=now)["snapshots"]

    def seen_ids(
        self,
        *,
        data: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> set[str]:
        history = (
            _normalize_history(data, self.channel)
            if data is not None
            else self.load(now=now, prune=True)
        )
        if data is not None and self.ttl_days is not None:
            prune_entries(history, ttl_days=self.ttl_days, now=now)
        return set(history["entries"].keys())

    def contains(
        self,
        item_id: str,
        *,
        data: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> bool:
        key = (item_id or "").strip()
        if not key:
            return False
        return key in self.seen_ids(data=data, now=now)

    def filter_unseen(
        self,
        items: Iterable[T],
        *,
        key: Callable[[T], str] | None = None,
        data: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> list[T]:
        seen = self.seen_ids(data=data, now=now)
        result: list[T] = []
        for item in items:
            raw_id = key(item) if key is not None else str(item)
            item_id = raw_id.strip()
            if item_id and item_id not in seen:
                result.append(item)
        return result

    def record(
        self,
        item_ids: str | Iterable[str],
        *,
        meta: dict[str, Any] | None = None,
        meta_by_id: dict[str, dict[str, Any]] | None = None,
        permanent: bool = False,
        message: str | None = None,
        now: datetime | None = None,
        date_toronto: str | None = None,
    ) -> dict[str, Any]:
        """Atomically record one or more published item IDs into ``history/<channel>.json``."""
        raw_list = [item_ids] if isinstance(item_ids, str) else list(item_ids)
        normalized_ids: list[str] = []
        for raw_id in raw_list:
            cleaned = str(raw_id).strip()
            if cleaned and cleaned not in normalized_ids:
                normalized_ids.append(cleaned)
        if not normalized_ids:
            raise ValueError("At least one non-empty item_id is required to record history")

        ref_utc = _utc_now(now)
        timestamp = ref_utc.isoformat(timespec="seconds")
        day_str = (
            _parse_iso_date(date_toronto).isoformat()
            if date_toronto and _parse_iso_date(date_toronto) is not None
            else toronto_date_str(ref_utc)
        )
        commit_message = (
            message
            or f"Record {len(normalized_ids)} history item(s) for {self.channel}"
        )

        def _updater(current: Any) -> dict[str, Any]:
            history = _normalize_history(current, self.channel)
            if self.ttl_days is not None:
                prune_entries(history, ttl_days=self.ttl_days, now=ref_utc)
            entries = history["entries"]
            for item_id in normalized_ids:
                entry: dict[str, Any] = {
                    "recorded_at": timestamp,
                    "date_toronto": day_str,
                }
                if permanent:
                    entry["permanent"] = True
                item_meta: dict[str, Any] = {}
                if meta:
                    item_meta.update(meta)
                if meta_by_id and item_id in meta_by_id:
                    item_meta.update(meta_by_id[item_id])
                if item_meta:
                    entry["meta"] = item_meta
                entries[item_id] = entry
            history["updated_at"] = timestamp
            return history

        updated, _sha = state_sync.update_json_file(
            self.path,
            _updater,
            commit_message,
            branch=self.branch,
            default=lambda: _empty_history(self.channel),
            remote_url=self.remote_url,
            max_attempts=self.max_attempts,
        )
        return updated

    def save(
        self,
        data: dict[str, Any],
        *,
        message: str | None = None,
        now: datetime | None = None,
        prune: bool = True,
    ) -> str:
        """Persist a full history dict to ``history/<channel>.json`` safely."""
        history = _normalize_history(data, self.channel)
        if prune and self.ttl_days is not None:
            prune_entries(history, ttl_days=self.ttl_days, now=now)
        history["updated_at"] = _utc_now(now).isoformat(timespec="seconds")
        commit_message = message or f"Update history for {self.channel}"
        return state_sync.write_json_file(
            self.path,
            history,
            commit_message,
            branch=self.branch,
            remote_url=self.remote_url,
            max_attempts=self.max_attempts,
        )


class SnapshotStore:
    """Rolling 14-day compact daily snapshot store at ``snapshots/<channel>.json``."""

    def __init__(
        self,
        channel: str,
        *,
        branch: str | None = None,
        retention_days: int = SNAPSHOT_RETENTION_DAYS,
        remote_url: str | None = None,
        max_attempts: int = state_sync.MAX_PUSH_ATTEMPTS,
    ) -> None:
        if int(retention_days) <= 0:
            raise ValueError(f"retention_days must be positive, got {retention_days!r}")
        self.channel = state_sync.validate_channel_slug(channel)
        self.path = snapshot_file_path(self.channel)
        self.branch = state_sync.resolve_state_branch(branch)
        self.retention_days = int(retention_days)
        self.remote_url = remote_url
        self.max_attempts = max_attempts

    def load(
        self,
        *,
        now: datetime | None = None,
        prune: bool = True,
    ) -> dict[str, Any]:
        raw, _sha = state_sync.read_json_file(
            self.path,
            branch=self.branch,
            remote_url=self.remote_url,
            max_attempts=self.max_attempts,
        )
        doc = _normalize_snapshots(raw, self.channel, retention_days=self.retention_days)
        if prune:
            prune_snapshots(doc, retention_days=self.retention_days, now=now)
        return doc

    def record(
        self,
        date_key: str,
        snapshot_data: dict[str, Any],
        *,
        video_id: str | None = None,
        message: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically record a daily snapshot and trim to rolling ``retention_days``."""
        parsed_day = _parse_iso_date(date_key)
        if parsed_day is None:
            raise ValueError(f"Snapshot date_key must be YYYY-MM-DD, got {date_key!r}")
        if not isinstance(snapshot_data, dict):
            raise ValueError("snapshot_data must be a JSON object")

        day_str = parsed_day.isoformat()
        ref_utc = _utc_now(now)
        timestamp = ref_utc.isoformat(timespec="seconds")
        commit_message = message or f"Record daily snapshot for {self.channel} {day_str}"

        def _updater(current: Any) -> dict[str, Any]:
            doc = _normalize_snapshots(current, self.channel, retention_days=self.retention_days)
            doc["snapshots"][day_str] = {
                "date_toronto": day_str,
                "recorded_at": timestamp,
                "video_id": video_id,
                "data": snapshot_data,
            }
            prune_ref = now if now is not None else datetime(
                parsed_day.year, parsed_day.month, parsed_day.day, 23, 59, 59, tzinfo=TORONTO_TZ
            )
            prune_snapshots(doc, retention_days=self.retention_days, now=prune_ref)
            doc["updated_at"] = timestamp
            return doc

        updated, _sha = state_sync.update_json_file(
            self.path,
            _updater,
            commit_message,
            branch=self.branch,
            default=lambda: _empty_snapshots(self.channel, retention_days=self.retention_days),
            remote_url=self.remote_url,
            max_attempts=self.max_attempts,
        )
        return updated


def load_recent_snapshots_safe(
    channel: str,
    *,
    local_path: Path | str | None = None,
    branch: str | None = None,
    remote_url: str | None = None,
    now: datetime | None = None,
    allow_remote: bool | None = None,
) -> dict[str, Any]:
    """Read ``snapshots/<channel>.json`` safely, returning ``{}`` when absent or offline."""
    slug = state_sync.validate_channel_slug(channel)
    if local_path is not None:
        path = Path(local_path)
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            doc = _normalize_snapshots(raw, slug)
            prune_snapshots(doc, now=now)
            return dict(doc["snapshots"])
        except Exception:
            return {}

    if os.environ.get("DISABLE_REMOTE_SNAPSHOTS", "").strip().lower() in {"1", "true", "yes"}:
        return {}

    should_fetch_remote = (
        bool(allow_remote)
        if allow_remote is not None
        else bool(
            remote_url
            or os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"
            or os.environ.get("GH_TOKEN", "").strip()
            or os.environ.get("GITHUB_TOKEN", "").strip()
        )
    )
    if not should_fetch_remote:
        return {}

    try:
        doc = SnapshotStore(slug, branch=branch, remote_url=remote_url).load(now=now)
        return dict(doc.get("snapshots") or {})
    except Exception:
        return {}


def music_privacy() -> str:
    mode = os.environ.get("YOUTUBE_PRIVACY_STATUS", "public").strip().lower()
    if mode not in {"public", "private", "unlisted"}:
        raise ValueError(f"Invalid music publication mode {mode!r}")
    return mode


def _music_name(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip() or "/" in value or "\\" in value:
        return None
    return value


def last_published_music_track(
    channel: str, market_date: str, *, privacy: str = "public",
    snapshots: dict[str, Any] | None = None,
) -> str | None:
    """Find the latest earlier, same-mode, receipt-bound track.

    Remote snapshots are public-only. A private caller can supply its own
    trusted separate snapshot data; never read the public state as private
    history. Missing/legacy entries without recorded track are ignored.
    """
    slug = state_sync.validate_channel_slug(channel)
    day = _parse_iso_date(market_date)
    if day is None:
        raise ValueError("Invalid music snapshot market_date")
    if snapshots is None:
        if privacy != "public":
            return None
        snapshots = load_recent_snapshots_safe(slug)
    for key, record in sorted(snapshots.items(), reverse=True):
        prior = _parse_iso_date(key)
        if prior is None or prior >= day or not isinstance(record, dict) or not record.get("video_id"):
            continue
        payload = record.get("data")
        if not isinstance(payload, dict) or payload.get("music_privacy") != privacy:
            continue
        track = _music_name(payload.get("music_track"))
        if track:
            return track
    return None


def stage_rendered_music(
    path: Path | str, *, channel: str, market_date: str,
    music_track: str, privacy: str = "public",
) -> None:
    """Bind actual encoder-selected BGM to the pending snapshot, before upload.

    Demo/no-history renders may have no pending snapshot; never create one in
    that case. Never mutate remote data from the renderer.
    """
    dest = Path(path)
    if not dest.is_file():
        return
    payload = json.loads(dest.read_text(encoding="utf-8"))
    if payload.get("channel") != state_sync.validate_channel_slug(channel) or payload.get("market_date") != market_date:
        raise ValueError("Rendered music does not match the pending snapshot channel/date")
    snapshot = payload.get("snapshot")
    track = _music_name(music_track)
    if not isinstance(snapshot, dict) or track is None or privacy not in {"public", "private", "unlisted"}:
        raise ValueError("Invalid rendered music snapshot binding")
    snapshot.update(music_track=track, music_privacy=privacy)
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(dest)


# ---------------------------------------------------------------------------
# Two-stage commit helpers (Stage 1: local staging, Stage 2: receipt-verified commit)
# ---------------------------------------------------------------------------

def pending_payload_digests(
    *, history_path: Path | str | None = None, snapshot_path: Path | str | None = None,
) -> dict[str, str]:
    """Hash exact Stage-1 files; a regenerated same-date payload is not the original."""
    digests = {}
    for name, path in (("history", history_path), ("snapshot", snapshot_path)):
        if path is not None:
            digests[name] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return digests


def build_upload_receipt(
    *,
    channel: str,
    video_id: str,
    date_toronto: str | None = None,
    uploaded_at: str | None = None,
    market_date: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a standard ``upload_receipt.json`` payload."""
    slug = state_sync.validate_channel_slug(channel)
    vid = str(video_id or "").strip()
    if not vid:
        raise ValueError("video_id must be non-empty for upload_receipt.json")
    now_utc = _utc_now()
    resolved_uploaded_at = (uploaded_at or now_utc.isoformat(timespec="seconds")).strip()
    resolved_date = (date_toronto or toronto_date_str(now_utc)).strip()
    if _parse_iso_date(resolved_date) is None:
        raise ValueError(f"Invalid date_toronto for upload_receipt.json: {resolved_date!r}")
    receipt: dict[str, Any] = dict(extra or {})
    receipt.update(
        {
            "channel": slug,
            "state_channel": slug,
            "video_id": vid,
            "date_toronto": resolved_date,
            "uploaded_at": resolved_uploaded_at,
            "status": "confirmed",
        }
    )
    if market_date:
        receipt["market_date"] = str(market_date).strip()
    return receipt


def validate_upload_receipt(
    receipt_or_path: Path | str | dict[str, Any],
    *,
    expected_channel: str,
    expected_date: str | None = None,
) -> dict[str, Any]:
    """Fail-closed validation for ``upload_receipt.json`` before committing remote state."""
    expected_slug = state_sync.validate_channel_slug(expected_channel)
    if isinstance(receipt_or_path, (Path, str)):
        path = Path(receipt_or_path)
        if not path.is_file():
            raise FileNotFoundError(
                f"Upload receipt not found at {path}; refusing to commit remote history/snapshots."
            )
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in upload receipt {path}: {exc}") from exc
    else:
        receipt = receipt_or_path

    if not isinstance(receipt, dict):
        raise ValueError("Upload receipt must be a JSON object")

    status = str(receipt.get("status", "")).strip().lower()
    if status != "confirmed":
        raise ValueError(f"Upload receipt status is not 'confirmed': {status!r}")

    video_id = receipt.get("video_id")
    video_id = video_id.strip() if isinstance(video_id, str) else ""
    if not video_id:
        raise ValueError("Upload receipt is missing non-empty 'video_id'")

    rec_channel = str(receipt.get("channel") or "").strip()
    if rec_channel != expected_slug or receipt.get("state_channel", expected_slug) != expected_slug:
        raise ValueError(
            f"Upload receipt channel mismatch: expected {expected_slug!r}, got {rec_channel!r}"
        )

    raw_date = str(receipt.get("date_toronto") or "").strip()
    parsed_date = _parse_iso_date(raw_date)
    if parsed_date is None or parsed_date.isoformat() != raw_date:
        raise ValueError(f"Upload receipt is missing valid 'date_toronto': {raw_date!r}")

    uploaded_at = str(receipt.get("uploaded_at") or "").strip()
    try:
        stamp = datetime.fromisoformat(uploaded_at)
    except ValueError as exc:
        raise ValueError("Invalid uploaded_at in upload receipt") from exc
    if stamp.tzinfo is None or toronto_date(stamp) != parsed_date:
        raise ValueError("Upload timestamp must match date_toronto and include a timezone")

    if expected_date:
        exp_clean = str(expected_date).strip()
        receipt_market_date = str(receipt.get("market_date") or "").strip()
        if receipt_market_date:
            if receipt_market_date != exp_clean:
                raise ValueError(
                    f"Upload receipt market_date mismatch: expected {exp_clean!r}, got {receipt_market_date!r}"
                )
        elif parsed_date.isoformat() != exp_clean:
            raise ValueError(
                f"Upload receipt date_toronto mismatch: expected {exp_clean!r}, got {parsed_date.isoformat()!r}"
            )

    return {
        **receipt,
        "channel": expected_slug,
        "state_channel": expected_slug,
        "video_id": video_id,
        "date_toronto": parsed_date.isoformat(),
        "uploaded_at": uploaded_at,
        "status": "confirmed",
    }


def stage_pending_history(
    path: Path | str,
    *,
    channel: str,
    item_ids: Iterable[str],
    meta: dict[str, Any] | None = None,
    meta_by_id: dict[str, dict[str, Any]] | None = None,
    permanent: bool = False,
    ttl_days: int | float | None = None,
    market_date: str | None = None,
    message: str | None = None,
) -> Path:
    """Stage Stage-1 history writes locally without touching remote ``upload-state``."""
    slug = state_sync.validate_channel_slug(channel)
    if ttl_days is not None and ttl_days < 0:
        raise ValueError(f"ttl_days must be non-negative or None, got {ttl_days!r}")
    normalized_ids: list[str] = []
    for raw_id in item_ids:
        cleaned = str(raw_id).strip()
        if cleaned and cleaned not in normalized_ids:
            normalized_ids.append(cleaned)

    payload: dict[str, Any] = {
        "version": SCHEMA_VERSION,
        "channel": slug,
        "market_date": str(market_date).strip() if market_date else toronto_date_str(),
        "ttl_days": ttl_days,
        "permanent": bool(permanent),
        "item_ids": normalized_ids,
        "meta": dict(meta) if meta else None,
        "meta_by_id": dict(meta_by_id) if meta_by_id else None,
        "message": message,
        "staged_at": _utc_now().isoformat(timespec="seconds"),
    }
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dest


def stage_pending_snapshot(
    path: Path | str,
    *,
    channel: str,
    snapshot: dict[str, Any],
    market_date: str | None = None,
    retention_days: int = SNAPSHOT_RETENTION_DAYS,
    message: str | None = None,
) -> Path:
    """Stage Stage-1 daily compact snapshot locally without touching remote ``upload-state``."""
    slug = state_sync.validate_channel_slug(channel)
    if not isinstance(snapshot, dict):
        raise ValueError("Pending snapshot must be a JSON object")
    if int(retention_days) <= 0:
        raise ValueError(f"retention_days must be positive, got {retention_days!r}")

    payload: dict[str, Any] = {
        "version": SCHEMA_VERSION,
        "channel": slug,
        "market_date": str(market_date).strip() if market_date else toronto_date_str(),
        "retention_days": int(retention_days),
        "snapshot": snapshot,
        "message": message,
        "staged_at": _utc_now().isoformat(timespec="seconds"),
    }
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dest


def _commit_local_history_file(
    history_file: Path,
    channel: str,
    pending: dict[str, Any],
    *,
    date_toronto: str,
    now: datetime,
) -> dict[str, Any]:
    raw = json.loads(history_file.read_text(encoding="utf-8")) if history_file.is_file() else None
    doc = _normalize_history(raw, channel)
    ttl_days = pending.get("ttl_days")
    if ttl_days is not None:
        prune_entries(doc, ttl_days=ttl_days, now=now)
    timestamp = _utc_now(now).isoformat(timespec="seconds")
    base_meta = pending.get("meta") if isinstance(pending.get("meta"), dict) else {}
    meta_by_id = pending.get("meta_by_id") if isinstance(pending.get("meta_by_id"), dict) else {}
    permanent = bool(pending.get("permanent", False))
    for item_id in pending.get("item_ids") or []:
        entry: dict[str, Any] = {"recorded_at": timestamp, "date_toronto": date_toronto}
        if permanent:
            entry["permanent"] = True
        merged_meta = dict(base_meta)
        if item_id in meta_by_id and isinstance(meta_by_id[item_id], dict):
            merged_meta.update(meta_by_id[item_id])
        if merged_meta:
            entry["meta"] = merged_meta
        doc["entries"][str(item_id)] = entry
    doc["updated_at"] = timestamp
    history_file.parent.mkdir(parents=True, exist_ok=True)
    history_file.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return doc


def _commit_local_snapshot_file(
    snapshot_file: Path,
    channel: str,
    date_key: str,
    snapshot_data: dict[str, Any],
    *,
    video_id: str,
    retention_days: int,
    now: datetime,
) -> dict[str, Any]:
    raw = json.loads(snapshot_file.read_text(encoding="utf-8")) if snapshot_file.is_file() else None
    doc = _normalize_snapshots(raw, channel, retention_days=retention_days)
    timestamp = _utc_now(now).isoformat(timespec="seconds")
    doc["snapshots"][date_key] = {
        "date_toronto": date_key,
        "recorded_at": timestamp,
        "video_id": video_id,
        "data": snapshot_data,
    }
    prune_snapshots(doc, retention_days=retention_days, now=now)
    doc["updated_at"] = timestamp
    snapshot_file.parent.mkdir(parents=True, exist_ok=True)
    snapshot_file.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return doc


def commit_after_upload(
    channel: str,
    *,
    receipt_path: Path | str,
    pending_history_path: Path | str | None = None,
    pending_snapshot_path: Path | str | None = None,
    branch: str | None = None,
    remote_url: str | None = None,
    history_file: Path | str | None = None,
    snapshot_file: Path | str | None = None,
    dry_run: bool = False,
    recover_confirmed: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Stage 2: validate ``upload_receipt.json`` and commit staged history & snapshot."""
    slug = state_sync.validate_channel_slug(channel)
    receipt = validate_upload_receipt(receipt_path, expected_channel=slug)
    outcome = receipt.get("delivery_outcome")
    if outcome not in {None, "newly_uploaded", "already_confirmed"}:
        raise ValueError("Unexpected upload receipt delivery_outcome")
    if outcome == "already_confirmed" and not recover_confirmed:
        # This run did not publish its newly selected/rendered content. Do not
        # let an old confirmed video ID commit a different topic or snapshot.
        return {
            "channel": slug, "video_id": receipt["video_id"],
            "date_toronto": receipt["date_toronto"], "dry_run": dry_run,
            "delivery_outcome": outcome, "history_committed": False,
            "snapshot_committed": False, "history_items": [], "snapshot_date": None,
        }
    if recover_confirmed and outcome != "already_confirmed":
        raise ValueError("Recovery requires an already_confirmed receipt from the ledger")
    if outcome is not None:
        bound = receipt.get("pending_sha256")
        if not isinstance(bound, dict):
            raise ValueError("Receipt has no upload-bound staging digests; cannot recover automatically")
        if bound != pending_payload_digests(history_path=pending_history_path, snapshot_path=pending_snapshot_path):
            raise ValueError("Pending files do not match the exact files bound to the confirmed upload")

    ref_utc = _utc_now(now)
    history_committed = False
    snapshot_committed = False
    committed_history_items: list[str] = []
    committed_snapshot_date: str | None = None

    pending_history: dict[str, Any] | None = None
    if pending_history_path is not None:
        hp = Path(pending_history_path)
        if hp.is_file():
            loaded_h = json.loads(hp.read_text(encoding="utf-8"))
            if not isinstance(loaded_h, dict):
                raise ValueError(f"Invalid pending history payload at {hp}")
            if str(loaded_h.get("channel") or "").strip() != slug:
                raise ValueError(
                    f"Pending history channel mismatch: expected {slug!r}, got {loaded_h.get('channel')!r}"
                )
            if loaded_h.get("market_date"):
                validate_upload_receipt(
                    receipt, expected_channel=slug, expected_date=str(loaded_h["market_date"])
                )
            pending_history = loaded_h

    pending_snapshot: dict[str, Any] | None = None
    if pending_snapshot_path is not None:
        sp = Path(pending_snapshot_path)
        if sp.is_file():
            loaded_s = json.loads(sp.read_text(encoding="utf-8"))
            if not isinstance(loaded_s, dict):
                raise ValueError(f"Invalid pending snapshot payload at {sp}")
            if str(loaded_s.get("channel") or "").strip() != slug:
                raise ValueError(
                    f"Pending snapshot channel mismatch: expected {slug!r}, got {loaded_s.get('channel')!r}"
                )
            if loaded_s.get("market_date"):
                validate_upload_receipt(
                    receipt, expected_channel=slug, expected_date=str(loaded_s["market_date"])
                )
            pending_snapshot = loaded_s

    if pending_history_path is not None and pending_history is None:
        raise FileNotFoundError(pending_history_path)
    if pending_snapshot_path is not None and pending_snapshot is None:
        raise FileNotFoundError(pending_snapshot_path)
    if pending_snapshot is not None and not isinstance(pending_snapshot.get("snapshot"), dict):
        raise ValueError("Invalid staged snapshot")
    # Public upload-state is never the destination for private/unlisted test
    # uploads. Keep the upload ledger receipt for dedup, but not topic or BGM state.
    privacy = receipt.get("privacy") or receipt.get("mode")
    if privacy in {"private", "unlisted"}:
        return {
            "channel": slug, "video_id": receipt["video_id"],
            "date_toronto": receipt["date_toronto"], "dry_run": dry_run,
            "delivery_outcome": outcome, "history_committed": False,
            "snapshot_committed": False, "history_items": [], "snapshot_date": None,
        }
    if pending_snapshot is not None and "music_track" in pending_snapshot["snapshot"]:
        snap = pending_snapshot["snapshot"]
        if (outcome not in {"newly_uploaded", "already_confirmed"} or privacy != "public"
                or snap.get("music_privacy") != privacy or _music_name(snap["music_track"]) is None):
            raise ValueError("Rendered music requires a matching public upload-bound receipt")
    if pending_history is not None and not isinstance(pending_history.get("item_ids"), list):
        raise ValueError("Invalid staged history")
    if dry_run:
        return {
            "channel": slug,
            "video_id": receipt["video_id"],
            "date_toronto": receipt["date_toronto"],
            "dry_run": True,
            "history_committed": False,
            "snapshot_committed": False,
            "pending_history_items": list((pending_history or {}).get("item_ids") or []),
            "pending_snapshot_date": (pending_snapshot or {}).get("market_date"),
        }

    if history_file is not None or snapshot_file is not None:
        if (pending_history and history_file is None) or (pending_snapshot and snapshot_file is None):
            raise ValueError("Local commits require a local destination for every staged file")

    if pending_history is not None:
        item_ids = [str(x).strip() for x in (pending_history.get("item_ids") or []) if str(x).strip()]
        if item_ids:
            day_for_entry = str(pending_history.get("market_date") or receipt["date_toronto"])
            if history_file is not None:
                _commit_local_history_file(
                    Path(history_file),
                    slug,
                    pending_history,
                    date_toronto=day_for_entry,
                    now=ref_utc,
                )
            else:
                store = HistoryStore(
                    slug,
                    branch=branch,
                    ttl_days=pending_history.get("ttl_days"),
                    remote_url=remote_url,
                )
                store.record(
                    item_ids,
                    meta=pending_history.get("meta"),
                    meta_by_id=pending_history.get("meta_by_id"),
                    permanent=bool(pending_history.get("permanent", False)),
                    message=pending_history.get("message"),
                    now=ref_utc,
                    date_toronto=day_for_entry,
                )
            history_committed = True
            committed_history_items = item_ids

    if pending_snapshot is not None:
        snap_data = pending_snapshot.get("snapshot")
        if isinstance(snap_data, dict):
            date_key = str(pending_snapshot.get("market_date") or receipt["date_toronto"]).strip()
            retention = int(pending_snapshot.get("retention_days") or SNAPSHOT_RETENTION_DAYS)
            if snapshot_file is not None:
                _commit_local_snapshot_file(
                    Path(snapshot_file),
                    slug,
                    date_key,
                    snap_data,
                    video_id=receipt["video_id"],
                    retention_days=retention,
                    now=ref_utc,
                )
            else:
                snap_store = SnapshotStore(
                    slug,
                    branch=branch,
                    retention_days=retention,
                    remote_url=remote_url,
                )
                snap_store.record(
                    date_key,
                    snap_data,
                    video_id=receipt["video_id"],
                    message=pending_snapshot.get("message"),
                    now=ref_utc,
                )
            snapshot_committed = True
            committed_snapshot_date = date_key

    return {
        "channel": slug,
        "video_id": receipt["video_id"],
        "date_toronto": receipt["date_toronto"],
        "dry_run": False,
        "history_committed": history_committed,
        "history_items": committed_history_items,
        "snapshot_committed": snapshot_committed,
        "snapshot_date": committed_snapshot_date,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Two-stage upload-state history & 14-day snapshot committer."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    commit_p = sub.add_parser(
        "commit",
        help="Validate upload_receipt.json and commit pending history/snapshot to upload-state.",
    )
    commit_p.add_argument("--channel", required=True, help="Channel slug.")
    commit_p.add_argument("--receipt", required=True, help="Path to upload_receipt.json.")
    commit_p.add_argument("--pending-history", default="", help="Optional path to pending_history.json.")
    commit_p.add_argument("--pending-snapshot", default="", help="Optional path to pending_snapshot.json.")
    commit_p.add_argument("--branch", default=None, help="Target state branch (default: upload-state).")
    commit_p.add_argument("--history-file", default="", help="Optional local history JSON file (offline mode).")
    commit_p.add_argument("--snapshot-file", default="", help="Optional local snapshot JSON file (offline mode).")
    commit_p.add_argument("--dry-run", action="store_true", help="Validate receipt & staged files without writing.")
    commit_p.add_argument("--recover-confirmed", action="store_true",
                          help="Explicitly replay the byte-identical staged files for an already confirmed upload.")

    args = parser.parse_args(argv)
    if args.command == "commit":
        summary = commit_after_upload(
            args.channel,
            receipt_path=Path(args.receipt),
            pending_history_path=Path(args.pending_history) if args.pending_history.strip() else None,
            pending_snapshot_path=Path(args.pending_snapshot) if args.pending_snapshot.strip() else None,
            branch=args.branch,
            history_file=Path(args.history_file) if args.history_file.strip() else None,
            snapshot_file=Path(args.snapshot_file) if args.snapshot_file.strip() else None,
            dry_run=bool(args.dry_run),
            recover_confirmed=bool(args.recover_confirmed),
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
