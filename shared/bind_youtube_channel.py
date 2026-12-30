#!/usr/bin/env python3
"""Local one-click YouTube OAuth binding helper for multi-channel GitHub Actions.

Runs a loopback OAuth 2.0 + PKCE flow in the local browser with ``prompt=consent select_account``
so multiple YouTube channels / Brand Accounts can be bound under one shared Google Cloud
OAuth Desktop Client (``YOUTUBE_CLIENT_ID`` / ``YOUTUBE_CLIENT_SECRET``).

After authorization:
1. Calls ``youtube.channels.list(part="id,snippet", mine=True)`` to display the channel title,
   handle, and Channel ID (``UC...``) for explicit human confirmation.
2. On confirmation, writes ``<PREFIX>_REFRESH_TOKEN`` via ``gh secret set`` (over stdin, never
   on argv or stdout) and ``<PREFIX>_CHANNEL_ID`` via ``gh variable set``.

Uses Python standard library only so it runs directly on macOS/Linux/Windows without extra pip installs.
"""
from __future__ import annotations

import argparse
import base64
from getpass import getpass
import hashlib
import html
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
import webbrowser


AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
CHANNELS_ENDPOINT = "https://www.googleapis.com/youtube/v3/channels?part=id,snippet&mine=true"
SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)

_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_GITHUB_REMOTE_RE = re.compile(
    r"(?:github\.com[:/])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$"
)


def derive_prefix(channel: str, *, prefix_override: str | None = None) -> str:
    """Convert a channel slug (e.g. ``tech-pol-odds``) to a GitHub env prefix (``TECH_POL_ODDS``)."""
    raw = (prefix_override if prefix_override is not None else channel).strip()
    normalized = re.sub(r"[^A-Za-z0-9]+", "_", raw).strip("_").upper()
    if not normalized or not _PREFIX_RE.fullmatch(normalized):
        raise ValueError(
            f"Invalid channel prefix derived from {raw!r}: must match ^[A-Z][A-Z0-9_]*$"
        )
    return normalized


def secret_and_var_names(channel: str, *, prefix_override: str | None = None) -> tuple[str, str, str]:
    """Return ``(prefix, refresh_token_secret_name, channel_id_var_name)``."""
    prefix = derive_prefix(channel, prefix_override=prefix_override)
    return prefix, f"{prefix}_REFRESH_TOKEN", f"{prefix}_CHANNEL_ID"


