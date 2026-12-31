"""Lightweight HTTP helper with polite User-Agent, timeout, and selective retry.

Retries use exponential backoff strictly for HTTP 429, HTTP 5xx, and transient
network exceptions (never for non-retryable 4xx client errors).
"""
from __future__ import annotations

import os
import time
from typing import Any, Mapping

import requests


DEFAULT_USER_AGENT = "market-risk-agent/1.0 (+https://github.com/pianissix7mo/market-risk-agent)"
DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_BACKOFF_SECONDS = 1.0
DEFAULT_MAX_BACKOFF_SECONDS = 16.0


def default_user_agent() -> str:
    env_ua = os.environ.get("HTTP_USER_AGENT", "").strip()
    return env_ua or DEFAULT_USER_AGENT


def is_retryable_status(status_code: int) -> bool:
    """Return True only for HTTP 429 (Too Many Requests) and 5xx server errors."""
    return status_code == 429 or 500 <= status_code < 600


def build_headers(
    headers: Mapping[str, str] | None = None,
    *,
    user_agent: str | None = None,
) -> dict[str, str]:
    merged = dict(headers or {})
    has_ua = any(key.lower() == "user-agent" for key in merged)
    if not has_ua:
        merged["User-Agent"] = (user_agent or "").strip() or default_user_agent()
    return merged


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if seconds < 0:
        return None
    return seconds


def _compute_backoff(
    attempt: int,
    *,
    backoff_seconds: float,
    max_backoff_seconds: float,
    retry_after: str | None = None,
) -> float:
    parsed_retry_after = _parse_retry_after(retry_after)
    if parsed_retry_after is not None:
        return min(max_backoff_seconds, parsed_retry_after)
    return min(max_backoff_seconds, backoff_seconds * (2 ** (attempt - 1)))


def request(
    method: str,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    data: Any = None,
    json_body: Any = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
    max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
    user_agent: str | None = None,
    allow_redirects: bool = True,
    session: requests.Session | None = None,
) -> requests.Response:
    """Perform an HTTP request with exponential backoff on 429, 5xx, and network errors."""
    attempts = max(1, int(max_attempts))
    merged_headers = build_headers(headers, user_agent=user_agent)
    requester = session.request if session is not None else requests.request

    for attempt in range(1, attempts + 1):
        try:
            response = requester(
                method.upper(),
                url,
                params=params,
                headers=merged_headers,
                data=data,
                json=json_body,
                timeout=timeout,
                **({} if allow_redirects else {"allow_redirects": False}),
            )
        except requests.RequestException:
            if attempt >= attempts:
                raise
            delay = _compute_backoff(
                attempt,
                backoff_seconds=backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
            )
            time.sleep(delay)
            continue

        if is_retryable_status(response.status_code) and attempt < attempts:
            retry_after = response.headers.get("Retry-After") if response.headers else None
            delay = _compute_backoff(
                attempt,
                backoff_seconds=backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
                retry_after=retry_after,
            )
            time.sleep(delay)
            continue

        if not allow_redirects and 300 <= response.status_code < 400:
            raise requests.HTTPError("Unexpected redirect")
        response.raise_for_status()
        return response

    raise RuntimeError(f"HTTP request exhausted retries: {method.upper()} {url}")


def get(url: str, **kwargs: Any) -> requests.Response:
    return request("GET", url, **kwargs)


def get_text(url: str, *, encoding: str | None = None, **kwargs: Any) -> str:
    response = get(url, **kwargs)
    if encoding:
        response.encoding = encoding
    return response.text


def get_json(url: str, **kwargs: Any) -> Any:
    response = get(url, **kwargs)
    try:
        return response.json()
    except ValueError as exc:
        raise ValueError(f"Failed to parse JSON response from {url}: {exc}") from exc


def post_json(url: str, *, json_body: Any = None, **kwargs: Any) -> Any:
    response = request("POST", url, json_body=json_body, **kwargs)
    try:
        return response.json()
    except ValueError as exc:
        raise ValueError(f"Failed to parse JSON response from {url}: {exc}") from exc
