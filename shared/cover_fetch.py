"""Fetch public covers only from the two channels' documented image providers.

No OAuth, API keys, cookies, proxy environment or browser requests are used.
Every redirect is revalidated; sockets connect to a checked public IP while
TLS still authenticates the selected provider hostname.
"""
from __future__ import annotations

import io
import ipaddress
import re
import socket
import ssl
import time
import warnings
from urllib.parse import urljoin, urlsplit

from PIL import Image
import urllib3


MAX_COVER_BYTES = 10 * 1024 * 1024
MAX_COVER_PIXELS = 25_000_000
MAX_REDIRECTS = 5
_MIME_FORMATS = {"image/jpeg": "JPEG", "image/jpg": "JPEG",
                 "image/png": "PNG", "image/webp": "WEBP"}
_REDIRECT_STATUS = {301, 302, 303, 307, 308}


class CoverError(RuntimeError):
    """Fixed reason only; never include upstream URLs, bodies or headers."""


class CoverNetworkError(CoverError):
    """A transient DNS lookup failure, never a rejected private destination."""


def _domain(host, domain):
    return host == domain or host.endswith("." + domain)


def _parts(raw):
    if not isinstance(raw, str) or len(raw) > 4096 or "\\" in raw or re.search(r"[\x00-\x20\x7f]", raw):
        raise ValueError("Invalid cover URL")
    try:
        p = urlsplit(raw)
        if (p.scheme != "https" or not p.hostname or not p.hostname.isascii()
                or p.username is not None or p.password is not None
                or p.port not in (None, 443) or p.fragment):
            raise ValueError("Cover URL must be HTTPS with no user info or custom port")
    except ValueError as exc:
        raise ValueError("Invalid cover URL") from None
    return p


def book_family(url):
    host = _parts(url).hostname.lower()
    if _domain(host, "mzstatic.com"):
        return "apple"
    if host == "covers.openlibrary.org":
        return "open_library"
    raise ValueError("Unapproved initial book cover host")


def validate_cover_url(url, family, *, redirected=False):
    """Only origin-selected trusted CDN hostnames, never arbitrary URLs."""
    host = _parts(url).hostname.lower()
    allowed = (
        family == "anime" and bool(re.fullmatch(r"s[1-9]\d?\.anilist\.co", host))
        or family == "apple" and _domain(host, "mzstatic.com")
        or family == "open_library" and (
            host == "covers.openlibrary.org"
            # Official Coverstore explicitly allows OL/Internet Archive
            # redirect hosts, including their storage-server subdomains:
            # openlibrary/openlibrary/coverstore/utils.py.
            or redirected and (_domain(host, "openlibrary.org") or _domain(host, "archive.org"))
        )
    )
    if not allowed:
        raise ValueError("Unapproved cover origin")
    return url


def _public_addresses(host):
    try:
        results = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise CoverNetworkError("cover DNS unavailable") from None
    addresses = []
    for result in results:
        try:
            address = ipaddress.ip_address(result[4][0])
            actual = address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped else address
        except ValueError:
            raise CoverError("invalid cover DNS address") from None
        if not actual.is_global or actual.is_multicast or actual.is_reserved or actual.is_loopback or actual.is_link_local:
            raise CoverError("non-public cover DNS address")
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise CoverNetworkError("no cover DNS addresses")
    # Prefer IPv4 on hosted runners, retaining IPv6 fallback.
    return [str(addr) for addr in sorted(addresses, key=lambda addr: addr.version)]


def decode_bitmap(raw, *, mime=None):
    if not raw or len(raw) > MAX_COVER_BYTES:
        raise CoverError("empty or oversized cover image")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as img:
                if img.format not in _MIME_FORMATS.values() or (mime and img.format != _MIME_FORMATS.get(mime)):
                    raise CoverError("cover MIME/bitmap format mismatch")
                if not 0 < img.width * img.height <= MAX_COVER_PIXELS:
                    raise CoverError("cover pixel limit exceeded")
                img.load()
                return img.convert("RGB")
    except CoverError:
        raise
    except Exception:
        # Pillow can report malformed images through several exception types.
        raise CoverError("Invalid cover image") from None