def load_client_credentials_from_file(path: Path) -> tuple[str, str]:
    """Parse ``client_id`` and ``client_secret`` from a Google OAuth client JSON file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"OAuth client JSON must be an object: {path}")
    container = data.get("installed") or data.get("web") or data
    if not isinstance(container, dict):
        raise ValueError(f"Unsupported OAuth client JSON structure in {path}")
    client_id = str(container.get("client_id") or "").strip()
    client_secret = str(container.get("client_secret") or "").strip()
    if not client_id or not client_secret:
        raise ValueError(f"Missing client_id or client_secret in {path}")
    return client_id, client_secret


def resolve_client_credentials(
    *,
    client_secrets_path: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    prompt_input: Callable[[str], str] = input,
    prompt_secret: Callable[[str], str] = getpass,
) -> tuple[str, str]:
    """Resolve Google OAuth Desktop client_id / client_secret from file, flags, env, or prompt."""
    if client_secrets_path:
        return load_client_credentials_from_file(Path(client_secrets_path).expanduser())

    cid = (client_id or os.environ.get("YOUTUBE_CLIENT_ID") or "").strip()
    csec = (client_secret or os.environ.get("YOUTUBE_CLIENT_SECRET") or "").strip()
    if not cid:
        cid = prompt_input("请输入共用的 YOUTUBE_CLIENT_ID: ").strip()
    if not csec:
        csec = prompt_secret("请输入共用的 YOUTUBE_CLIENT_SECRET (输入不回显): ").strip()
    if not cid or not csec:
        raise RuntimeError("YOUTUBE_CLIENT_ID 和 YOUTUBE_CLIENT_SECRET 均不能为空。")
    return cid, csec


def generate_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` using RFC 7636 S256."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_auth_url(
    client_id: str,
    redirect_uri: str,
    *,
    state: str,
    code_challenge: str,
) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent select_account",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_ENDPOINT}?{urlencode(params)}"


def exchange_code_for_tokens(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    timeout: float = 30.0,
) -> dict[str, Any]:
    form = urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    req = Request(
        TOKEN_ENDPOINT,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"OAuth token exchange failed (HTTP {exc.code}): {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"OAuth token exchange network error: {exc}") from exc

    access_token = str(payload.get("access_token") or "").strip()
    refresh_token = str(payload.get("refresh_token") or "").strip()
    if not access_token:
        raise RuntimeError("Google OAuth response missing access_token.")
    if not refresh_token:
        raise RuntimeError(
            "Google OAuth response missing refresh_token. "
            "请确保在授权弹窗中完整勾选权限，或先在 Google 账号安全页撤销旧授权后重试。"
        )
    return payload


def fetch_authenticated_channel(access_token: str, *, timeout: float = 30.0) -> dict[str, str]:
    """Call ``channels.list(part='id,snippet', mine=True)`` and require exactly one channel."""
    req = Request(
        CHANNELS_ENDPOINT,
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"YouTube channels.list failed (HTTP {exc.code}): {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"YouTube channels.list network error: {exc}") from exc

    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or len(items) != 1:
        count = len(items) if isinstance(items, list) else 0
        raise RuntimeError(
            f"Expected exactly 1 YouTube channel from channels.list(mine=True), got {count}. "
            "请确认授权时选择了正确的 YouTube 频道（或品牌账号）。"
        )

    item = items[0]
    channel_id = str(item.get("id") or "").strip()
    if not _CHANNEL_ID_RE.fullmatch(channel_id):
        raise RuntimeError(f"Unexpected YouTube Channel ID format: {channel_id!r}")
    snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
    return {
        "id": channel_id,
        "title": str(snippet.get("title") or "(无标题)").strip(),
        "custom_url": str(snippet.get("customUrl") or "").strip(),
    }


def wait_for_oauth_callback(
    *,
    client_id: str,
    port: int = 0,
    timeout_seconds: float = 300.0,
    open_browser: bool = True,
) -> tuple[str, str, str]:
    """Start local loopback server, open Google OAuth consent screen, and return (code, redirect_uri, verifier)."""
    verifier, challenge = generate_pkce_pair()
    expected_state = secrets.token_urlsafe(24)
    result: dict[str, str | None] = {"code": None, "error": None}
    done = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return

            qs = parse_qs(parsed.query)
            err = (qs.get("error") or [None])[0]
            state = (qs.get("state") or [None])[0]
            code = (qs.get("code") or [None])[0]

            if err:
                result["error"] = f"OAuth authorization error: {err}"
                status_code = 400
                body_html = (
                    "<h2>授权未完成</h2>"
                    f"<p>Google 返回错误：<code>{html.escape(err)}</code>。可以关闭此页面并返回终端。</p>"
                )
            elif state != expected_state:
                result["error"] = "OAuth state mismatch (possible CSRF or stale tab)."
                status_code = 400
                body_html = "<h2>状态校验失败</h2><p>请关闭此页面并在终端重新发起授权。</p>"
            elif not code:
                result["error"] = "Missing authorization code in callback."
                status_code = 400
                body_html = "<h2>缺少授权码</h2><p>请关闭此页面并重试。</p>"
            else:
                result["code"] = code
                status_code = 200
                body_html = (
                    "<h2>YouTube 授权成功</h2>"
                    "<p>已收到授权码，请切回终端核对频道名称与 Channel ID 并确认写入 GitHub。</p>"
                )

            page = (
                "<!doctype html><meta charset='utf-8'>"
                "<body style='font-family:sans-serif;max-width:520px;margin:64px auto;line-height:1.6'>"
                f"{body_html}</body>"
            ).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            done.set()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", port), CallbackHandler)
    actual_port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{actual_port}/callback"
    auth_url = build_auth_url(
        client_id,
        redirect_uri,
        state=expected_state,
        code_challenge=challenge,
    )

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        print("\n请在浏览器中选择要绑定的目标 YouTube 频道（或品牌账号）并完成授权：")
        print(f"  {auth_url}\n")
        if open_browser:
            webbrowser.open(auth_url)
        if not done.wait(timeout=timeout_seconds):
            raise TimeoutError(f"等待浏览器 OAuth 回调超时（>{int(timeout_seconds)}s）。")
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5.0)

    if result["error"]:
        raise RuntimeError(result["error"])
    if not result["code"]:
        raise RuntimeError("未获取到 OAuth 授权码。")
    return result["code"], redirect_uri, verifier


def resolve_github_repo(explicit_repo: str | None = None) -> str:
    """Resolve ``owner/repo`` from CLI arg, ``gh repo view``, or local git origin remote."""
    if explicit_repo and explicit_repo.strip():
        repo = explicit_repo.strip()
        if "/" not in repo:
            raise ValueError(f"Invalid --repo value (expected owner/repo): {repo!r}")
        return repo

    if shutil.which("gh"):
        proc = subprocess.run(
            ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0 and "/" in proc.stdout.strip():
            return proc.stdout.strip()

    git_proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        text=True,
        capture_output=True,
        check=False,
    )
    if git_proc.returncode == 0:
        match = _GITHUB_REMOTE_RE.search(git_proc.stdout.strip())
        if match:
            return match.group(1)

    raise RuntimeError("无法自动识别 GitHub 仓库，请通过 --repo owner/repo 显式指定。")


def ensure_gh_authenticated() -> None:
    """Fail fast before browser OAuth if ``gh`` CLI is missing or unauthenticated."""
    if not shutil.which("gh"):
        raise RuntimeError("未找到 gh CLI，请先安装 GitHub CLI (https://cli.github.com/) 并执行 gh auth login。")
    proc = subprocess.run(
        ["gh", "auth", "status"],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"gh CLI 尚未登录，请先执行 `gh auth login`。详情：{detail}")


def write_to_github(
    *,
    repo: str,
    secret_name: str,
    refresh_token: str,
    var_name: str,
    channel_id: str,
    shared_client: tuple[str, str] | None = None,
) -> None:
    """Write secret(s) via stdin (never argv) and channel ID variable using ``gh`` CLI."""
    secrets_to_write: list[tuple[str, str]] = []
    if shared_client is not None:
        cid, csec = shared_client
        secrets_to_write.append(("YOUTUBE_CLIENT_ID", cid))
        secrets_to_write.append(("YOUTUBE_CLIENT_SECRET", csec))
    secrets_to_write.append((secret_name, refresh_token))

    for name, value in secrets_to_write:
        proc = subprocess.run(
            ["gh", "secret", "set", name, "--repo", repo],
            input=value,
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"gh secret set {name} 失败：{detail}")

    var_proc = subprocess.run(
        ["gh", "variable", "set", var_name, "--repo", repo, "--body", channel_id],
        text=True,
        capture_output=True,
        check=False,
    )
    if var_proc.returncode != 0:
        detail = (var_proc.stderr or var_proc.stdout or "").strip()
        raise RuntimeError(f"gh variable set {var_name} 失败：{detail}")


def main(
    argv: list[str] | None = None,
    *,
    prompt_input: Callable[[str], str] = input,
    prompt_secret: Callable[[str], str] = getpass,
) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Bind one YouTube channel via local browser OAuth, verify channels.list(mine=True), "
            "and write <PREFIX>_REFRESH_TOKEN + <PREFIX>_CHANNEL_ID to GitHub repo Secrets/Variables."
        )
    )
    parser.add_argument(
        "channel",
        help="频道短名（如 tech-pol-odds），默认转为大写前缀 TECH_POL_ODDS。",
    )
    parser.add_argument(
        "--prefix",
        default=None,
        help="自定义 Secret/Variable 前缀（覆盖由 channel 自动生成的前缀）。",
    )
    parser.add_argument(
        "--client-secrets",
        default=None,
        help="Google Cloud 下载的 OAuth 桌面客户端 JSON 路径（可选；不传则读环境变量或交互输入）。",
    )
    parser.add_argument("--client-id", default=None, help="共用 YOUTUBE_CLIENT_ID（可选）。")
    parser.add_argument("--client-secret", default=None, help="共用 YOUTUBE_CLIENT_SECRET（可选）。")
    parser.add_argument(
        "--set-shared-client",
        action="store_true",
        help="同时把 YOUTUBE_CLIENT_ID 和 YOUTUBE_CLIENT_SECRET 写入仓库级 Secrets。",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="目标 GitHub 仓库 owner/repo（默认从当前仓库自动识别）。",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="本地回调监听端口（默认 0 自动分配空闲端口）。",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="仅打印授权链接，不自动调用系统浏览器打开。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="完成授权与频道核对但不写入 GitHub Secrets/Variables。",
    )
    args = parser.parse_args(argv)

    prefix, secret_name, var_name = secret_and_var_names(args.channel, prefix_override=args.prefix)
    if not args.dry_run:
        ensure_gh_authenticated()
    repo = resolve_github_repo(args.repo)
    client_id, client_secret = resolve_client_credentials(
        client_secrets_path=args.client_secrets,
        client_id=args.client_id,
        client_secret=args.client_secret,
        prompt_input=prompt_input,
        prompt_secret=prompt_secret,
    )

    code, redirect_uri, verifier = wait_for_oauth_callback(
        client_id=client_id,
        port=args.port,
        open_browser=not args.no_browser,
    )
    tokens = exchange_code_for_tokens(
        client_id=client_id,
        client_secret=client_secret,
        code=code,
        redirect_uri=redirect_uri,
        code_verifier=verifier,
    )
    channel_info = fetch_authenticated_channel(tokens["access_token"])

    print("=" * 64)
    print("检测到已授权的 YouTube 频道（来自 channels.list(mine=True)）：")
    print(f"  频道名称   : {channel_info['title']}")
    if channel_info["custom_url"]:
        print(f"  频道 Handle: {channel_info['custom_url']}")
    print(f"  Channel ID : {channel_info['id']}")
    print("-" * 64)
    print(f"  目标仓库   : {repo}")
    print(f"  写入 Secret: {secret_name}  (仅通过 stdin 写入，不回显明文)")
    print(f"  写入 Var   : {var_name} = {channel_info['id']}")
    if args.set_shared_client:
        print("  同步写入   : YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET (仓库共用)")
    print("=" * 64)

    if args.dry_run:
        print("[dry-run] 核对完成，未修改 GitHub Secrets / Variables。")
        return 0

    confirm = prompt_input("请核对以上频道名称与 Channel ID 是否准确？输入 y 确认写入，其他任意键取消: ").strip().lower()
    if confirm not in {"y", "yes"}:
        print("已取消写入，未修改 GitHub 配置。")
        return 1

    write_to_github(
        repo=repo,
        secret_name=secret_name,
        refresh_token=tokens["refresh_token"],
        var_name=var_name,
        channel_id=channel_info["id"],
        shared_client=(client_id, client_secret) if args.set_shared_client else None,
    )

    print(f"\n绑定成功！已写入 {repo}：")
    print(f"  - Secret   : {secret_name}")
    print(f"  - Variable : {var_name} = {channel_info['id']}")
    if args.set_shared_client:
        print("  - Secrets  : YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET")
    print("\n对应 Workflow 引用示例：")
    print(f"  YOUTUBE_CLIENT_ID: ${{{{ secrets.YOUTUBE_CLIENT_ID }}}}")
    print(f"  YOUTUBE_CLIENT_SECRET: ${{{{ secrets.YOUTUBE_CLIENT_SECRET }}}}")
    print(f"  YOUTUBE_REFRESH_TOKEN: ${{{{ secrets.{secret_name} }}}}")
    print(f"  EXPECTED_YOUTUBE_CHANNEL_ID: ${{{{ vars.{var_name} || '' }}}}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
