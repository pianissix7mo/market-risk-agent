"""Concurrency-safe Git synchronization for the shared upload-state branch.

Each channel writes exclusively to its own path (``state/<channel>.json`` or
``history/<channel>.json``) inside an isolated temporary Git repository and
pushes using a bounded fetch -> rebase -> push retry loop with jittered backoff.
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable


DEFAULT_STATE_BRANCH = "upload-state"
MAX_PUSH_ATTEMPTS = 5
RETRY_SLEEP_MIN = 1.0
RETRY_SLEEP_MAX = 3.5
GIT_BOT_NAME = "github-actions[bot]"
GIT_BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
GIT_TIMEOUT_SECONDS = 60

_CHANNEL_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_INHERITED_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


class StateSyncError(RuntimeError):
    """Fail-closed error raised when syncing with the upload-state branch fails."""


def validate_channel_slug(channel: str) -> str:
    slug = (channel or "").strip()
    if not _CHANNEL_SLUG_RE.fullmatch(slug):
        raise ValueError(f"Invalid channel name for upload-state path: {channel!r}")
    return slug


def normalize_relpath(rel_path: str) -> str:
    raw = (rel_path or "").strip()
    if not raw or raw.startswith("/") or "\\" in raw:
        raise ValueError(f"Invalid relative path for upload-state branch: {rel_path!r}")
    parts = PurePosixPath(raw).parts
    if not parts or any(part in {"", ".", "..", ".git"} for part in parts):
        raise ValueError(f"Invalid relative path for upload-state branch: {rel_path!r}")
    return "/".join(parts)


def resolve_state_branch(branch: str | None = None) -> str:
    raw = branch if branch is not None else os.environ.get("UPLOAD_STATE_BRANCH", "")
    resolved = raw.strip()
    return resolved or DEFAULT_STATE_BRANCH


def _format_git_output(proc: subprocess.CompletedProcess[str]) -> str:
    parts = [text.strip() for text in (proc.stderr, proc.stdout) if text and text.strip()]
    return " | ".join(parts) or f"exit code {proc.returncode}"


def is_missing_remote_ref_error(stderr: str, stdout: str = "") -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    return (
        "couldn't find remote ref" in combined
        or "could not find remote ref" in combined
        or "remote ref does not exist" in combined
    )


def is_non_fast_forward_error(stderr: str, stdout: str = "") -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    markers = (
        "non-fast-forward",
        "[rejected]",
        "fetch first",
        "updates were rejected",
        "tip of your current branch is behind",
        "cannot lock ref",
        "reference already exists",
    )
    return any(marker in combined for marker in markers)


def is_missing_git_object_error(stderr: str, stdout: str = "") -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    markers = (
        "does not exist in",
        "exists on disk, but not in",
        "path '",
        "invalid object name",
        "not a valid object name",
    )
    return any(marker in combined for marker in markers)


def resolve_remote_and_auth(remote_url: str | None = None) -> tuple[str, dict[str, str]]:
    """Resolve the origin remote URL and build an isolated Git subprocess env."""
    server_url = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").strip().rstrip("/")
    if remote_url is not None and remote_url.strip():
        url = remote_url.strip()
    else:
        repo = os.environ.get("GITHUB_REPOSITORY", "").strip().strip("/")
        if repo:
            url = f"{server_url}/{repo}.git"
        else:
            probe = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                text=True,
                capture_output=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=False,
            )
            if probe.returncode != 0 or not probe.stdout.strip():
                raise StateSyncError(
                    "Missing GITHUB_REPOSITORY and unable to resolve local git origin remote."
                )
            url = probe.stdout.strip()

    env = os.environ.copy()
    for var in _INHERITED_GIT_ENV_VARS:
        env.pop(var, None)
    env["GIT_TERMINAL_PROMPT"] = "0"

    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token and url.startswith(f"{server_url}/"):
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = f"http.{server_url}/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"

    return url, env


def _run_git(
    args: list[str],
    repo_dir: Path,
    *,
    env: dict[str, str] | None = None,
    timeout: int = GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _require_git(
    args: list[str],
    repo_dir: Path,
    *,
    env: dict[str, str] | None = None,
    context: str | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = _run_git(args, repo_dir, env=env)
    if proc.returncode != 0:
        label = context or f"git {' '.join(args)}"
        raise StateSyncError(f"{label} failed: {_format_git_output(proc)}")
    return proc


def _init_temp_repo(repo_dir: Path, remote_url: str, *, env: dict[str, str] | None = None) -> None:
    _require_git(["init"], repo_dir, env=env)
    _require_git(["remote", "add", "origin", remote_url], repo_dir, env=env)
    _require_git(["config", "user.name", GIT_BOT_NAME], repo_dir, env=env)
    _require_git(["config", "user.email", GIT_BOT_EMAIL], repo_dir, env=env)


def _has_incomplete_rebase_state(repo_dir: Path) -> bool:
    git_dir = repo_dir / ".git"
    return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()


def push_with_rebase_retry(
    repo_dir: Path,
    branch: str,
    *,
    env: dict[str, str] | None = None,
    max_attempts: int = MAX_PUSH_ATTEMPTS,
    sleep_min: float = RETRY_SLEEP_MIN,
    sleep_max: float = RETRY_SLEEP_MAX,
) -> None:
    """Push HEAD to ``branch`` using up to 5 fetch -> rebase -> push attempts.

    Retries with random jittered sleep in ``[sleep_min, sleep_max]`` only on
    non-fast-forward rejections. Any rebase failure or unexpected rebase state
    runs ``git rebase --abort`` and fails closed with ``StateSyncError``.
    """
    attempts = max(1, int(max_attempts))
    if sleep_min < 0 or sleep_max < sleep_min:
        raise ValueError(f"Invalid retry sleep range: [{sleep_min}, {sleep_max}]")

    last_error = ""
    for attempt in range(1, attempts + 1):
        fetch_proc = _run_git(["fetch", "origin", branch], repo_dir, env=env)
        if fetch_proc.returncode == 0:
            rebase_proc = _run_git(["rebase", f"origin/{branch}"], repo_dir, env=env)
            if rebase_proc.returncode != 0 or _has_incomplete_rebase_state(repo_dir):
                abort_proc = _run_git(["rebase", "--abort"], repo_dir, env=env)
                abort_note = (
                    "git rebase --abort succeeded"
                    if abort_proc.returncode == 0
                    else f"git rebase --abort exited {abort_proc.returncode}: {_format_git_output(abort_proc)}"
                )
                raise StateSyncError(
                    f"Rebase onto origin/{branch} failed on attempt {attempt}/{attempts}; "
                    f"failing closed ({abort_note}): {_format_git_output(rebase_proc)}"
                )
        elif is_missing_remote_ref_error(fetch_proc.stderr, fetch_proc.stdout):
            # Remote branch does not exist yet; proceed directly to bootstrap push.
            pass
        else:
            raise StateSyncError(
                f"git fetch origin {branch} failed on attempt {attempt}/{attempts}: "
                f"{_format_git_output(fetch_proc)}"
            )

        push_proc = _run_git(["push", "origin", f"HEAD:{branch}"], repo_dir, env=env)
        if push_proc.returncode == 0:
            return

        output = _format_git_output(push_proc)
        if not is_non_fast_forward_error(push_proc.stderr, push_proc.stdout):
            raise StateSyncError(
                f"git push origin HEAD:{branch} failed with non-retryable error "
                f"on attempt {attempt}/{attempts}: {output}"
            )

        last_error = output
        if attempt < attempts:
            delay = random.uniform(sleep_min, sleep_max)
            print(
                f"Push to {branch} rejected (non-fast-forward) on attempt {attempt}/{attempts}; "
                f"retrying in {delay:.2f}s...",
                file=sys.stderr,
            )
            time.sleep(delay)

    raise StateSyncError(
        f"git push origin HEAD:{branch} rejected (non-fast-forward) after {attempts} attempts: "
        f"{last_error}"
    )


def _serialize_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _read_git_json_blob(
    repo_dir: Path,
    ref: str,
    rel_path: str,
    *,
    env: dict[str, str] | None = None,
) -> tuple[Any | None, str | None]:
    show_proc = _run_git(["show", f"{ref}:{rel_path}"], repo_dir, env=env)
    if show_proc.returncode != 0:
        if is_missing_git_object_error(show_proc.stderr, show_proc.stdout):
            return None, None
        raise StateSyncError(
            f"Unable to read {rel_path} from {ref}: {_format_git_output(show_proc)}"
        )
    try:
        parsed = json.loads(show_proc.stdout)
    except json.JSONDecodeError as exc:
        raise StateSyncError(f"Invalid JSON in {ref}:{rel_path}: {exc}") from exc

    rev_proc = _run_git(["rev-parse", f"{ref}:{rel_path}"], repo_dir, env=env)
    blob_sha = rev_proc.stdout.strip() if rev_proc.returncode == 0 else None
    return parsed, blob_sha or None


def read_json_file(
    rel_path: str,
    *,
    branch: str | None = None,
    fallback_rel_path: str | None = None,
    remote_url: str | None = None,
) -> tuple[Any | None, str | None]:
    """Read a JSON file from ``branch`` without modifying the active working tree.

    If ``rel_path`` is absent and ``fallback_rel_path`` is present (for example
    the legacy root ``upload_state.json``), returns ``(fallback_data, None)`` so
    a subsequent write creates ``rel_path`` without touching the legacy file.
    """
    target_path = normalize_relpath(rel_path)
    fallback_path = normalize_relpath(fallback_rel_path) if fallback_rel_path else None
    resolved_branch = resolve_state_branch(branch)
    url, env = resolve_remote_and_auth(remote_url)

    with tempfile.TemporaryDirectory(prefix="state-sync-read-") as tmp_dir:
        repo_dir = Path(tmp_dir)
        _init_temp_repo(repo_dir, url, env=env)
        fetch_proc = _run_git(["fetch", "--depth=1", "origin", resolved_branch], repo_dir, env=env)
        if fetch_proc.returncode != 0:
            if is_missing_remote_ref_error(fetch_proc.stderr, fetch_proc.stdout):
                return None, None
            raise StateSyncError(
                f"git fetch origin {resolved_branch} failed: {_format_git_output(fetch_proc)}"
            )

        data, blob_sha = _read_git_json_blob(repo_dir, "FETCH_HEAD", target_path, env=env)
        if data is not None:
            return data, blob_sha

        if fallback_path:
            fallback_data, _legacy_sha = _read_git_json_blob(
                repo_dir, "FETCH_HEAD", fallback_path, env=env
            )
            if fallback_data is not None:
                return fallback_data, None

        return None, None


def _stage_and_commit_single_path(
    repo_dir: Path,
    rel_path: str,
    payload: Any,
    message: str,
    *,
    env: dict[str, str] | None = None,
) -> bool:
    """Write ``payload`` to ``rel_path``, verify strict single-path staging, and commit.

    Returns True if a new commit was created, or False if the file was unchanged.
    """
    dest = repo_dir / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(_serialize_json(payload), encoding="utf-8")

    _require_git(["add", "--", rel_path], repo_dir, env=env)
    staged_proc = _require_git(["diff", "--cached", "--name-only"], repo_dir, env=env)
    staged_files = [line.strip() for line in staged_proc.stdout.splitlines() if line.strip()]
    if not staged_files:
        return False
    if staged_files != [rel_path]:
        raise StateSyncError(
            f"Refusing commit that modifies unexpected paths {staged_files!r}; "
            f"expected only [{rel_path!r}]."
        )

    _require_git(["commit", "-m", message], repo_dir, env=env)
    return True


def write_json_file(
    rel_path: str,
    payload: Any,
    message: str,
    *,
    branch: str | None = None,
    remote_url: str | None = None,
    max_attempts: int = MAX_PUSH_ATTEMPTS,
    sleep_min: float = RETRY_SLEEP_MIN,
    sleep_max: float = RETRY_SLEEP_MAX,
) -> str:
    """Commit ONLY ``rel_path`` onto ``branch`` and push with rebase retries."""
    target_path = normalize_relpath(rel_path)
    resolved_branch = resolve_state_branch(branch)
    url, env = resolve_remote_and_auth(remote_url)

    with tempfile.TemporaryDirectory(prefix="state-sync-write-") as tmp_dir:
        repo_dir = Path(tmp_dir)
        _init_temp_repo(repo_dir, url, env=env)

        fetch_proc = _run_git(["fetch", "origin", resolved_branch], repo_dir, env=env)
        if fetch_proc.returncode == 0:
            _require_git(
                ["checkout", "-B", resolved_branch, f"origin/{resolved_branch}"],
                repo_dir,
                env=env,
            )
        elif is_missing_remote_ref_error(fetch_proc.stderr, fetch_proc.stdout):
            _require_git(["checkout", "--orphan", resolved_branch], repo_dir, env=env)
        else:
            raise StateSyncError(
                f"git fetch origin {resolved_branch} failed: {_format_git_output(fetch_proc)}"
            )

        committed = _stage_and_commit_single_path(
            repo_dir, target_path, payload, message, env=env
        )
        if committed:
            push_with_rebase_retry(
                repo_dir,
                resolved_branch,
                env=env,
                max_attempts=max_attempts,
                sleep_min=sleep_min,
                sleep_max=sleep_max,
            )

        sha_proc = _require_git(["rev-parse", f"HEAD:{target_path}"], repo_dir, env=env)
        return sha_proc.stdout.strip()


def update_json_file(
    rel_path: str,
    updater: Callable[[Any], Any],
    message: str,
    *,
    branch: str | None = None,
    default: Any = None,
    fallback_rel_path: str | None = None,
    remote_url: str | None = None,
    max_attempts: int = MAX_PUSH_ATTEMPTS,
    sleep_min: float = RETRY_SLEEP_MIN,
    sleep_max: float = RETRY_SLEEP_MAX,
) -> tuple[Any, str]:
    """Read, transform, commit ONLY ``rel_path``, and push with rebase retries."""
    target_path = normalize_relpath(rel_path)
    fallback_path = normalize_relpath(fallback_rel_path) if fallback_rel_path else None
    resolved_branch = resolve_state_branch(branch)
    url, env = resolve_remote_and_auth(remote_url)

    with tempfile.TemporaryDirectory(prefix="state-sync-update-") as tmp_dir:
        repo_dir = Path(tmp_dir)
        _init_temp_repo(repo_dir, url, env=env)

        current: Any = None
        fetch_proc = _run_git(["fetch", "origin", resolved_branch], repo_dir, env=env)
        if fetch_proc.returncode == 0:
            _require_git(
                ["checkout", "-B", resolved_branch, f"origin/{resolved_branch}"],
                repo_dir,
                env=env,
            )
            file_path = repo_dir / target_path
            if file_path.is_file():
                try:
                    current = json.loads(file_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    raise StateSyncError(f"Invalid JSON in {target_path}: {exc}") from exc
            elif fallback_path and (repo_dir / fallback_path).is_file():
                try:
                    current = json.loads((repo_dir / fallback_path).read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    raise StateSyncError(f"Invalid JSON in {fallback_path}: {exc}") from exc
        elif is_missing_remote_ref_error(fetch_proc.stderr, fetch_proc.stdout):
            _require_git(["checkout", "--orphan", resolved_branch], repo_dir, env=env)
        else:
            raise StateSyncError(
                f"git fetch origin {resolved_branch} failed: {_format_git_output(fetch_proc)}"
            )

        if current is None:
            current = default() if callable(default) else default

        updated = updater(current)
        committed = _stage_and_commit_single_path(
            repo_dir, target_path, updated, message, env=env
        )
        if committed:
            push_with_rebase_retry(
                repo_dir,
                resolved_branch,
                env=env,
                max_attempts=max_attempts,
                sleep_min=sleep_min,
                sleep_max=sleep_max,
            )

        sha_proc = _require_git(["rev-parse", f"HEAD:{target_path}"], repo_dir, env=env)
        return updated, sha_proc.stdout.strip()
