"""Per-channel cross-day deduplication history stored on the upload-state branch.

Persists published item IDs under ``history/<channel>.json`` on the shared
``upload-state`` branch, supporting optional TTL pruning by days or permanent
retention, and reusing ``shared.state_sync``'s concurrency-safe Git rebase/push
retry mechanism.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, TypeVar

from shared import state_sync


T = TypeVar("T")
SCHEMA_VERSION = 1


def history_file_path(channel: str) -> str:
    slug = state_sync.validate_channel_slug(channel)
    return f"history/{slug}.json"


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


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


def prune_entries(
    data: dict[str, Any],
    *,
    ttl_days: int | float | None,
    now: datetime | None = None,
) -> int:
    """Remove non-permanent entries older than ``ttl_days`` from ``data['entries']``.

    When ``ttl_days`` is None, all entries are retained permanently and 0 is returned.
    """
    if ttl_days is None:
        return 0
    if ttl_days < 0:
        raise ValueError(f"ttl_days must be non-negative or None, got {ttl_days!r}")

    entries = data.setdefault("entries", {})
    if not isinstance(entries, dict):
        raise ValueError("History 'entries' must be a JSON object")

    cutoff = _utc_now(now) - timedelta(days=float(ttl_days))
    expired_keys: list[str] = []
    for item_id, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("permanent") is True:
            continue
        recorded_at = _parse_iso_utc(entry.get("recorded_at"))
        if recorded_at is not None and recorded_at < cutoff:
            expired_keys.append(item_id)

    for key in expired_keys:
        entries.pop(key, None)
    return len(expired_keys)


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
        )
        history = _normalize_history(raw, self.channel)
        if prune and self.ttl_days is not None:
            prune_entries(history, ttl_days=self.ttl_days, now=now)
        return history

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

        timestamp = _utc_now(now).isoformat(timespec="seconds")
        commit_message = (
            message
            or f"Record {len(normalized_ids)} history item(s) for {self.channel}"
        )

        def _updater(current: Any) -> dict[str, Any]:
            history = _normalize_history(current, self.channel)
            if self.ttl_days is not None:
                prune_entries(history, ttl_days=self.ttl_days, now=now)
            entries = history["entries"]
            for item_id in normalized_ids:
                entry: dict[str, Any] = {"recorded_at": timestamp}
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