def _get_once(url, family, timeout):
    p = _parts(url)
    host = p.hostname.lower()
    path = p.path or "/"
    target = path + ("?" + p.query if p.query else "")
    deadline = time.monotonic() + timeout
    # The same already-validated address is used for the actual connection.
    # This prevents a second DNS lookup from changing a public answer to an
    # internal address. SNI and certificate verification still use hostname.
    try:
        addresses = _public_addresses(host)
    except CoverNetworkError:
        return ("retry", None)
    last_error = None
    for address in addresses[:3]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        pool = urllib3.HTTPSConnectionPool(
            address, port=443, server_hostname=host, assert_hostname=host,
            cert_reqs=ssl.CERT_REQUIRED, ssl_context=ssl.create_default_context(),
            timeout=urllib3.Timeout(total=remaining), retries=False,
        )
        response = None
        try:
            response = pool.request(
                "GET", target, redirect=False, retries=False, preload_content=False,
                decode_content=False,
                headers={"Host": host, "Accept": "image/jpeg,image/png,image/webp",
                         "Accept-Encoding": "identity", "User-Agent": "PublicCoverFetcher/1.0"},
            )
            status = response.status
            if status in _REDIRECT_STATUS:
                location = response.headers.get("Location")
                if not location or len(location) > 4096 or re.search(r"[\x00-\x20\x7f\\]", location):
                    raise CoverError("invalid cover redirect")
                next_url = urljoin(url, location)
                try:
                    validate_cover_url(next_url, family, redirected=True)
                except ValueError:
                    raise CoverError("unapproved cover redirect") from None
                return ("redirect", next_url)
            if status == 429 or 500 <= status < 600:
                return ("retry", None)
            if status != 200:
                raise CoverError(f"http_{int(status)}")
            mime = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if mime not in _MIME_FORMATS:
                raise CoverError("cover response is not an approved bitmap MIME")
            if (response.headers.get("Content-Encoding") or "identity").lower().strip() != "identity":
                raise CoverError("unexpected compressed cover response")
            length = response.headers.get("Content-Length")
            if length is not None:
                try:
                    size = int(length)
                except (TypeError, ValueError):
                    raise CoverError("invalid cover content length") from None
                if not 0 < size <= MAX_COVER_BYTES:
                    raise CoverError("empty or oversized cover response")
            data = bytearray()
            for chunk in response.stream(amt=64*1024, decode_content=False):
                if time.monotonic() > deadline:
                    raise CoverError("cover download timed out")
                if len(data) + len(chunk) > MAX_COVER_BYTES:
                    raise CoverError("oversized cover response")
                data.extend(chunk)
            return ("bitmap", decode_bitmap(bytes(data), mime=mime))
        except (urllib3.exceptions.HTTPError, OSError) as exc:
            last_error = exc
        finally:
            if response is not None:
                response.close()
            pool.close()
    if last_error is not None or time.monotonic() >= deadline:
        return ("retry", None)
    raise CoverError("cover transport failed")


def fetch_cover_bitmap(url, family, *, timeout=20.0, max_attempts=2):
    validate_cover_url(url, family)
    max_attempts = max(1, min(int(max_attempts), 3))
    for redirects in range(MAX_REDIRECTS + 1):
        for attempt in range(max_attempts):
            outcome, value = _get_once(url, family, timeout)
            if outcome != "retry":
                break
            if attempt + 1 < max_attempts:
                time.sleep(min(2 ** attempt, 2))
        if outcome == "retry":
            raise CoverError("cover network unavailable")
        if outcome == "bitmap":
            return value
        if redirects >= MAX_REDIRECTS:
            raise CoverError("too many cover redirects")
        url = value
    raise CoverError("cover request failed")
